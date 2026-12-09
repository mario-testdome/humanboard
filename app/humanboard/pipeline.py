"""Analysis of positions: our Stockfish and Toby side by side (-> LLM), plain FIFO queues and stale-job handling.

A new position goes to both queues at once. Toby's first answer is published as soon as it is there (arrows and
chances, no marks) and queues our Stockfish's checks of the moves it shows; its final answer (deepened, waited for at
most timing deep_wait_s) brings the marks; the engine stage comes from our Stockfish's own search; the checks update
the position when they are done (see docs/architecture.md, "Pipeline").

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
import json
import logging
import time

import chess

from .coachfacts import threat_search
from .engines import Stockfish, Toby
from .features import check_set, first_view, grade, set_after, toby_summary, update_cp_loss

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
        self.max_live = 0  # most game positions queued at once at levels view and shown (status)

    @staticmethod
    def ident(job):
        return job["key"], job["ply"], job["fen"], job.get("kind", "pos")

    def oldest_wait(self):
        """Seconds the oldest game position on a viewer's board or on screens (levels view and shown) has been
        waiting since its move."""
        now = time.time()
        ts = [v[2].get("t", now) for v in self.pending.values() if v[0] in ("view", "shown")]
        return now - min(ts) if ts else 0.0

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
            self.max_live = max(self.max_live, sum(1 for v in self.pending.values() if v[0] in ("view", "shown")))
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
        self.check_queued = {}       # (key, ply, fen) -> moves queued for our Stockfish's checks
        self.final_checked = set()   # (key, ply, fen) whose final check job is done
        self.completed = set()       # (key, ply, fen) whose analysis is complete (_maybe_done)
        self.on_done = None          # called with (game, ply) when a position's analysis is complete
        self.relief_until = 0.0      # backlog relief (Toby's first answer only) was last on until then

    # ---- enqueue -------------------------------------------------------------------------
    async def position_added(self, g, ply, live, head=False):
        """Queue a position for analysis (live = it is the current position of its game; head = the current
        position of a finished game, analysed before the rest of the backfill)."""
        fen = g.fen_at(ply)
        if fen is None:
            return
        a = g.analysis.get(ply)
        done = self._complete(a, fen)
        if ply == g.ply:
            # the game changed (move, correction, result): its timer is set again from this position's analysis
            # (at once if it is already analysed, else after Toby)
            if done:
                self.schedule_reclock(g)
            else:
                self.cancel_reclock(g.key)
        if not live and not self.cfg["backfill"]:
            return
        if done or self._game_over(fen):
            return
        job = {"key": g.key, "ply": ply, "fen": fen, "t": time.time()}
        if head:
            job["head"] = True
        await self.sf_q.put(dict(job), live, self._level(job, live))
        await self.toby_q.put(dict(job), live, self._level(job, live))

    @staticmethod
    def _complete(a, fen):
        """The position's analysis is there: our Stockfish's search and Toby's final answer."""
        return bool(a and a.get("fen") == fen and a.get("sf") and a.get("toby") and a["toby"].get("final", True))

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
        if ply not in queued and fen and self.held.get(g.key) != ply and not self._complete(a, fen) \
                and not self._game_over(fen):
            # not queued (no backfill, or dropped): queue it now
            job = {"key": g.key, "ply": ply, "fen": fen, "t": time.time()}
            if not (a and a.get("fen") == fen and a.get("sf")):
                await self.sf_q.put(dict(job), False, "view")
            if not (a and a.get("fen") == fen and (a.get("toby") or {}).get("final", False)):
                await self.toby_q.put(dict(job), False, "view")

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

    async def _toby_raw(self, toby, g, moves, fen, white, black, wt, bt, step, fresh=False, deep_wait=0.0,
                        on_first=None):
        """Toby's raw answer for the position after moves (fen) of game g (deep_wait, on_first: engines.Toby).
        Reused if it was computed for the same ratings and close enough clocks. Returns (raw, [wt, bt] it was
        computed with)."""
        key = (g.key, len(moves), fen)
        c = self.toby_cache.get(key)
        if c and not fresh and c[0] == (white, black) and self._clocks_close(c[1], (wt, bt)):
            self.toby_cache.move_to_end(key)
            self.stats["toby_reused"] += 1
            return c[2], list(c[1])
        t0 = time.time()
        raw = await toby.analyse(g.key, moves, white, black, g.base, g.inc, wt, bt, deep_wait=deep_wait,
                                 on_first=on_first)
        self.busy[step] += time.time() - t0
        self._remember(self.toby_cache, key, ((white, black), (wt, bt), raw), self.CACHE_MAX)
        return raw, [wt, bt]

    @staticmethod
    def _game_over(fen):
        return chess.Board(fen).is_game_over(claim_draw=False)

    # ---- workers ----------------------------------------------------------------------------
    async def sf_worker(self, idx):
        """Our Stockfish: a position's search (published as the engine stage), its threat search for the AI coach,
        and the check jobs (the moves Toby shows, see _queue_checks)."""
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
            if job.get("kind", "pos") != "pos":
                await self._run_checks(sf, g, job, live)
                continue
            ply = job["ply"]
            a = self._slot(g, ply, job["fen"])
            if not a.get("sf"):
                try:
                    res = await self._sf_full(sf, g.moves[:ply], job["fen"], "sf")
                except Exception:
                    self.stats["sf_errors"] += 1
                    await asyncio.sleep(1)
                    continue
                if g.fen_at(ply) != job["fen"]:
                    continue
                a = self._slot(g, ply, job["fen"])
                a["sf"] = res
                self.stats["sf_done"] += 1
                if live:
                    self.lat["sf"].append((time.time(), time.time() - job["t"]))
                await self.publish("analysis", {"key": g.key, "ply": ply, "fen": job["fen"], "stage": "sf", "data": res})
                t = a.get("toby")
                if t and t.get("final", True):
                    update_cp_loss(t, res, a.get("checks"), ply % 2 == 0)
            if live and self.llm is not None:
                await self._threat(sf, g, ply, job, a)
            self._maybe_done(g, ply, job, live)

    def _deep_wait(self, live):
        """Seconds Toby waits for its deepened answer: timing.deep_wait_s, or 0 (the first answer) while live
        positions wait in the queue longer than timing.backlog_s (backlog relief), so the marks keep the budget."""
        d = self.cfg["_derived"]
        if self.toby_q.oldest_wait() > d["backlog_s"]:
            self.stats["toby_relief"] += 1
            self.relief_until = time.time() + 1.0
            return 0.0
        return d["deep_wait_s"]

    async def toby_worker(self, idx):
        """Toby: its first answer is shown at once (arrows and chances, no marks) and starts our Stockfish's checks
        of the moves it shows; its final answer (deepened, see engines.Toby) brings the marks."""
        toby = Toby(self.cfg, idx)
        try:
            await toby.start()
        except Exception:
            log.exception("toby %d did not start", idx)
        self.engines.append(toby)
        fcfg = self.cfg["features"]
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
            ply, fen = job["ply"], job["fen"]
            if self._game_over(fen):
                continue
            a = self._slot(g, ply, fen)
            old = a.get("toby")
            if old and old.get("final", True) and not job.get("redo"):
                continue
            if old and not old.get("final", True):
                old = None
            white, black = g.ratings()
            wt, bt = self.clocks_now(g, ply)
            wtm = ply % 2 == 0

            async def first(raw1, g=g, ply=ply, fen=fen, job=job, live=live, ratings=[white, black]):
                job["first_seen"] = True
                if g.fen_at(ply) != fen:
                    return
                r1 = toby_summary(raw1, wtm, fcfg, ply)
                a1 = self._slot(g, ply, fen)
                if live:
                    self.lat["first"].append((time.time(), time.time() - job["t"]))
                if not a1.get("toby"):
                    view = dict(first_view(r1), ratings=ratings)
                    a1["toby"] = view
                    await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": "toby", "data": view})
                await self._queue_checks(g, ply, job, live, r1)
            try:
                raw, (wt, bt) = await self._toby_raw(toby, g, g.moves[:ply], fen, white, black, wt, bt, "toby",
                                                     fresh=bool(job.get("redo")), deep_wait=self._deep_wait(live),
                                                     on_first=first)
            except Exception:
                self.stats["toby_errors"] += 1
                continue
            if g.fen_at(ply) != fen:
                continue
            self.stats["toby_deep" if raw.get("deep") else "toby_first_only"] += 1
            if live and not job.get("first_seen"):
                self.lat["first"].append((time.time(), time.time() - job["t"]))
            if live and raw.get("deep"):  # the deepened answer: from the move, and after Toby's first answer
                self.lat["deep"].append((time.time(), time.time() - job["t"]))
                self.lat["deep_gap"].append((time.time(), (raw["ms"] - raw["ms_first"]) / 1000))
            res = toby_summary(raw, wtm, fcfg, ply)
            res.update(ratings=[white, black], clocks=[wt, bt], final=True)  # the clocks Toby was given
            a = self._slot(g, ply, fen)
            res["sfCheck"] = a.setdefault("checks", {})
            update_cp_loss(res, a.get("sf"), res["sfCheck"], wtm)
            if old:  # recalculated with a later clock
                self.stats["toby_reclocked"] += 1
                if max(abs(x - y) for x, y in zip(old["wdl"], res["wdl"])) >= 0.03:
                    for k in [k for k in a if k.startswith("llm")]:
                        a.pop(k)           # texts describe the old chances: written again on request
                    a.pop("explain", None)
            a["toby"] = res
            self.grade_played(g, ply)               # the move played from here, if the next position is known
            prev = self.grade_played(g, ply - 1)    # the move that led here
            self.stats["toby_done"] += 1
            if live:
                self.lat["marks"].append((time.time(), time.time() - job["t"]))
                self.schedule_reclock(g)
            await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": "toby", "data": res})
            if prev:
                await self.publish("analysis", {"key": g.key, "ply": ply - 1, "fen": g.fen_at(ply - 1),
                                                "stage": "toby", "data": prev})
            await self._queue_checks(g, ply, job, live, res, final=True)

    # ---- our Stockfish's checks of the moves Toby shows ------------------------------------------------------------
    async def _queue_checks(self, g, ply, job, live, res, final=False):
        """Queue a check job for the moves of res our Stockfish has not searched yet (features.check_set): from
        Toby's first answer as soon as it is there (in parallel with Toby's deepening), and from the final answer
        the moves it adds. The final answer always queues one (possibly empty): it ends the position's analysis
        (refutation for the AI coach, on_done)."""
        fen = job["fen"]
        a = self._slot(g, ply, fen)
        k = (g.key, ply, fen)
        queued = self.check_queued.setdefault(k, set())
        todo = [u for u in check_set(res, self.cfg["features"]) if u not in a.get("checks", {}) and u not in queued]
        if not todo and not final:
            return
        queued.update(todo)
        cj = {"key": g.key, "ply": ply, "fen": fen, "t": job["t"], "kind": "final" if final else "check",
              "moves": todo}
        await self.sf_q.put(cj, live, self._level(job, live))

    async def _run_checks(self, sf, g, job, live):
        ply, fen, wtm = job["ply"], job["fen"], job["ply"] % 2 == 0
        a = self._slot(g, ply, fen)
        checks = a.setdefault("checks", {})
        lines = {l["uci"] for l in (a.get("sf") or {}).get("lines") or []}
        todo = [u for u in job["moves"] if u not in checks and u not in lines]
        self.stats["check_moves_in_lines"] += sum(1 for u in job["moves"] if u in lines)
        if todo:
            got = await self._sf_check([sf], g.moves[:ply], todo)
            if g.fen_at(ply) != fen:
                return
            checks.update(got)
            t = a.get("toby")
            if t and t.get("final", True):
                t["sfCheck"] = checks
                update_cp_loss(t, a.get("sf"), checks, wtm)
                await self.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": "toby", "data": t})
        if job["kind"] == "final":
            if live and self.llm is not None and a.get("toby"):
                await self._refute(sf, g, ply, job, a)
            self.final_checked.add((g.key, ply, fen))
            self.lat["checks_per_position"].append((time.time(), len(checks)))  # a count, not seconds
            if live:
                self.lat["checks"].append((time.time(), time.time() - job["t"]))
            self._maybe_done(g, ply, job, live)

    def _maybe_done(self, g, ply, job, live):
        """A position's analysis is complete once our Stockfish's search and the final checks are done: then the AI
        coach text (llm.auto) and on_done (the demo pack builder waits for it)."""
        k = (g.key, ply, job["fen"])
        a = g.analysis.get(ply) or {}
        if k not in self.final_checked or not a.get("sf") or a.get("fen") != job["fen"] or k in self.completed:
            return
        self.completed.add(k)
        self.check_queued.pop(k, None)
        if live:
            self.lat["done"].append((time.time(), time.time() - job["t"]))
        if self.llm is not None and self.cfg["llm"].get("auto"):
            task = asyncio.get_running_loop().create_task(self.llm.enqueue(job, live))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
        if self.on_done is not None:
            self.on_done(g, ply)

    def grade_played(self, g, ply):
        """Grade the move played from ply (Toby's final answer there), like its arrow: from the same values. A move
        Toby did not list gets Toby's chances in the position after it (once that position has Toby's answer).
        Returns the position's Toby result if the grading changed."""
        if ply < 0 or ply >= len(g.moves):
            return None
        a, nx = g.analysis.get(ply) or {}, g.analysis.get(ply + 1) or {}
        t, tn = a.get("toby"), nx.get("toby")
        if not t or not t.get("final", True) or a.get("fen") != g.fen_at(ply):
            return None
        fcfg, wtm, uci = self.cfg["features"], ply % 2 == 0, g.moves[ply]
        before = json.dumps([t["moves"], t.get("played")], sort_keys=True)
        m = next((x for x in t["moves"] if x["uci"] == uci), None)
        if m is not None:
            m["played"] = True
            t["played"] = {"uci": uci}
        else:
            if not tn or nx.get("fen") != g.fen_at(ply + 1):
                return None
            m = {"uci": uci, "san": g.sans[ply], "p": 0.0, "played": True}
            set_after(m, tn["wdl"], wtm)
            s0, s1 = a.get("sf") or {}, nx.get("sf") or {}
            if s0.get("cp") is not None and s1.get("cp") is not None:  # objective cost, for the AI coach
                m["cpLoss"] = max(0, (s0["cp"] - s1["cp"]) if wtm else (s1["cp"] - s0["cp"]))
            t["played"] = m
        grade(t, wtm, fcfg, ply)
        return t if json.dumps([t["moves"], t.get("played")], sort_keys=True) != before else None

    async def _sf_check(self, sfs, moves, todo):
        """Our Stockfish on each move in todo, one search per move with stockfish.check_nodes (as deep as one line of
        the position's own search). Returns {uci: line} (kept with the position, also shown as the move's engine
        line)."""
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
        """Stockfish for a position the viewer reached with their own moves from game ply base_ply. Served after
        live positions and before backfill. Returns {fen, sf} (sf may be None). No Toby (nor AI coach): a human
        model is reliable only in positions humans reach, and a viewer's experiment often is not one (Toby gave
        a queen left hanging by a viewer only ~10 % of being taken)."""
        if self.viewer_busy >= self.VIEWER_MAX:
            return None
        self.viewer_busy += 1
        job = {"key": g.key, "ply": base_ply, "fen": fen, "moves": g.moves[:base_ply] + moves,
               "fut": asyncio.get_running_loop().create_future(), "res": {"fen": fen}, "t": time.time()}
        try:
            await self.sf_q.put_viewer(job)
            return await job["fut"]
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
        if not job["fut"].done():
            job["fut"].set_result(job["res"])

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
        """Toby on request for game positions: the "moves by rating" graph (curve) or the AI coach's stronger-player
        comparison (elos). Viewers' own lines never reach Toby (see analyse_line)."""
        if job.get("curve"):
            await self._curve(toby, job)
            return
        try:
            d = await toby.curve(job["moves"], job["elos"], n=8)
        except Exception:
            self.stats["level_errors"] += 1
            d = None
        if not job["fut"].done():
            job["fut"].set_result(d)

    def status(self):
        def pct(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None
        d = self.cfg["_derived"]
        return {
            "llm": self.llm.status() if self.llm else None,
            "queues": {"sf": self.sf_q.sizes(), "toby": self.toby_q.sizes()},
            # how the machine is used (hardware.plan / calibrate) and the wait timers (config "timing")
            "workers": {k: d.get(k) for k in ("cores", "device", "gpu", "toby_processes", "toby_threads",
                                              "stockfish_instances", "costs", "calibrated", "note")},
            "timers": {k: d.get(k) for k in ("marks_s", "deep_wait_s", "backlog_s", "first_p90_s", "deep_p90_s")},
            "mode": "relief" if time.time() < self.relief_until else "normal",
            "oldest_wait_s": round(self.toby_q.oldest_wait(), 2),
            "queue_max_live": {"sf": self.sf_q.max_live, "toby": self.toby_q.max_live},
            "views": sorted(set(self.views.values())),
            "stats": dict(self.stats),
            # engine seconds per step since the start: sf (our Stockfish, positions), check (our Stockfish, single
            # moves), toby, threat, refute, viewer, viewer_toby. Latency (live positions, seconds from the move):
            # first (Toby's first answer), sf (engine), marks (Toby's final answer), checks, done (all of it)
            "busy_s": {k: round(v) for k, v in sorted(self.busy.items())}, "uptime_s": round(time.time() - self.started),
            "cached": {"sf": len(self.sf_cache), "toby": len(self.toby_cache)},
            "latency_live_s_last10min": {k: {"n": len(xs), "p50": pct(xs, .5), "p90": pct(xs, .9), "p95": pct(xs, .95), "max": pct(xs, 1)}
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
