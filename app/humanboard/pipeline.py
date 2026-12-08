"""Stage chain Stockfish -> Toby (-> LLM) with plain FIFO queues and stale-job handling.

Every position job carries (game key, ply, full FEN). Before a stage starts:
  * the job is dropped if that ply no longer has that FEN (moves were corrected);
  * a live job whose position is no longer the game's current one is moved to the backfill queue
    (design: "dropped"; here it is only demoted so the move list still gets the analysis later).
Order (JobQueue): the position someone has on the board, then what is on screens anyway (current and final
positions of games), then the rest of the games someone has open, then everything else (positions loaded at
start-up / after a reconnect, and demoted jobs). A stage that is running is never interrupted.
"""
import asyncio
import collections
import itertools
import logging
import time

import chess

from .coachfacts import threat_search
from .engines import Stockfish, Toby
from .features import (apply_reeval, best_option, grade, mark_stronger, reeval_candidates, set_played,
                       toby_summary, update_cp_loss)

log = logging.getLogger("pipeline")


class JobQueue:
    """Positions by who is looking at them. Many viewers each look at whatever they like; every
    position someone has on the board counts, in the order they were asked for:
      view    - a position someone has on the board: a game position, or a position of a viewer's own line
                (the latter also covers the "by rating" graph and the AI coach's data; not deduplicated);
      shown   - what is on screens anyway: the current position of every game (live jobs) and the final
                position of a finished game (the game list and the followed games show them);
      watched - the other positions of games someone has open;
      back    - everything else.
    A game job is queued once per stage; moving it to a better level leaves a stale entry that get() skips."""

    LEVELS = ("view", "shown", "watched", "back")

    def __init__(self):
        self.q = {lv: collections.deque() for lv in self.LEVELS}
        self.pending = {}  # ident -> (level, seq, job)
        self.seq = itertools.count()
        self.cond = asyncio.Condition()
        self.own = 0  # viewers' own-line jobs queued

    @staticmethod
    def ident(job):
        return job["key"], job["ply"], job["fen"]

    async def put_viewer(self, job):
        """A request of one viewer (own line, graph, coach data): served with the "view" level, first come first
        served together with the game positions on viewers' boards."""
        async with self.cond:
            self.q["view"].append((None, job))
            self.own += 1
            self.cond.notify()

    async def put(self, job, live, level=None):
        """live: the game's current position (a stage may move it to backfill when the game moves on).
        level: view / shown / watched / back; default shown for live and final positions, else back."""
        level = level or ("shown" if live or job.get("head") else "back")
        await self.place([job], level, live)

    async def place(self, jobs, level, live=False):
        """Queue jobs at level (in this order, after what is already there), or move them there if they are
        queued at a worse level."""
        rank = self.LEVELS.index
        async with self.cond:
            for job in jobs:
                i = self.ident(job)
                old = self.pending.get(i)
                if old is not None:
                    if rank(old[0]) <= rank(level):
                        if live:
                            old[2]["live"] = True
                        continue
                    job = old[2]
                    job["live"] = bool(live or job.get("live"))
                else:
                    job["live"] = bool(live)
                s = next(self.seq)
                self.pending[i] = (level, s, job)
                self.q[level].append((s, job))
            self.cond.notify()

    async def get(self):
        async with self.cond:
            while True:
                for lv in self.LEVELS:
                    d = self.q[lv]
                    while d:
                        s, job = d.popleft()
                        if s is None:  # a viewer's own request
                            self.own -= 1
                            return job, "viewer"
                        i = self.ident(job)
                        cur = self.pending.get(i)
                        if cur is None or cur[1] != s:
                            continue  # moved to a better level
                        del self.pending[i]
                        return job, job.get("live", False)
                await self.cond.wait()

    def sizes(self):
        n = collections.Counter(v[0] for v in self.pending.values())
        return {lv: n[lv] + (self.own if lv == "view" else 0) for lv in self.LEVELS}

class Pipeline:
    def __init__(self, cfg, tournament, publish):
        self.cfg, self.t, self.publish = cfg, tournament, publish
        self.sf_q, self.toby_q = JobQueue(), JobQueue()
        self.llm = None  # set by the LLM module when enabled
        self.stats = collections.Counter()
        self.lat = collections.defaultdict(lambda: collections.deque(maxlen=5000))
        self.viewer_busy = 0
        self.line_results = collections.OrderedDict()  # fen -> {sf, toby} of recent viewer-line positions
        self.curves = collections.OrderedDict()  # fen -> "moves by rating" graph data (on request)
        self.curves_fixed = {}  # the same, computed in advance (demo pack): never evicted
        self.held = {}  # game key -> ply whose analysis the demo is about to show (not sent to the engines)
        self.views = {}  # client id -> (game key, ply) on its board
        self.engines = []  # every Stockfish and Toby the workers started, closed by stop()
        # results reused instead of computed twice (bounded): our Stockfish's full search by FEN (deterministic, see
        # engines.Stockfish), and Toby's raw answer by (game, ply, FEN) with the ratings and clocks it was given
        self.sf_cache = collections.OrderedDict()
        self.toby_cache = collections.OrderedDict()
        self.busy = collections.Counter()  # engine seconds per step (status: busy_s)
        self.started = time.time()
        self.reclock_timers = {}  # game key -> timer for its recalculation on the clock
        self._bg = set()  # tasks started from timers (kept referenced)

    # ---- enqueue -------------------------------------------------------------------------
    async def position_added(self, g, ply, live, head=False):
        """Queue a position for analysis (live = it is the current position of its game; head = the current
        position of a finished game, analysed before the rest of the backfill)."""
        fen = g.fen_at(ply)
        if fen is None:
            return
        a = g.analysis.get(ply)
        done = a and a.get("fen") == fen and a.get("sf") and a.get("toby")
        if ply == g.ply:
            # the game changed (move, correction, result): its timer is set again from this position's analysis
            # (at once if it is already analysed, else after Toby)
            if done:
                self.schedule_reclock(g)
            else:
                self.cancel_reclock(g.key)
        if not live and not self.cfg["backfill"]:
            return
        if done:
            return
        job = {"key": g.key, "ply": ply, "fen": fen, "t": time.time()}
        if head:
            job["head"] = True
        await self.sf_q.put(job, live, self._level(job, live))

    async def set_view(self, cid, g, ply):
        """Client cid has game g open at ply (g None: no game open). Its queued positions move up: that ply to
        "view", the rest of the game to "watched" (the moves after the viewed one first)."""
        if g is None:
            self.views.pop(cid, None)
            return
        if self.views.get(cid) == (g.key, ply):
            return
        self.views[cid] = (g.key, ply)
        self.stats["views"] += 1
        queued = set()
        for q in (self.sf_q, self.toby_q):
            jobs = [v[2] for i, v in q.pending.items() if i[0] == g.key]
            queued |= {j["ply"] for j in jobs}
            await q.place([j for j in jobs if j["ply"] == ply], "view")
            await q.place(sorted((j for j in jobs if j["ply"] != ply),
                                 key=lambda j: (j["ply"] < ply, abs(j["ply"] - ply))), "watched")
        fen = g.fen_at(ply)
        a = g.analysis.get(ply)
        if ply not in queued and fen and self.held.get(g.key) != ply and not (
                a and a.get("fen") == fen and a.get("sf") and a.get("toby")):
            # not queued (no backfill, or dropped): queue it now
            await self.sf_q.put({"key": g.key, "ply": ply, "fen": fen, "t": time.time()}, False, "view")

    def _level(self, job, live):
        """Queue level of a job entering a stage (see JobQueue)."""
        k = (job["key"], job["ply"])
        views = self.views.values()
        if k in views:
            return "view"
        if live or job.get("head"):
            return "shown"
        return "watched" if any(v[0] == job["key"] for v in views) else "back"
    # ---- checks ---------------------------------------------------------------------------
    def _check(self, job, live, q, stage):
        """Returns (game, verdict) where verdict is 'run', 'drop' or 'demote'."""
        g = self.t.games.get(job["key"])
        if g is None or g.fen_at(job["ply"]) != job["fen"]:
            self.stats[f"{stage}_dropped"] += 1
            return g, "drop"
        if live and not g.is_current(job["ply"], job["fen"]):
            return g, "demote"
        return g, "run"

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
            spent = max(0.0, time.time() - g.move_at)
            if ply % 2 == 0:
                wt = max(1.0, wt - spent)
            else:
                bt = max(1.0, bt - spent)
        return wt, bt

    # ---- recalculation on the clock -------------------------------------------------------------
    # Practical chances depend on the clock, so the current position of an ongoing game is given to Toby again
    # once the player to move has used a good part of the clock they had at the last calculation. The moment is
    # known in advance (the clock runs from move_at), so one timer per game is set for it. It is cancelled when
    # the game gets a new position (a move, a correction, the result) and set again when move_at changes; when
    # it fires, the game is checked again, so a timer that missed a change (round switch, game gone) does
    # nothing. What viewers look at does not matter: the game list shows every game's chances.
    def _reclock_target(self, g):
        """(ply, fen, wall time of the recalculation) for g's current position, or None if none is due."""
        ply = g.ply
        a = g.analysis.get(ply)
        if g.result != "*" or not g.move_at or not a or a.get("fen") != g.fens[ply]:
            return None
        used = (a.get("toby") or {}).get("clocks")
        if not used:
            return None
        side, tcfg = ply % 2, self.cfg["toby"]
        before = used[side]
        target = before - max(tcfg["reclock_min_s"], tcfg["reclock_share"] * before)
        if target < 1:
            return None  # the clock would run out first
        return ply, g.fens[ply], g.move_at + g.clocks_before(ply)[side] - target

    def schedule_reclock(self, g):
        """(Re)set g's recalculation timer from its current position and move_at."""
        self.cancel_reclock(g.key)
        if self.cfg["demo"]["enabled"]:
            return  # a replayed game's analysis is the one computed in advance (its clock runs faster anyway)
        t = self._reclock_target(g)
        if t is None:
            return
        ply, fen, at = t
        delay = max(0.0, at - time.time()) + 0.5
        self.reclock_timers[g.key] = asyncio.get_running_loop().call_later(delay, self._reclock_due, g.key, ply, fen)

    def cancel_reclock(self, key):
        h = self.reclock_timers.pop(key, None)
        if h:
            h.cancel()

    def _reclock_due(self, key, ply, fen):
        self.reclock_timers.pop(key, None)
        g = self.t.games.get(key)
        if g is None or not g.is_current(ply, fen) or g.result != "*":
            self.stats["reclock_stale"] += 1
            return
        t = self._reclock_target(g)
        if t is None:
            return
        if t[2] > time.time():  # move_at moved later since the timer was set
            self.schedule_reclock(g)
            return
        self.stats["reclock_due"] += 1
        task = asyncio.get_running_loop().create_task(
            self.toby_q.put({"key": key, "ply": ply, "fen": fen, "t": time.time(), "redo": True}, True))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    # ---- reuse of results --------------------------------------------------------------------------
    # The same search is often asked for twice: the position after a likely move is searched for the AI coach
    # (refutation) or by Toby for the move's re-evaluation, and then the move is played and the new position
    # needs the same search; in the backfill the order is the other way round (the later position is analysed
    # first, and the earlier one's re-evaluation of the move played finds it).
    CACHE_MAX = 20000

    @staticmethod
    def _remember(cache, key, val, cap):
        cache[key] = val
        cache.move_to_end(key)
        while len(cache) > cap:
            cache.popitem(last=False)

    async def _sf_full(self, sf, moves, fen, step):
        """Our Stockfish's multi-line search of the position after moves (fen), from the cache if it was done."""
        res = self.sf_cache.get(fen)
        if res is not None:
            self.sf_cache.move_to_end(fen)
            self.stats["sf_reused"] += 1
            return res
        t0 = time.time()
        res = await sf.analyse(moves)
        self.busy[step] += time.time() - t0
        self._remember(self.sf_cache, fen, res, self.CACHE_MAX)
        return res

    def _clocks_close(self, used, now):
        """Clocks near enough to reuse Toby's answer: the same rule as the recalculation on the clock."""
        tcfg = self.cfg["toby"]
        return all(abs(u - n) < max(tcfg["reclock_min_s"], tcfg["reclock_share"] * u) for u, n in zip(used, now))

    async def _toby_raw(self, toby, g, moves, fen, white, black, wt, bt, step, fresh=False):
        """Toby's raw answer for the position after moves (fen) of game g. Reused if it was computed for the same
        ratings and close enough clocks. Returns (raw, [wt, bt] it was computed with)."""
        key = (g.key, len(moves), fen)
        c = self.toby_cache.get(key)
        if c and not fresh and c[0] == (white, black) and self._clocks_close(c[1], (wt, bt)):
            self.toby_cache.move_to_end(key)
            self.stats["toby_reused"] += 1
            return c[2], list(c[1])
        t0 = time.time()
        raw = await toby.analyse(g.key, moves, white, black, g.base, g.inc, wt, bt)
        self.busy[step] += time.time() - t0
        self._remember(self.toby_cache, key, ((white, black), (wt, bt), raw), self.CACHE_MAX)
        return raw, [wt, bt]

    @staticmethod
    def _game_over(fen):
        return chess.Board(fen).is_game_over(claim_draw=False)

    # ---- workers ----------------------------------------------------------------------------
    async def sf_worker(self, idx):
        sf = Stockfish(self.cfg, idx)
        self.engines.append(sf)
        while True:
            job, live = await self.sf_q.get()
            if live == "viewer":
                await self._viewer_sf(sf, job)
                continue
            g, verdict = self._check(job, live, self.sf_q, "sf")
            if verdict == "drop":
                continue
            if verdict == "demote":
                self.stats["sf_demoted"] += 1
                if self.cfg["backfill"]:
                    await self.sf_q.put(job, False, self._level(job, False))
                continue
            if self._game_over(job["fen"]):
                continue
            a = self._slot(g, job["ply"], job["fen"])
            if not a.get("sf"):
                try:
                    res = await self._sf_full(sf, g.moves[: job["ply"]], job["fen"], "sf")
                except Exception:
                    self.stats["sf_errors"] += 1
                    await asyncio.sleep(1)
                    continue
                if g.fen_at(job["ply"]) != job["fen"]:
                    continue
                a = self._slot(g, job["ply"], job["fen"])
                a["sf"] = res
                self.stats["sf_done"] += 1
                if live:
                    self.lat["sf"].append((time.time(), time.time() - job["t"]))
                await self.publish("analysis", {"key": g.key, "ply": job["ply"], "fen": job["fen"],
                                                "stage": "sf", "data": res})
            await self.toby_q.put(job, live, self._level(job, live))

    async def toby_worker(self, idx):
        toby = Toby(self.cfg, idx)
        try:
            await toby.start()
        except Exception:
            log.exception("toby %d did not start", idx)
        fcfg = self.cfg["features"]
        # our Stockfish for the checks of likely moves (side by side) and the refutation lines for the AI coach
        # (started on first use)
        refsf = [Stockfish(self.cfg, 100 * (k + 1) + idx)
                 for k in range(max(1, int(self.cfg["stockfish"].get("check_engines") or 1)))]
        self.engines += [toby] + refsf
        while True:
            job, live = await self.toby_q.get()
            if live == "viewer":
                await self._viewer_toby(toby, job)
                continue
            g, verdict = self._check(job, live, self.toby_q, "toby")
            if verdict == "drop":
                continue
            if verdict == "demote":
                self.stats["toby_demoted"] += 1
                if self.cfg["backfill"]:
                    await self.toby_q.put(job, False, self._level(job, False))
                continue
            ply = job["ply"]
            a = self._slot(g, ply, job["fen"])
            if not a.get("toby") or job.get("redo"):
                old = a.get("toby")
                white, black = g.ratings()
                wt, bt = self.clocks_now(g, ply)
                try:
                    raw, (wt, bt) = await self._toby_raw(toby, g, g.moves[:ply], job["fen"], white, black, wt, bt,
                                                         "toby", fresh=bool(job.get("redo")))
                except Exception:
                    self.stats["toby_errors"] += 1
                    continue
                if g.fen_at(ply) != job["fen"]:
                    continue
                res = toby_summary(raw, ply % 2 == 0, fcfg)
                res["ratings"] = [white, black]
                res["clocks"] = [wt, bt]  # the clocks Toby was given (also when its answer was reused)
                # quality on the scale of practical chances: where our Stockfish and Toby disagree about a likely
                # move, Toby computes the position after it (kept when the position is recalculated for the clock)
                sfa, wtm = a.get("sf"), ply % 2 == 0
                # "↑": Toby's two rating-only distributions (same process) while our Stockfish checks the likely
                # moves (its own process); done before the re-evaluation, which needs Toby again
                level = None
                level_task = None if old else asyncio.create_task(
                    self._stronger(toby, g.moves[:ply], white if wtm else black))
                if old and "sfCheck" in old:
                    checks, reeval = old["sfCheck"], old.get("reeval") or {}
                else:
                    checks = await self._sf_check(refsf, g.moves[:ply], sfa, res)
                    if level_task:
                        level = await level_task
                    reeval = {}
                    cands = reeval_candidates(res, sfa, checks, wtm, fcfg)
                    for uci in cands:
                        r = await self._reeval(toby, g, ply, uci, white, black, wt, bt)
                        if r:
                            reeval[uci] = [round(x, 4) for x in r]
                    if g.fen_at(ply) != job["fen"]:
                        continue
                res["sfCheck"], res["reeval"] = checks, reeval
                update_cp_loss(res, sfa, checks, wtm)
                apply_reeval(res, reeval, wtm)
                grade(res, wtm, fcfg, ply)
                if level_task and level is None:
                    level = await level_task
                if level:
                    res["level"] = level
                    mark_stronger(res, fcfg["stronger_gain"])  # after the re-evaluation: only a move that keeps the chances
                a = self._slot(g, ply, job["fen"])
                if old:  # recalculated with a later clock
                    self.stats["toby_reclocked"] += 1
                    if old.get("level"):
                        res["level"] = old["level"]
                        mark_stronger(res, self.cfg["features"]["stronger_gain"])
                    if max(abs(x - y) for x, y in zip(old["wdl"], res["wdl"])) >= 0.03:
                        for k in [k for k in a if k.startswith("llm")]:
                            a.pop(k)           # texts describe the old chances: written again on request
                        a.pop("explain", None)
                a["toby"] = res
                self.grade_played(g, ply)              # the move played from here, if the next position is known
                await self.confirm_played(toby, g, ply)
                prev = self.grade_played(g, ply - 1)   # the move that led here
                if await self.confirm_played(toby, g, ply - 1):
                    prev = g.analysis[ply - 1]["toby"]
                self.stats["toby_done"] += 1
                if live:
                    self.schedule_reclock(g)
                if live:
                    self.lat["toby"].append((time.time(), time.time() - job["t"]))
                await self.publish("analysis", {"key": g.key, "ply": ply, "fen": job["fen"],
                                                "stage": "toby", "data": res})
                if prev:
                    await self.publish("analysis", {"key": g.key, "ply": ply - 1, "fen": g.fen_at(ply - 1),
                                                    "stage": "toby", "data": prev})
                if live and self.llm is not None:
                    await self._refute(refsf[0], g, ply, job, a)
            # AI coach texts are written on request (POST /api/coach) unless llm.auto is set
            if self.llm is not None and self.cfg["llm"].get("auto"):
                await self.llm.enqueue(job, live)

    def grade_played(self, g, ply):
        """Grade the move played from ply with Toby's chances in the position after it (features.set_played),
        once both positions have Toby's analysis. Returns the position's Toby result if the move's value changed."""
        if ply < 0 or ply >= len(g.moves):
            return None
        a, nx = g.analysis.get(ply) or {}, g.analysis.get(ply + 1) or {}
        t, tn = a.get("toby"), nx.get("toby")
        if not t or not tn or a.get("fen") != g.fen_at(ply) or nx.get("fen") != g.fen_at(ply + 1):
            return None
        before = (t.get("played") or {}).get("es")
        wtm = ply % 2 == 0
        s0, s1 = a.get("sf") or {}, nx.get("sf") or {}
        cpl = None  # objective cost from our Stockfish before and after (only guards against marking a near-best move)
        if s0.get("cp") is not None and s1.get("cp") is not None:
            cpl = max(0, (s0["cp"] - s1["cp"]) if wtm else (s1["cp"] - s0["cp"]))
        set_played(t, g.moves[ply], g.sans[ply], tn["wdl"], wtm, cpl)
        fcfg = self.cfg["features"]
        grade(t, wtm, fcfg, ply)
        if t.get("level"):
            mark_stronger(t, fcfg["stronger_gain"])
        return t if t["played"]["es"] != before else None

    async def confirm_played(self, toby, g, ply):
        """A ? or ?? of the move played from ply compares Toby's chances after it with the best option's value
        from the position before. Before the mark stays, Toby values that option from the position after it too
        (one call, only for such a mark), so both are valued alike. Returns True if the grading changed."""
        a = g.analysis.get(ply) or {}
        t = a.get("toby")
        pl = (t or {}).get("played")
        if not pl or pl.get("cls") != "mistake":
            return False
        fcfg, wtm = self.cfg["features"], ply % 2 == 0
        best = best_option(t, fcfg)
        if not best or best.get("reeval") or best.get("played") or not t.get("ratings") or not t.get("clocks"):
            return False
        (white, black), (wt, bt) = t["ratings"], t["clocks"]
        r = await self._reeval(toby, g, ply, best["uci"], white, black, wt, bt)
        if not r or g.fen_at(ply) != a.get("fen") or g.analysis.get(ply, {}).get("toby") is not t:
            return False
        t.setdefault("reeval", {})[best["uci"]] = [round(x, 4) for x in r]
        apply_reeval(t, {best["uci"]: r}, wtm)
        grade(t, wtm, fcfg, ply)
        if t.get("level"):
            mark_stronger(t, fcfg["stronger_gain"])
        return True

    async def _stronger(self, toby, moves, own):
        """What players stronger by toby.stronger_gap choose here (Toby's rating-only distributions for the own
        rating and the stronger one): kept for the AI coach, and mark_stronger flags the move they choose clearly
        more often (the "↑" on the board). Returns res["level"] or None."""
        gap = int(self.cfg["toby"].get("stronger_gap") or 0)
        if not gap or not own:
            return None
        strong = min(2800, int(own) + gap)
        t0 = time.time()
        try:
            d = await toby.curve(moves, [int(own), strong], n=8)
        except Exception:
            self.stats["level_errors"] += 1
            return None
        finally:
            self.busy["stronger"] += time.time() - t0
        return {"own": int(own), "strong": strong, "distOwn": d[0], "distStrong": d[1]}

    async def _sf_check(self, sfs, moves, sfa, res):
        """Our Stockfish on each likely human move (p >= features.sf_check_min_p, except its own best move), one
        search per move with stockfish.check_nodes: deeper than the position's multi-line search, which shares its
        nodes among 5 moves. Returns {uci: line} (kept with the position, also shown as the move's engine line)."""
        if not sfa or not sfa.get("lines"):
            return {}
        min_p = self.cfg["features"]["sf_check_min_p"]
        todo = [m["uci"] for m in res["moves"] if m["p"] >= min_p and m["uci"] != sfa.get("best")]
        out = {}

        async def run(sf, ucis):  # one engine's share, one move after another
            for uci in ucis:
                t0 = time.time()
                try:
                    r = await sf.analyse(moves, root=[uci], nodes=self.cfg["stockfish"]["check_nodes"])
                except Exception:
                    self.stats["check_errors"] += 1
                    continue
                finally:
                    self.busy["check"] += time.time() - t0
                for l in r["lines"]:
                    out[l["uci"]] = {k: l[k] for k in ("san", "cp", "mate", "wp", "pv", "pvUci")}
                self.stats["check_done"] += 1
        await asyncio.gather(*(run(sf, todo[k::len(sfs)]) for k, sf in enumerate(sfs)))
        return out

    async def _reeval(self, toby, g, ply, uci, white, black, wt, bt):
        """Toby's chances (W/D/L, white's view) in the position after move uci from ply; the mover gets the
        increment. A position that is over is scored directly."""
        b = chess.Board(g.fen_at(ply))
        b.push_uci(uci)
        if b.is_game_over(claim_draw=False):
            o = b.outcome(claim_draw=False)
            return [1.0, 0.0, 0.0] if o.winner is chess.WHITE else [0.0, 0.0, 1.0] if o.winner is chess.BLACK else [0.0, 1.0, 0.0]
        if ply % 2 == 0:
            wt += g.inc or 0
        else:
            bt += g.inc or 0
        try:
            # the same call as Toby's analysis of that position once the move is played (then reused)
            raw, _ = await self._toby_raw(toby, g, g.moves[:ply] + [uci], b.fen(), white, black, wt, bt, "reeval")
        except Exception:
            self.stats["reeval_errors"] += 1
            return None
        w, d, l = raw["pos_wdl"]
        t = (w + d + l) or 1
        mover = [w / t, d / t, l / t]  # side to move after the move
        self.stats["reeval_done"] += 1
        return mover if ply % 2 == 1 else mover[::-1]
    async def _refute(self, sf, g, ply, job, a):
        """The AI coach's extra searches of a position: the opponent's threat (see _threat), then, if a likely human
        move (>= 10 %) is dubious or a mistake and not the engine's choice, the position after it, so the AI
        description can say *why* the natural move fails."""
        await self._threat(sf, g, ply, job, a)
        t, best = a["toby"], (a.get("sf") or {}).get("best")
        cand = next((m for m in t["moves"][:3] if m["p"] >= 0.10 and m["cls"] in ("dubious", "mistake")
                     and m["uci"] != best), None)
        if cand is None:
            return
        b = chess.Board(job["fen"])
        b.push_uci(cand["uci"])
        try:  # the same search as the next position's if this move is played (then reused)
            res = await self._sf_full(sf, g.moves[:ply] + [cand["uci"]], b.fen(), "refute")
        except Exception:
            self.stats["refute_errors"] += 1
            return
        if g.fen_at(ply) != job["fen"]:
            return
        t["refute"] = {"uci": cand["uci"], "san": cand["san"], "fen": b.fen(), "sf": res}
        self.stats["refute_done"] += 1

    async def _threat(self, sf, g, ply, job, a):
        """What the opponent would play if the side to move passed (Lichess "show threat"): one Stockfish search
        of the null-move position (stockfish.threat_nodes), kept as a["threat"] for the AI coach's facts (None
        where a pass means nothing: in check, or few pieces left). Once per position."""
        if "threat" in a:
            return
        t0 = time.time()
        try:
            a["threat"] = await threat_search(sf, job["fen"], self.cfg["stockfish"]["threat_nodes"])
        except Exception:
            self.stats["threat_errors"] += 1
            return
        finally:
            self.busy["threat"] += time.time() - t0
        self.stats["threat_done"] += 1

    # ---- viewers' own lines (on request, not stored, not published) ------------------------------
    VIEWER_MAX = 12  # queued + running viewer positions; beyond that requests are refused (busy)

    async def analyse_line(self, g, base_ply, moves, fen):
        """Stockfish + Toby for a position the viewer reached with their own moves from game ply base_ply.
        Served after live positions and before backfill. Returns {sf, toby} (either may be None)."""
        if self.viewer_busy >= self.VIEWER_MAX:
            return None
        self.viewer_busy += 1
        job = {"key": g.key, "ply": base_ply, "fen": fen, "moves": g.moves[:base_ply] + moves,
               "fut": asyncio.get_running_loop().create_future(), "res": {"fen": fen}, "t": time.time()}
        try:
            await self.sf_q.put_viewer(job)
            res = await job["fut"]
            # kept (bounded) so a tap on an arrow in the viewer's line can be explained without recomputing
            self.line_results[fen] = res
            while len(self.line_results) > 2000:
                self.line_results.popitem(last=False)
            return res
        finally:
            job["cancelled"] = True  # the viewer went away or the answer was sent: workers skip it
            self.viewer_busy -= 1

    async def sf_after(self, moves):
        """Stockfish only, at viewer priority (position after a move a viewer asked to have explained)."""
        if self.viewer_busy >= self.VIEWER_MAX:
            return None
        self.viewer_busy += 1
        job = {"moves": moves, "sf_only": True, "fut": asyncio.get_running_loop().create_future(), "res": {}}
        try:
            await self.sf_q.put_viewer(job)
            return (await job["fut"]).get("sf")
        finally:
            job["cancelled"] = True
            self.viewer_busy -= 1

    async def _viewer_sf(self, sf, job):
        if job.get("cancelled"):
            return
        try:
            b = chess.Board()
            for u in job["moves"]:
                b.push_uci(u)
            job["res"]["sf"] = await self._sf_full(sf, job["moves"], b.fen(), "viewer")
        except Exception:
            job["res"]["sf"] = None
        self.stats["viewer_sf"] += 1
        if job.get("sf_only"):
            if not job["fut"].done():
                job["fut"].set_result(job["res"])
            return
        await self.toby_q.put_viewer(job)

    CURVE_GRID = list(range(1000, 2801, 200))  # "moves by rating" graph: ratings asked from Toby

    async def by_rating(self, moves, fen):
        """Move distribution of players rated 1000..2800 in the position after moves (Toby's `level ... dist`),
        at viewer priority, cached per FEN. Returns {grid, moves: [{uci, san, ps}]} or None when busy."""
        if fen in self.curves_fixed:
            return self.curves_fixed[fen]
        if fen in self.curves:
            return self.curves[fen]
        if self.viewer_busy >= self.VIEWER_MAX:
            return None
        self.viewer_busy += 1
        job = {"moves": moves, "curve": True, "fut": asyncio.get_running_loop().create_future()}
        try:
            await self.toby_q.put_viewer(job)
            res = await job["fut"]
            if res:
                self.curves[fen] = res
                while len(self.curves) > 2000:
                    self.curves.popitem(last=False)
            return res
        finally:
            job["cancelled"] = True
            self.viewer_busy -= 1

    async def _curve(self, toby, job):
        res = None
        try:
            dists = await toby.curve(job["moves"], self.CURVE_GRID)
            # lines: every move that is in the top 3 at some rating (at most 6), probabilities at each rating
            keep = []
            for d in dists:
                for m in d[:3]:
                    if m["uci"] not in keep and m["p"] >= 0.03:
                        keep.append(m["uci"])
            keep = sorted(keep, key=lambda u: -max(next((m["p"] for m in d if m["uci"] == u), 0) for d in dists))[:6]
            san = {m["uci"]: m["san"] for d in dists for m in d}
            res = {"grid": self.CURVE_GRID,
                   "moves": [{"uci": u, "san": san[u],
                              "ps": [round(next((m["p"] for m in d if m["uci"] == u), 0.0), 4) for d in dists]}
                             for u in keep]}
            self.stats["curves"] += 1
        except Exception:
            log.exception("by-rating curve failed")
            self.stats["curve_errors"] += 1
        if not job["fut"].done():
            job["fut"].set_result(res)

    async def level(self, moves, own, strong):
        """What players rated own and strong choose in the position after moves (for the AI coach), at viewer
        priority. Returns {own, strong, distOwn, distStrong} or None."""
        if self.viewer_busy >= self.VIEWER_MAX:
            return None
        self.viewer_busy += 1
        job = {"moves": moves, "elos": [own, strong], "fut": asyncio.get_running_loop().create_future()}
        try:
            await self.toby_q.put_viewer(job)
            d = await job["fut"]
            return {"own": own, "strong": strong, "distOwn": d[0], "distStrong": d[1]} if d else None
        finally:
            job["cancelled"] = True
            self.viewer_busy -= 1

    async def _viewer_toby(self, toby, job):
        if job.get("cancelled"):
            return
        t0 = time.time()
        try:
            await self._viewer_toby_job(toby, job)
        finally:
            self.busy["viewer_toby"] += time.time() - t0

    async def _viewer_toby_job(self, toby, job):
        if job.get("curve"):
            await self._curve(toby, job)
            return
        if job.get("elos"):
            try:
                d = await toby.curve(job["moves"], job["elos"], n=8)
            except Exception:
                self.stats["level_errors"] += 1
                d = None
            if not job["fut"].done():
                job["fut"].set_result(d)
            return
        g = self.t.games.get(job["key"])
        res = None
        if g is not None:
            white, black = g.ratings()
            wt, bt = g.clocks_before(job["ply"])  # clocks of the branch point
            try:
                raw = await toby.analyse(g.key, job["moves"], white, black, g.base, g.inc, wt, bt)
                res = toby_summary(raw, len(job["moves"]) % 2 == 0, self.cfg["features"])
                res["ratings"] = [white, black]
                update_cp_loss(res, job["res"].get("sf"), {}, len(job["moves"]) % 2 == 0)
            except Exception:
                self.stats["viewer_toby_errors"] += 1
        job["res"]["toby"] = res
        self.stats["viewer_toby"] += 1
        if not job["fut"].done():
            job["fut"].set_result(job["res"])

    def status(self):
        def pct(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None
        return {
            "llm": self.llm.status() if self.llm else None,
            "queues": {"sf": self.sf_q.sizes(), "toby": self.toby_q.sizes()},
            "views": sorted(set(self.views.values())),
            "stats": dict(self.stats),
            # engine seconds per step since the start: sf (our Stockfish, positions), check (our Stockfish, likely
            # moves, run by the Toby workers), toby, reeval, stronger (Toby), refute, viewer, viewer_toby
            "busy_s": {k: round(v) for k, v in sorted(self.busy.items())}, "uptime_s": round(time.time() - self.started),
            "cached": {"sf": len(self.sf_cache), "toby": len(self.toby_cache)},
            "latency_live_s_last10min": {k: {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "max": pct(xs, 1)}
                                         for k, xs in ((k, [x for t, x in v if t > time.time() - 600]) for k, v in self.lat.items())},
        }

    def start(self):
        d = self.cfg["_derived"]
        tasks = [asyncio.create_task(self.sf_worker(i)) for i in range(d["stockfish_instances"])]
        tasks += [asyncio.create_task(self.toby_worker(i)) for i in range(d["toby_processes"])]
        return tasks

    async def stop(self, tasks):
        """Cancel the worker tasks and end their engine processes (so a command line tool exits cleanly)."""
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(e.kill() if isinstance(e, Toby) else e.close() for e in self.engines),
                             return_exceptions=True)
        self.engines.clear()
