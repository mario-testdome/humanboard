"""Toby's output and what it means (marks, arrows, chances), the analysis queue and the Toby workers, the
machine plan, recalculation on the clock and the "moves by rating" curves (humanboard/analysis.py,
grading.py, engines.py, hardware.py)."""
import asyncio
import time
import chess
import pytest
from humanboard import constants as C
from humanboard.engines import TobyError, parse_block
from humanboard.grading import first_view, grade, toby_summary
from helpers import BLOCK, pgn, tournament, FakeToby


def test_parse_block_reads_moves_values_and_position():
    r = parse_block(BLOCK)
    assert [m["uci"] for m in r["moves"]] == ["e2e4", "d2d4", "f2f3"]
    e4 = r["moves"][0]
    assert e4["san"] == "e4" and e4["p"] == 0.55 and e4["es"] == 0.575 and e4["wdl"] == [400, 350, 250]
    assert r["pos_wdl"] == [395, 352, 253] and r["others"] == 0.05


def test_parse_block_without_position_wdl_fails():
    with pytest.raises(TobyError):
        parse_block([l for l in BLOCK if "position wdl" not in l])


def test_toby_summary_classes_chances_and_marks():
    s = toby_summary(parse_block(BLOCK), white_to_move=False)
    cls = {m["uci"]: m["cls"] for m in s["moves"]}
    assert cls == {"e2e4": "good", "d2d4": "good", "f2f3": "mistake"}
    assert s["wdl"] == [0.253, 0.352, 0.395]  # black to move: turned to White's point of view
    assert s["moves"][0]["wdl"] == [0.25, 0.35, 0.4]
    assert s["mine"] == pytest.approx(0.05)
    f3 = next(m for m in s["moves"] if m["uci"] == "f2f3")
    # marks against the best likely move (e4, 0.575 for the mover): f3 gives away 0.225
    assert f3["mark"] == "blunder" and f3["drop"] == pytest.approx(0.225) and "mark" not in s["moves"][0]
    assert set(f3) == {"uci", "san", "p", "wdl", "es", "cls", "mark", "drop"}  # nothing unused


def test_first_block_shows_the_arrows_and_their_probabilities_only():
    v = first_view(parse_block(BLOCK))
    assert v == {"final": False, "moves": [{"uci": "e2e4", "san": "e4", "p": 0.55}, {"uci": "d2d4", "san": "d4", "p": 0.35},
                                           {"uci": "f2f3", "san": "f3", "p": 0.05}]}


def test_best_option_is_a_likely_move():
    # f3 scores most, but fewer than BEST_MIN_P of players choose it: marks are measured against e4, not f3
    block = [l.replace("f2f3 san f3 prob 0.05 maia 0.15 wdl 200 300 500 es 0.350",
                       "f2f3 san f3 prob 0.01 maia 0.15 wdl 500 300 200 es 0.700") for l in BLOCK]
    s = toby_summary(parse_block(block), white_to_move=True)
    e4, f3 = s["moves"][0], next(m for m in s["moves"] if m["uci"] == "f2f3")
    assert e4["drop"] == 0 and "mark" not in e4 and f3["drop"] < 0
    assert s["best"] == "e2e4"  # named for the page's move card


def test_very_good_and_excellent_from_the_gain_over_the_average():
    def summary(es):
        block = [l.replace("f2f3 san f3 prob 0.05 maia 0.15 wdl 200 300 500 es 0.350",
                           f"f2f3 san f3 prob 0.05 maia 0.15 wdl 500 300 200 es {es}") for l in BLOCK]
        return toby_summary(parse_block(block), white_to_move=True)
    s = summary(0.650)
    f3 = next(m for m in s["moves"] if m["uci"] == "f2f3")
    grade(s, True, ply=C.PRAISE_MIN_PLY)
    # f3 is the best option; the average of the listed moves is 0.577, so f3 gains 0.073: "!"
    assert f3["drop"] == 0 and f3["mark"] == "very_good" and f3["cls"] == "good"
    assert s["moves"][0]["mark"] == "inaccuracy"  # e4 is now 0.075 behind f3
    grade(s, True, ply=C.PRAISE_MIN_PLY - 1)  # in the opening: no "!"
    assert "mark" not in f3
    s = summary(0.700)
    grade(s, True, ply=20)
    assert next(m for m in s["moves"] if m["uci"] == "f2f3")["mark"] == "excellent"


# ---- the queue and the Toby worker ---------------------------------------------------------------------------------
def test_queue_order_is_decided_when_a_worker_takes_a_job():
    from humanboard.analysis import Analyser

    async def go():
        t = tournament()
        p = Analyser(t.cfg, t, None)
        a, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3"], board="1.1", gid="ga"))
        b, _, _ = t.upsert(0, {"group": "A"}, pgn(["d2d4", "d7d5", "c2c4", "e7e6"], board="1.2", gid="gb"))
        for ply in range(5):
            await p.position_added(b, ply)   # nobody looks at these yet
        await p.position_added(a, 3, live=True)  # the current position of a game: on screens anyway
        await p.q.put({"key": a.key, "ply": 3, "fen": a.fens[3], "t": 0})  # queued once
        assert len(p.q.jobs) == 6
        # a viewer opens game B at ply 1 after they were queued: the order follows
        p.views[7] = (b.key, 1)
        out = [(await p.q.get()) for _ in range(6)]
        assert [(j["key"], j["ply"]) for j in out] == [("A-1-2", 1), ("A-1-2", 4), ("A-1-1", 3), ("A-1-2", 2), ("A-1-2", 3),
                                                       ("A-1-2", 0)]
    asyncio.run(go())


def test_queue_ranks():
    from humanboard.analysis import Analyser
    t = tournament()
    p = Analyser(t.cfg, t, None)
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3", "b8c6"], board="1.1", gid="ga"))
    job = lambda ply: {"key": g.key, "ply": ply, "fen": g.fens[ply]}
    assert p._rank(job(4)) == (1,) and p._rank(job(1)) == (3, 0)   # the current position / nobody looks
    p.views[1] = (g.key, 2)
    assert p._rank(job(2)) == (0,) and p._rank(job(4)) == (1,)
    assert p._rank(job(3)) < p._rank(job(1))                     # after the viewed one first
    p.wanted[(g.key, 0)] = time.time()                           # the AI coach waits for it
    assert p._rank(job(0)) == (0,)
    # graphs: first when someone waits for one, else after the analyses of the same kind of position
    p.curve_jobs["x"] = None
    assert p._rank({"kind": "curve", "fen": "x"}) == (0,)
    assert p._rank({"kind": "curve", "fen": "y", "key": g.key, "ply": 4}) == (1, 1)
    assert p._rank({"kind": "curve", "fen": "y", "key": g.key, "ply": 1}) == (3, 0, 1)
    # a finished game of an earlier round (read after a restart) waits for everything of the current round
    old, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5"], board="1.2", gid="go", result="1-0"), 1)
    t.upsert(0, {"group": "A"}, pgn(["d2d4"], board="2.1", gid="gn"), 2)
    p._cur = (0.0, 1)                                              # forget the cached current round
    oj = {"key": old.key, "ply": 1, "fen": old.fens[1]}
    assert p._rank(job(4)) < p._rank(oj) and p._rank({"kind": "curve", "fen": "z", "key": old.key, "ply": 1}) == (3, 2)
    assert p._rank(job(1)) < p._rank(oj)                          # an ongoing game stays ahead of an old round


def test_toby_worker_shows_the_arrows_first_then_marks_and_chances(monkeypatch):
    from humanboard import analysis as P
    monkeypatch.setattr(P, "Toby", FakeToby)
    events = []

    async def publish(event, data):
        events.append((data["ply"], data["data"]["final"], "wdl" in data["data"]))

    async def go():
        t = tournament()
        p = P.Analyser(t.cfg, t, publish)
        g, _, _ = t.upsert(0, {"group": "A"}, pgn([]))
        g.move_at = None
        await p.position_added(g, 0, live=True)
        w = asyncio.create_task(p.toby_worker(0))
        await asyncio.sleep(0.05)
        w.cancel()
        assert events == [(0, False, False), (0, True, True)]
        a = g.analysis[0]["toby"]
        assert a["final"] and a["ratings"] == [2000, 1900] and a["clocks"] == [5400, 5400]
        assert p.lat["first"] and p.lat["marks"] and p.stats["toby_done"] == 1
        # the game over or already analysed: not queued again
        await p.position_added(g, 0)
        assert not p.q.jobs
    asyncio.run(go())


def test_played_move_is_graded_like_its_arrow():
    from humanboard.analysis import Analyser

    def go(played, next_wdl=(0.2, 0.3, 0.5)):
        t = tournament()
        p = Analyser(t.cfg, t, None)
        g, _, _ = t.upsert(0, {"group": "A"}, pgn([played, "e7e5"]))
        res = toby_summary(parse_block(BLOCK), white_to_move=True, ply=0)
        res["final"] = True
        g.analysis[0] = {"fen": g.fens[0], "toby": res}
        first = p.grade_played(g, 0)
        g.analysis[1] = {"fen": g.fens[1], "toby": {"wdl": list(next_wdl), "moves": [], "final": True}}
        second = p.grade_played(g, 0)
        return res, first, second

    # f3 as Toby saw it: graded at once, from the same values as its arrow
    res, first, second = go("f2f3")
    assert first is res and second is None and res["played"]["mark"] == "blunder" == res["moves"][2]["mark"]
    # a move Toby did not list: valued with Toby's chances after it, once that position is analysed
    res, first, second = go("g1f3")
    pl = res["played"]
    assert first is None and second is res
    assert pl["uci"] == "g1f3" and pl["after"] and pl["es"] == 0.35 and pl["mark"] == "blunder"
    assert all(m["uci"] != "g1f3" for m in res["moves"])


def test_toby_waits_for_the_deepened_answer():
    from humanboard.engines import Toby

    deep = [l.replace("es 0.575", "es 0.540") for l in BLOCK]

    class LineToby(Toby):
        def __init__(self, lines, gap):
            super().__init__({"toby": {"path": "x"}}, 0)
            self.lines, self.gap, self.sent, self.proc = list(lines), gap, [], object()
            self.opts = ("g", 2000, 1900, 5400, 30)

        async def _send(self, s):
            self.sent.append(s)
            if s == "stop":
                self.lines = ["bestmove e2e4"]

        async def _line(self, timeout):
            if not self.lines:
                raise asyncio.TimeoutError
            line = self.lines.pop(0)
            if line == "WAIT":
                if self.gap > timeout:
                    await asyncio.sleep(timeout)
                    raise asyncio.TimeoutError
                await asyncio.sleep(self.gap)
                return self.lines.pop(0)
            return line

    stream = BLOCK + ["info string toby end stage 3", "WAIT"] + deep + ["info string toby end stage 3"]
    firsts = []

    async def on_first(raw):
        firsts.append(raw["moves"][0]["es"])

    async def go(gap, wait):
        tb = LineToby(stream, gap)
        return await tb._analyse("g", [], 2000, 1900, 5400, 30, 5400, 5400, wait, on_first)
    r = asyncio.run(go(0.05, 1.0))
    assert r["deep"] and r["moves"][0]["es"] == 0.540 and firsts == [0.575]
    r = asyncio.run(go(0.5, 0.1))   # a hang: the first answer is used
    assert not r["deep"] and r["moves"][0]["es"] == 0.575


def test_machine_plan_gpu_full_cpu_light():
    from humanboard import hardware
    gpu8 = [{"name": "RTX 4060", "total_mb": 8188, "used_mb": 700}]
    d = hardware.plan("gpu", cores=32, gpu_list=gpu8)
    # 8 Stockfish for the AI coach; the card holds 7 Toby processes, the cap is 4
    assert d["stockfish_pool"] == 8 and d["toby_processes"] == 4 and d["toby_threads"] == 2
    assert not d["gpu"]["memory_limited"]
    small = [{"name": "RTX 3050", "total_mb": 4096, "used_mb": 300}]
    d = hardware.plan("gpu", cores=12, gpu_list=small)
    assert d["toby_processes"] == 3 and d["gpu"]["memory_limited"]   # (4096 - 300 - 1024) // 900
    d = hardware.plan("cpu", cores=32)
    assert d["toby_processes"] == 6 and d["gpu"] is None   # (32 - 1) // 4 = 7, at most 6
    assert hardware.plan("cpu", cores=16)["toby_processes"] == 3
    d = hardware.plan("cpu", cores=4)
    assert d["toby_processes"] == 2 and d["stockfish_pool"] == 4


def test_leftover_toby_processes_are_killed_and_a_live_ones_parent_kept(tmp_path):
    import shutil
    import subprocess
    from humanboard.engines import kill_leftovers
    toby_dir = tmp_path / "Toby"
    toby_dir.mkdir()
    fake = toby_dir / "toby"
    shutil.copy(shutil.which("sleep"), fake)
    # an orphan: started by a shell that exits at once (re-parented away from Python)
    subprocess.run(["sh", "-c", f"'{fake}' 30 &"], check=True)
    # a live server's Toby: its parent is this Python process
    live = subprocess.Popen([str(fake), "30"])
    time.sleep(0.3)

    def running():
        out = subprocess.run(["pgrep", "-f", str(fake)], capture_output=True, text=True).stdout.split()
        return {int(p) for p in out}
    assert len(running()) == 2
    assert kill_leftovers(str(fake)) == 1
    assert running() == {live.pid}
    live.kill()
    live.wait()


def test_toby_package_follows_the_gpu(monkeypatch):
    from humanboard import hardware
    have = {"full": "/f/toby", "light": "/l/toby"}
    monkeypatch.setattr(hardware, "_installed", lambda pkg: have.get(pkg))
    gpu = [{"name": "x", "total_mb": 8000, "used_mb": 0}]
    assert hardware.find_toby(gpu) == ("/f/toby", "gpu")
    assert hardware.find_toby([]) == ("/l/toby", "cpu")
    del have["full"]
    assert hardware.find_toby(gpu) == ("/l/toby", "cpu")
    assert hardware.stockfish_path("/l/toby") == "/l/stockfish/stockfish"


def test_recalculation_on_the_clock():
    from humanboard.analysis import Analyser
    t = tournament()
    p = Analyser(t.cfg, t, None)
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))  # black to move, 1:29:00 + 30 s on its clock
    g.analysis[1] = {"fen": g.fens[1], "toby": {"final": True, "clocks": [5370, 5370], "wdl": [0.3, 0.4, 0.3]}}
    g.move_at = time.time() - 300   # 300 s used: under 10 % of 5370
    assert not p._reclock_due(g)
    g.move_at = time.time() - 600
    assert p._reclock_due(g)
    g.result = "1-0"
    assert not p._reclock_due(g)


def test_moves_by_rating_is_computed_once_for_viewers_asking_together():
    from humanboard.analysis import Analyser

    class CurveToby:
        calls = 0

        async def curve(self, moves, grid):
            CurveToby.calls += 1
            await asyncio.sleep(0.02)
            return [[{"uci": "e2e4", "san": "e4", "p": 0.5}, {"uci": "d2d4", "san": "d4", "p": 0.4}] for _ in grid]

    async def go():
        t = tournament()
        p = Analyser(t.cfg, t, None)
        fen = chess.Board().fen()
        asks = [asyncio.create_task(p.by_rating([], fen)) for _ in range(3)]
        await asyncio.sleep(0.01)
        job = await p.q.get()
        assert not p.q.jobs  # one job for three viewers
        await p._curve(CurveToby(), job)
        res = await asyncio.gather(*asks)
        assert res[0] == res[1] == res[2] and res[0]["moves"][0]["san"] == "e4" and CurveToby.calls == 1
        assert await p.by_rating([], fen) is res[0] and not p.curve_jobs  # kept
    asyncio.run(go())
