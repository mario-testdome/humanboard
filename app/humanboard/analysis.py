"""Analysis of positions: Toby for every position and its "moves by rating" graph, Stockfish only for the AI coach.

A new position goes into one queue. A Toby worker takes the job that matters most at that moment (JobQueue): its
first block is published at once (arrows and their probabilities, drawn in a neutral colour), its deepened block brings
the values, the marks and the practical chances (see docs/architecture.md, "Analyser"). Then the position's graph is
queued, and the AI coach writes its text (coach_loop), so every position of the tournament ends up with all three.

Every position job carries (game key, ply, full FEN); it is dropped when that ply no longer has that FEN (the moves were
corrected). A running analysis is never interrupted. On an archive server (--archive) nothing is computed.
"""
import asyncio
import collections
import itertools
import json
import logging
import time

import chess

from . import constants as C
from .coach import stage as text_stage
from .engines import Stockfish, Toby
from .grading import (NEGATIVE, best_option, first_view, grade, main_move, set_after, shown_arrows, threat_board,
                      toby_summary, trap_move)

log = logging.getLogger("analysis")


class JobQueue:
    """Toby's jobs. The order is decided when a worker takes one (rank(job), then the order of arrival), so whatever
    viewers look at that moment goes first:
      0  a position someone has on the board (and a "moves by rating" graph someone waits for);
      1  what is on screens anyway: the current position of every game of the current round and of every ongoing
         game (also the final one of a finished game); then the graphs of these positions;
      2  the other positions of games someone has open, the moves after the viewed one first;
      3  everything else (earlier rounds, positions loaded at start-up or after a reconnect); then their graphs.
    A position is queued once; queueing it again only keeps the "redo" request."""

    def __init__(self, rank):
        self.rank = rank
        self.jobs = {}  # ident -> (seq, job)
        self.seq = itertools.count()
        self.cond = asyncio.Condition()

    @staticmethod
    def ident(job):
        return ("curve", job["fen"]) if job.get("kind") == "curve" else (job["key"], job["ply"], job["fen"])

    def __contains__(self, ident):
        return ident in self.jobs

    async def put(self, job):
        async with self.cond:
            i = self.ident(job)
            old = self.jobs.get(i)
            if old is not None:
                if job.get("redo"):
                    old[1]["redo"] = True
                return
            self.jobs[i] = (next(self.seq), job)
            self.cond.notify()

    async def get(self):
        async with self.cond:
            while not self.jobs:
                await self.cond.wait()
            i = min(self.jobs, key=lambda k: (self.rank(self.jobs[k][1]), self.jobs[k][0]))
            return self.jobs.pop(i)[1]

    def sizes(self):
        n = collections.Counter(self.rank(j)[0] for _, j in self.jobs.values())
        out = {name: n[i] for i, name in enumerate(("view", "shown", "watched", "back"))}
        out["graphs"] = sum(1 for _, j in self.jobs.values() if j.get("kind") == "curve")
        return out


class Analyser:
    def __init__(self, cfg, tournament, publish):
        self.cfg, self.t, self.publish = cfg, tournament, publish
        self.q = JobQueue(self._rank)
        self.views = {}     # client id -> (game key, ply) on its board
        self.wanted = {}    # (game key, ply) -> when the AI coach asked for it (served first)
        self.held = {}      # game key -> ply whose analysis the demo is about to show (not sent to Toby)
        self.coach = None   # the AI coach (coach.Coach) when it is on
        self.demo_entry = None  # demo: (game, ply, fen) -> the position's entry in the demo pack, or None
        self.on_done = None  # called with (game, ply) when a position's final analysis is there (demo pack builder)
        self.stats = collections.Counter()
        self.lat = collections.defaultdict(lambda: collections.deque(maxlen=2000))  # seconds, see status()
        self.curves = collections.OrderedDict()  # fen -> "moves by rating" graph
        self.curve_jobs = {}  # fen -> future of a graph someone waits for
        self.curve_wait = {}  # fen -> {(game key, ply)} positions that get the graph when it is computed
        self.coach_inflight = {}  # (game key, ply, fen) -> future of a coach text being written
        self.coach_tried = {}     # (game key, ply, fen) -> when writing its text last failed (coach_loop)
        self.auto_running = {}  # coach texts written without being asked: task -> for a current position
        self.engines = []     # every Toby and Stockfish started, closed by stop()
        self.sf_free = asyncio.Queue()  # the Stockfish pool of the AI coach
        self.started = time.time()
        self.archive = bool(cfg.get("archive"))  # an archive server computes nothing
        self._cur = (0.0, 1)  # (when, current round): JobQueue asks for it for every job

    # ---- enqueue -------------------------------------------------------------------------
    async def position_added(self, g, ply, live=False):
        """Queue a position for Toby (live: it has just been played; only for the latency statistics)."""
        fen = g.fen_at(ply)
        if (self.archive or fen is None or self.held.get(g.key) == ply or self._final(g, ply, fen)
                or self._game_over(fen)):
            return
        await self.q.put({"key": g.key, "ply": ply, "fen": fen, "t": time.time(), "live": live})

    async def game_changed(self, g, live=False):
        """Queue whatever game g still lacks: Toby for its positions (the current one first; live: it was just
        played) and the graphs of positions that have Toby's answer."""
        await self.position_added(g, g.ply, live=live)
        for p in range(g.ply - 1, -1, -1):
            await self.position_added(g, p)
        for p in range(g.ply + 1):
            await self.want_curve(g, p)

    def current_round(self):
        """The tournament's current round, looked up at most once a second (it is asked for every queued job)."""
        now = time.time()
        if now - self._cur[0] > 1:
            self._cur = (now, self.t.current_round())
        return self._cur[1]

    def shown(self, g, ply):
        """Is ply what screens show of game g: its current position, in the current round or still being played."""
        return g.ply == ply and (g.result == "*" or g.round == self.current_round())

    @staticmethod
    def _final(g, ply, fen):
        a = g.analysis.get(ply)
        return bool(a and a.get("fen") == fen and (a.get("toby") or {}).get("final"))

    async def set_view(self, cid, g, ply):
        """Client cid has game g open at ply (g None: no game open). Its positions go first (JobQueue)."""
        if g is None:
            self.views.pop(cid, None)
            return
        if self.views.get(cid) == (g.key, ply):
            return
        self.views[cid] = (g.key, ply)
        self.stats["views"] += 1
        await self.position_added(g, ply)  # not queued yet (dropped, or not loaded): now

    def _rank(self, job):
        if job.get("kind") == "curve":
            if job["fen"] in self.curve_jobs:  # someone waits for it
                return (0,)
            g = self.t.games.get(job.get("key"))
            if g is not None and self.shown(g, job["ply"]):
                return (1, 1)
            return (3, 0, 1) if g is not None and self._recent(g) else (3, 2)
        k = (job["key"], job["ply"])
        if k in self.wanted or k in self.views.values():
            return (0,)
        g = self.t.games.get(job["key"])
        if g is not None and self.shown(g, job["ply"]):
            return (1,)
        viewed = [p for key, p in self.views.values() if key == job["key"]]
        if viewed:
            v = min(viewed, key=lambda p: abs(p - job["ply"]))
            return (2, job["ply"] < v, abs(job["ply"] - v))
        # the rest: the current round's (and ongoing games') positions before those of earlier rounds read after a
        # restart, and every position before its graph
        return (3, 0) if g is not None and self._recent(g) else (3, 1)

    def _recent(self, g):
        return g.result == "*" or g.round == self.current_round()

    def _slot(self, g, ply, fen):
        a = g.analysis.get(ply)
        if a is None or a.get("fen") != fen:
            a = {"fen": fen}
            g.analysis[ply] = a
        return a

    @staticmethod
    def clocks_now(g, ply):
        """Clocks for Toby: before ply, minus the time the player to move has been thinking if ply is the
        current position of an ongoing game (the stream's arrival time or Lichess' thinkTime)."""
        wt, bt = g.clocks_before(ply)
        if ply == g.ply and g.result == "*" and g.move_at:
            spent = max(0.0, (time.time() - g.move_at) * getattr(g, "clock_rate", 1.0))
            if ply % 2 == 0:
                wt = max(1.0, wt - spent)
            else:
                bt = max(1.0, bt - spent)
        return wt, bt

    @staticmethod
    def _game_over(fen):
        return chess.Board(fen).is_game_over(claim_draw=False)

    # ---- recalculation on the clock -------------------------------------------------------------
    async def reclock_loop(self):
        """Every RECLOCK_CHECK_S seconds: the current position of an ongoing game goes to Toby again when the player
        to move has used a good part of the clock they had at its last calculation (constants.RECLOCK_*)."""
        while True:
            await asyncio.sleep(C.RECLOCK_CHECK_S)
            for g in list(self.t.games.values()):
                if self._reclock_due(g):
                    self.stats["reclock"] += 1
                    await self.q.put({"key": g.key, "ply": g.ply, "fen": g.fens[g.ply], "t": time.time(), "redo": True})

    def _reclock_due(self, g):
        a = g.analysis.get(g.ply)
        if g.result != "*" or not g.move_at or not a or a.get("fen") != g.fens[g.ply]:
            return False
        used = (a.get("toby") or {}).get("clocks")
        if not used or not a["toby"].get("final"):
            return False
        side = g.ply % 2
        before, now = used[side], self.clocks_now(g, g.ply)[side]
        return before - now >= max(C.RECLOCK_MIN_S, C.RECLOCK_SHARE * before) and now > 1

    # ---- Toby ---------------------------------------------------------------------------------
    async def toby_worker(self, idx):
        toby = Toby(self.cfg, idx)
        try:
            await toby.start()
        except Exception:
            log.exception("toby %d did not start", idx)
        self.engines.append(toby)
        while True:
            job = await self.q.get()
            if job.get("kind") == "curve":
                await self._curve(toby, job)
                continue
            g = self.t.games.get(job["key"])
            ply, fen = job["ply"], job["fen"]
            if g is None or g.fen_at(ply) != fen:
                self.stats["toby_dropped"] += 1
                continue
            a = self._slot(g, ply, fen)
            old = a.get("toby") if (a.get("toby") or {}).get("final") else None
            if old and not job.get("redo"):
                continue
            white, black = g.ratings()
            wt, bt = self.clocks_now(g, ply)
            wtm = ply % 2 == 0

            async def first(raw1, g=g, ply=ply, fen=fen, job=job):
                if g.fen_at(ply) != fen:
                    return
                a1 = self._slot(g, ply, fen)
                if (a1.get("toby") or {}).get("final"):
                    return
                a1["toby"] = first_view(raw1)
                if job.get("live") and g.ply == ply:  # still the current position (a later move made it history)
                    self.lat["first"].append((time.time(), time.time() - job["t"]))
                await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": "toby", "data": a1["toby"]})
            try:
                raw = await toby.analyse(g.key, g.moves[:ply], white, black, g.base, g.inc, wt, bt,
                                         on_first=None if old else first)
            except Exception:
                self.stats["toby_errors"] += 1
                continue
            if g.fen_at(ply) != fen:
                continue
            if not raw.get("deep"):
                self.stats["toby_deep_missing"] += 1  # only a hang ends without it
                log.error("%s ply %d: no deepened answer from Toby within %.0f s: the first one is used",
                          g.key, ply, C.DEEP_MAX_S)
            res = toby_summary(raw, wtm, ply)
            res.update(ratings=[white, black], clocks=[round(wt), round(bt)], final=True)
            a = self._slot(g, ply, fen)
            if old and max(abs(x - y) for x, y in zip(old["wdl"], res["wdl"])) >= C.TEXT_STALE:
                for k in [k for k in a if k.startswith("coach")]:
                    a.pop(k)  # the texts describe the old chances: written again on request
            a["toby"] = res
            self.grade_played(g, ply)             # the move played from here, if the next position is known
            prev = self.grade_played(g, ply - 1)  # the move that led here
            self.stats["toby_reclocked" if old else "toby_done"] += 1
            if job.get("live"):
                if g.ply == ply:
                    self.lat["marks"].append((time.time(), time.time() - job["t"]))
                else:  # the next move came first: done later, as history (round start, time trouble)
                    self.lat["marks_history"].append((time.time(), time.time() - job["t"]))
            await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": "toby", "data": res})
            if prev:
                await self.publish("analysis", {"key": g.key, "ply": ply - 1, "fen": g.fen_at(ply - 1),
                                                "stage": "toby", "data": prev})
            await self.want_curve(g, ply)
            if self.on_done is not None:
                self.on_done(g, ply)

    def grade_played(self, g, ply):
        """Grade the move played from ply like its arrow, from the same values. A move Toby did not list gets Toby's
        chances in the position after it (once that position has Toby's answer). Returns the position's Toby result
        if the grading changed."""
        if ply < 0 or ply >= len(g.moves):
            return None
        a, nx = g.analysis.get(ply) or {}, g.analysis.get(ply + 1) or {}
        t, tn = a.get("toby"), nx.get("toby")
        if not t or not t.get("final") or a.get("fen") != g.fen_at(ply):
            return None
        wtm, uci = ply % 2 == 0, g.moves[ply]
        before = json.dumps([t["moves"], t.get("played")], sort_keys=True)
        m = next((x for x in t["moves"] if x["uci"] == uci), None)
        if m is not None:
            m["played"] = True
            t["played"] = {"uci": uci}
        else:
            if not tn or not tn.get("final") or nx.get("fen") != g.fen_at(ply + 1):
                return None
            m = {"uci": uci, "san": g.sans[ply], "p": 0.0, "played": True}
            set_after(m, tn["wdl"], wtm)
            t["played"] = m
        grade(t, wtm, ply)
        return t if json.dumps([t["moves"], t.get("played")], sort_keys=True) != before else None

    # ---- "moves by rating" (every position, kept with its analysis) -------------------------------
    def _put_curve(self, g, ply, fen, res):
        if not res or g.fen_at(ply) != fen:
            return
        a = self._slot(g, ply, fen)
        if a.get("curve") != res:
            a["curve"] = res
            g.aver += 1  # saved with the game (store.py)

    async def want_curve(self, g, ply):
        """Queue the graph of position ply of game g once it has Toby's final answer (JobQueue ranks it after the
        analyses of the same kind of position). A graph of the same position elsewhere is copied."""
        fen = g.fen_at(ply)
        a = g.analysis.get(ply)
        if self.archive or not a or a.get("curve") or not self._final(g, ply, fen):
            return
        if fen in self.curves:
            self._put_curve(g, ply, fen, self.curves[fen])
            return
        self.curve_wait.setdefault(fen, set()).add((g.key, ply))
        await self.q.put({"kind": "curve", "fen": fen, "moves": g.moves[:ply], "key": g.key, "ply": ply})

    async def by_rating(self, moves, fen, where=None):
        """Move distribution of players rated 1000..2800 in the position after moves (Toby's `level ... dist`):
        {grid, moves: [{uci, san, ps}]}, or None when too many graphs are being waited for. Computed once per
        position: viewers asking at the same time share the computation. where: (game key, ply) that keeps it."""
        if fen in self.curves:
            self.curves.move_to_end(fen)
            res = self.curves[fen]
            if where and where[0] in self.t.games:
                self._put_curve(self.t.games[where[0]], where[1], fen, res)
            return res
        if where:
            self.curve_wait.setdefault(fen, set()).add(tuple(where))
        fut = self.curve_jobs.get(fen)
        if fut is None:
            if len(self.curve_jobs) >= C.VIEWER_MAX:
                return None
            fut = self.curve_jobs[fen] = asyncio.get_running_loop().create_future()
            # a queued job of the same position (want_curve) now ranks first; else a new one
            await self.q.put({"kind": "curve", "fen": fen, "moves": moves,
                              **({"key": where[0], "ply": where[1]} if where else {})})
        try:
            return await asyncio.shield(fut)
        finally:
            if fut.done() and self.curve_jobs.get(fen) is fut:
                self.curve_jobs.pop(fen, None)

    async def _curve(self, toby, job):
        fen = job["fen"]
        res = self.curves.get(fen)  # computed meanwhile by another job of the same position
        if res is None:
            try:
                dists = await toby.curve(job["moves"], C.CURVE_GRID)
                # lines: every move that is in the top 3 at some rating (at most 6), probabilities at each rating
                keep = []
                for d in dists:
                    for m in d[:3]:
                        if m["uci"] not in keep and m["p"] >= 0.03:
                            keep.append(m["uci"])
                keep = sorted(keep, key=lambda u: -max(next((m["p"] for m in d if m["uci"] == u), 0)
                                                       for d in dists))[:6]
                san = {m["uci"]: m["san"] for d in dists for m in d}
                res = {"grid": C.CURVE_GRID,
                       "moves": [{"uci": u, "san": san[u],
                                  "ps": [round(next((m["p"] for m in d if m["uci"] == u), 0.0), 4) for d in dists]}
                                 for u in keep]}
                self.curves[fen] = res
                while len(self.curves) > C.CURVES_KEPT:
                    self.curves.popitem(last=False)
                self.stats["curves"] += 1
            except Exception:
                log.exception("by-rating curve failed")
                self.stats["curve_errors"] += 1
        for key, ply in self.curve_wait.pop(fen, ()):
            g = self.t.games.get(key)
            if g is not None:
                self._put_curve(g, ply, fen, res)
        fut = self.curve_jobs.pop(fen, None)
        if fut is not None and not fut.done():
            fut.set_result(res)

    # ---- the AI coach's data (on request) -------------------------------------------------------
    async def ready(self, g, ply, fen, timeout=C.COACH_WAIT_S):
        """Wait until Toby's final answer for ply (and for ply - 1, the last move's story, if it can come in time)
        is there; both are served first meanwhile. False if ply's did not come in time or the moves changed."""
        keys = [(g.key, p) for p in (ply, ply - 1) if p >= 0]
        now = time.time()
        for k in keys:
            self.wanted.setdefault(k, now)
            await self.position_added(g, k[1])
        try:
            end = now + timeout
            while time.time() < end:
                if g.fen_at(ply) != fen:
                    return False
                if all(self._final(g, p, g.fen_at(p)) for _, p in keys):
                    return True
                await asyncio.sleep(0.2)
            return self._final(g, ply, fen)
        finally:
            for k in keys:
                if self.wanted.get(k) == now:
                    self.wanted.pop(k, None)

    async def _search(self, fen, root=None, nodes=None):
        sf = await self.sf_free.get()
        t0 = time.time()
        try:
            return await sf.analyse(fen, root=root, nodes=nodes)
        except Exception:
            self.stats["sf_errors"] += 1
            return None
        finally:
            self.stats["sf_searches"] += 1
            self.stats["sf_s"] += time.time() - t0
            self.sf_free.put_nowait(sf)

    async def coach_searches(self, g, ply):
        """Stockfish's evidence for the AI coach text of position ply (coach_brief.py), searched once and kept in
        analysis["ai"]: "now" (the best line from here: how the last move is punished, or what the position is about),
        "threat" (the side to move passing), "better" (the line after Toby's best option in the previous position,
        when the last move got ?!, ? or ??) and "trap" (the line after a move many players choose here that Toby
        marks ? or ??), at most four searches side by side. Then "best": the line after Toby's best option here,
        when Stockfish's own first move has no arrow on the board or one marked ?!, ? or ??, so that the coach shows
        the move the arrows recommend and Stockfish only explains it (marks come from Toby, never from Stockfish).
        "main": the line after the position's main idea (grading.main_move) when no other line starts with it. "curve": the
        "moves by rating" graph, if it comes within COACH_CURVE_WAIT_S (otherwise the text goes without it)."""
        fen = g.fens[ply]
        a = self._slot(g, ply, fen)
        if "ai" in a:
            return a["ai"]
        board = chess.Board(fen)
        todo = {"now": self._search(fen)}
        tb = threat_board(board)
        if tb is not None:
            todo["threat"] = self._search(tb.fen(), nodes=C.THREAT_NODES)
        prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
        pl = (prev or {}).get("played") or {}
        if prev and prev.get("final") and pl.get("uci") == g.moves[ply - 1] and pl.get("mark") in NEGATIVE:
            b = best_option(prev)
            if b and b["uci"] != pl["uci"]:
                todo["better"] = self._search(g.fens[ply - 1], root=b["uci"])
        t = a.get("toby")
        trap = trap_move(t)
        if trap:
            todo["trap"] = self._search(fen, root=trap["uci"])
        curve = asyncio.ensure_future(self._coach_curve(g, ply, fen))
        t0 = time.time()
        res = dict(zip(todo, await asyncio.gather(*todo.values())))
        now = res.get("now")
        tbest = best_option(t) if t and t.get("final") else None
        more = {}
        if now and tbest and now["uci"] != tbest["uci"]:
            arrow = next((m for m in shown_arrows(t) if m["uci"] == now["uci"]), None)
            if arrow is None or arrow.get("mark") in NEGATIVE:
                more["best"] = self._search(fen, root=tbest["uci"])
        main = main_move(t) if t and t.get("final") else None
        if now and main and main["uci"] != now["uci"] and not (tbest and "best" in more and main["uci"] == tbest["uci"]):
            more["main"] = self._search(fen, root=main["uci"])  # the main idea of a quiet text gets its own line
        if more:
            res.update(zip(more, await asyncio.gather(*more.values())))
        if res.get("threat"):
            res["threat"]["fen"] = tb.fen()
        self.lat["searches"].append((time.time(), time.time() - t0))
        res["curve"] = await curve
        if g.fen_at(ply) == fen:
            self._slot(g, ply, fen)["ai"] = res
            g.aver += 1  # saved with the game
        return res

    async def _coach_curve(self, g, ply, fen):
        """The position's "moves by rating" graph for the coach, or None if it does not come in time."""
        a = g.analysis.get(ply)
        if a and a.get("fen") == fen and a.get("curve"):
            return a["curve"]
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(
                self.by_rating(g.moves[:ply], fen, (g.key, ply)))), C.COACH_CURVE_WAIT_S)
        except Exception:
            return None

    def coach_text(self, g, ply, fen):
        """The future of position ply's coach text (every language: {lang: entry}, None when the AI coach is not
        available, "notready" when Toby's answer did not come in time), started once per position. The texts are kept
        in the position's analysis and sent to everyone watching the game."""
        k = (g.key, ply, fen)
        if k in self.coach_inflight:
            return self.coach_inflight[k]

        async def write():
            t0 = time.time()
            if not await self.ready(g, ply, fen):
                return "notready"
            ai = await self.coach_searches(g, ply)
            a = g.analysis.get(ply)
            if a is None or a.get("fen") != fen:
                return "notready"
            out = await self.coach.write(g, ply, a, ai)
            if out is None:
                return None
            self.lat["coach"].append((time.time(), time.time() - t0))
            for lg, res in out.items():
                a[text_stage(lg)] = res
                if g.fen_at(ply) == fen:
                    await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": text_stage(lg),
                                                    "data": res})
            return out
        fut = self.coach_inflight[k] = asyncio.ensure_future(write())
        fut.add_done_callback(lambda _f: self.coach_inflight.pop(k, None))
        return fut

    # ---- AI coach texts for every position (Mario 11. 12. 2026) ------------------------------------------
    def _text_state(self, g, p, now, need_curve):
        """"done" (has its text, or can have none), "todo" (can be written now) or "wait" (its turn, but its analysis
        is missing or it failed a moment ago); plus what to queue again: "toby", "curve" or None."""
        fen = g.fen_at(p)
        a = g.analysis.get(p)
        if a and a.get("fen") == fen and a.get("coach"):
            return "done", None
        k = (g.key, p, fen)
        if k in self.coach_inflight or self.coach_tried.get(k, 0) > now - C.COACH_RETRY_S:
            return "wait", None
        for q in (p, p - 1):
            if q >= 0 and not self._final(g, q, g.fen_at(q)):
                if q == p and self._game_over(fen):
                    return "done", None  # mate or stalemate: no analysis, no text
                return "wait", ("toby", q)
        if need_curve and not a.get("curve"):
            return "wait", ("curve", p)
        return "todo", None

    def coach_todo(self):
        """Positions whose text can be written now, in order: the current positions of ongoing games, then for every
        game the first position without a text (texts read the earlier ones, so a game goes in move order), the
        current round first, then the others by round. Also positions to queue again (an analysis or a graph lost to
        an error would hold up the rest of its game)."""
        now, cur = time.time(), self.current_round()
        first, rest, again = [], [], []
        for g in self.t.games.values():
            live = g.result == "*"
            if live:
                st, why = self._text_state(g, g.ply, now, need_curve=False)
                if st == "todo":
                    first.append((g, g.ply))
            for p in range(g.ply + 1):
                if live and p == g.ply:
                    break
                st, why = self._text_state(g, p, now, need_curve=True)
                if st == "done":
                    continue
                if st == "todo":
                    rest.append(((g.round != cur, g.round, g.group, g.board), g, p))
                elif why:
                    again.append((g, *why))
                break
        rest.sort(key=lambda x: x[0])
        return first, [(g, p) for _, g, p in rest], again

    async def _auto_text(self, g, p, fen):
        try:
            out = await self.coach_text(g, p, fen)
        except Exception:
            log.exception("coach text %s ply %d failed", g.key, p)
            out = None
        if out is None or out == "notready":
            self.coach_tried[(g.key, p, fen)] = time.time()

    async def coach_loop(self):
        """Writes the texts nobody asked for yet (coach_todo) while the AI coach is available (its daily limit): current
        positions in up to COACH_AUTO_PARALLEL calls, the rest in its own few slots, so it never delays them."""
        while True:
            await asyncio.sleep(C.COACH_AUTO_S)
            try:
                if self.coach is None or not self.coach.available():
                    continue
                first, rest, again = self.coach_todo()
                for g, kind, p in again:
                    if kind == "toby":
                        await self.position_added(g, p)
                    else:
                        await self.want_curve(g, p)
                live = any(g.result == "*" for g in self.t.games.values())
                cap = {True: C.COACH_AUTO_PARALLEL,
                       False: C.COACH_BACKFILL_LIVE if live else C.COACH_BACKFILL_PARALLEL}
                for now_, todo in ((True, first), (False, rest)):
                    free = cap[now_] - sum(1 for v in self.auto_running.values() if v == now_)
                    for g, p in todo[:max(0, free)]:
                        t = asyncio.create_task(self._auto_text(g, p, g.fen_at(p)))
                        self.auto_running[t] = now_
                        t.add_done_callback(lambda t: self.auto_running.pop(t, None))
                        self.stats["coach_auto"] += 1
            except Exception:
                log.exception("coach loop")

    # ---- status, start, stop --------------------------------------------------------------------
    def status(self):
        def pct(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None
        recent = lambda v: [x for t, x in v if t > time.time() - 600]
        return {
            "ai_coach": self.coach.status() if self.coach else None,
            "queue": self.q.sizes(),
            "views": sorted(set(self.views.values())),
            "stats": {k: round(v, 1) if isinstance(v, float) else v for k, v in self.stats.items()},
            "uptime_s": round(time.time() - self.started),
            # seconds, last 10 minutes: first = a live move to its arrows, marks = to its colours, marks and chances
            # (both while it is still the current position); marks_history = a live position the next move overtook
            # before Toby got to it (current positions go first, so these wait); searches = the AI coach's Stockfish searches, coach = a coach request to its text (when one is written)
            "latency_s": {k: {"n": len(xs), "p50": pct(xs, .5), "p90": pct(xs, .9), "max": pct(xs, 1)}
                          for k, xs in ((k, recent(v)) for k, v in self.lat.items())},
        }

    def start_stockfish(self):
        """The AI coach's Stockfish pool (each process starts when first used)."""
        for i in range(self.cfg["_derived"]["stockfish_pool"]):
            sf = Stockfish(self.cfg["toby"]["stockfish"], i)
            self.engines.append(sf)
            self.sf_free.put_nowait(sf)

    def start(self):
        if self.archive:  # an archive server only shows what was saved
            return []
        d = self.cfg["_derived"]
        self.start_stockfish()
        tasks = [asyncio.create_task(self.toby_worker(i)) for i in range(d["toby_processes"])]
        if not self.cfg["demo"]["enabled"]:  # a replayed game's analysis is the one computed in advance
            tasks.append(asyncio.create_task(self.reclock_loop()))
            if self.coach is not None:
                tasks.append(asyncio.create_task(self.coach_loop()))
        return tasks

    async def stop(self, tasks):
        """Cancel the worker tasks and end their engine processes (so a command line tool exits cleanly)."""
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(e.kill() if isinstance(e, Toby) else e.close() for e in self.engines),
                             return_exceptions=True)
        self.engines.clear()
