"""Unit tests for the parts that need no engine: Toby output parsing, marks, the queue and the Toby worker, the AI
coach's searches and endpoint, ratings, time controls, game updates, the per-client event filter, settings and the
demo. Run: python -m pytest tests"""
import asyncio
import json
import time

import chess
import pytest

from humanboard import config as config_mod
from humanboard import constants as C
from humanboard.engines import TobyError, parse_block
from humanboard.features import first_view, grade, toby_summary
from humanboard.server import Hub
from humanboard.state import Tournament, effective_ratings, parse_tc

BLOCK = """info string toby begin stage 3 final 1 moves 3 model network
info string toby move e2e4 san e4 prob 0.55 maia 0.50 wdl 400 350 250 es 0.575
info depth 18 seldepth 25 multipv 1 score cp 30 wdl 400 350 250 nodes 1 pv e2e4
info string toby move d2d4 san d4 prob 0.35 maia 0.30 wdl 390 360 250 es 0.570
info depth 18 seldepth 25 multipv 2 score cp 25 nodes 1 pv d2d4
info string toby move f2f3 san f3 prob 0.05 maia 0.15 wdl 200 300 500 es 0.350
info depth 18 seldepth 25 multipv 3 score mate -3 nodes 1 pv f2f3
info string toby position wdl 395 352 253
info string toby others 0.05 17
""".strip().splitlines()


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
    # marks against the best option (e4, 0.575 for the mover): f3 gives away 0.225
    assert f3["mark"] == "blunder" and f3["drop"] == pytest.approx(0.225) and "mark" not in s["moves"][0]
    assert set(f3) == {"uci", "san", "p", "wdl", "es", "cls", "mark", "drop"}  # nothing unused


def test_first_block_shows_the_arrows_and_their_probabilities_only():
    v = first_view(parse_block(BLOCK))
    assert v == {"final": False, "moves": [{"uci": "e2e4", "san": "e4", "p": 0.55}, {"uci": "d2d4", "san": "d4", "p": 0.35},
                                           {"uci": "f2f3", "san": "f3", "p": 0.05}]}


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


def pgn(moves, board="1.3", result="*", gid="abcd1234", white_elo="2000", black_elo="1900"):
    b = chess.Board()
    sans = []
    for u in moves:
        mv = chess.Move.from_uci(u)
        sans.append(b.san(mv))
        b.push(mv)
    body = " ".join((f"{i // 2 + 1}. " if i % 2 == 0 else "") + s + " { [%clk 1:29:00] }" for i, s in enumerate(sans))
    return (f'[Event "Test"]\n[Round "{board}"]\n[White "W, A"]\n[Black "B, B"]\n[WhiteElo "{white_elo}"]\n'
            f'[BlackElo "{black_elo}"]\n[TimeControl "5400+30"]\n[Result "{result}"]\n'
            f'[GameURL "https://lichess.org/broadcast/t/r/x/{gid}"]\n\n{body} {result}\n')


def config(**over):
    cfg = config_mod._merge(config_mod.DEFAULTS, over)
    cfg.update(_langs={"en": "EN", "hr": "HR"}, _llm_lang={"en": "English", "hr": "Croatian"},
               toby={"path": "/x/toby", "stockfish": "/x/stockfish"},
               _derived={"cores": 4, "device": "cpu", "gpu": None, "toby_processes": 1, "toby_threads": 3,
                         "stockfish_pool": 2})
    return cfg


def tournament(**over):
    return Tournament(config(**over))


# ---- the queue and the Toby worker ---------------------------------------------------------------------------------
def test_queue_order_is_decided_when_a_worker_takes_a_job():
    from humanboard.pipeline import Pipeline

    async def go():
        t = tournament()
        p = Pipeline(t.cfg, t, None)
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
        assert [(j["key"], j["ply"]) for j in out] == [("A-2", 1), ("A-2", 4), ("A-1", 3), ("A-2", 2), ("A-2", 3),
                                                       ("A-2", 0)]
    asyncio.run(go())


def test_queue_ranks():
    from humanboard.pipeline import Pipeline
    t = tournament()
    p = Pipeline(t.cfg, t, None)
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3", "b8c6"], board="1.1", gid="ga"))
    job = lambda ply: {"key": g.key, "ply": ply, "fen": g.fens[ply]}
    assert p._rank(job(4)) == (1,) and p._rank(job(1)) == (3,)   # the current position / nobody looks
    p.views[1] = (g.key, 2)
    assert p._rank(job(2)) == (0,) and p._rank(job(4)) == (1,)
    assert p._rank(job(3)) < p._rank(job(1))                     # after the viewed one first
    p.wanted[(g.key, 0)] = time.time()                           # the AI coach waits for it
    assert p._rank(job(0)) == (0,) and p._rank({"kind": "curve", "fen": "x"}) == (0,)


class FakeToby:
    """Stands in for engines.Toby in the pipeline: answers BLOCK, its first block through on_first."""
    calls = []

    def __init__(self, cfg, idx):
        pass

    async def start(self):
        pass

    async def kill(self):
        pass

    async def analyse(self, key, moves, white, black, base, inc, wt, bt, on_first=None):
        FakeToby.calls.append((len(moves), round(wt), round(bt)))
        raw = parse_block(BLOCK)
        if on_first:
            await on_first(raw)
        return dict(raw, deep=True)


def test_toby_worker_shows_the_arrows_first_then_marks_and_chances(monkeypatch):
    from humanboard import pipeline as P
    monkeypatch.setattr(P, "Toby", FakeToby)
    events = []

    async def publish(event, data):
        events.append((data["ply"], data["data"]["final"], "wdl" in data["data"]))

    async def go():
        t = tournament()
        p = P.Pipeline(t.cfg, t, publish)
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
    from humanboard.pipeline import Pipeline

    def go(played, next_wdl=(0.2, 0.3, 0.5)):
        t = tournament()
        p = Pipeline(t.cfg, t, None)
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
    from humanboard.pipeline import Pipeline
    t = tournament()
    p = Pipeline(t.cfg, t, None)
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))  # black to move, 1:29:00 + 30 s on its clock
    g.analysis[1] = {"fen": g.fens[1], "toby": {"final": True, "clocks": [5370, 5370], "wdl": [0.3, 0.4, 0.3]}}
    g.move_at = time.time() - 300   # 300 s used: under 10 % of 5370
    assert not p._reclock_due(g)
    g.move_at = time.time() - 600
    assert p._reclock_due(g)
    g.result = "1-0"
    assert not p._reclock_due(g)


def test_moves_by_rating_is_computed_once_for_viewers_asking_together():
    from humanboard.pipeline import Pipeline

    class CurveToby:
        calls = 0

        async def curve(self, moves, grid):
            CurveToby.calls += 1
            await asyncio.sleep(0.02)
            return [[{"uci": "e2e4", "san": "e4", "p": 0.5}, {"uci": "d2d4", "san": "d4", "p": 0.4}] for _ in grid]

    async def go():
        t = tournament()
        p = Pipeline(t.cfg, t, None)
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


# ---- the AI coach -----------------------------------------------------------------------------------------------------
class FakeSF:
    def __init__(self):
        self.asked = []

    async def analyse(self, fen, root=None, nodes=None):
        self.asked.append((fen.split()[1], root, nodes))
        b = chess.Board(fen)
        mv = chess.Move.from_uci(root) if root else next(iter(b.legal_moves))
        return {"uci": mv.uci(), "san": b.san(mv), "cp": 20, "mate": None, "wp": 0.52, "pv": [b.san(mv)],
                "pvUci": [mv.uci()], "depth": 20, "ms": 5}


def coach_game(played="f2f3"):
    """Game after 1.<played> e5 with Toby's final answers, the first move marked by them."""
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn([played, "e7e5"]))
    res = toby_summary(parse_block(BLOCK), white_to_move=True, ply=0)
    res.update(final=True, played={"uci": played})
    grade(res, True, 0)
    g.analysis[0] = {"fen": g.fens[0], "toby": res}
    for ply in (1, 2):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20,
                                                          "moves": [{"uci": "e7e5", "san": "e5", "p": 0.5, "es": 0.6,
                                                                     "cls": "good"}]}}
    return t, g


def test_coach_searches_only_what_the_text_needs():
    from humanboard.pipeline import Pipeline

    async def go(played, ply):
        t, g = coach_game(played)
        p = Pipeline(t.cfg, t, None)
        p.curves[g.fens[ply]] = {"grid": [1000], "moves": []}  # the "moves by rating" graph is there
        sf = FakeSF()
        p.sf_free.put_nowait(sf)
        ai = await p.coach_searches(g, ply)
        assert await p.coach_searches(g, ply) is ai  # kept for every viewer
        return ai, sf.asked
    # 1.e4 is not marked and the position has no trap: the line from here and the threat; Stockfish's move is not
    # one Toby lists, so also the line after Toby's best option (1...e5)
    ai, asked = asyncio.run(go("e2e4", 1))
    assert sorted(ai) == ["best", "curve", "now", "threat"] and ("w", None, C.THREAT_NODES) in asked
    assert ("b", "e7e5", None) in asked and len(asked) == 3 and ai["curve"] == {"grid": [1000], "moves": []}
    # 1.f3?? : also the line after the best option (1.e4) in the position before it
    ai, asked = asyncio.run(go("f2f3", 1))
    assert sorted(ai) == ["best", "better", "curve", "now", "threat"] and ("w", "e2e4", None) in asked
    assert ai["threat"]["fen"].split()[1] == "w"  # Black passing: White moves again


def test_coach_facts_have_no_engine_numbers_or_names():
    from humanboard.facts import facts, objective_text
    t, g = coach_game("f2f3")
    ai = {"now": {"uci": "d2d4", "san": "d4", "cp": 900, "mate": None, "wp": 0.95, "pv": ["d4", "d5"],
                  "pvUci": ["d2d4", "d7d5"]}}
    text = facts(g, 1, g.analysis[1], ai)
    for word in ("Stockfish", "Toby", "W, A", "cp", "+9"):
        assert word not in text
    assert "Blunder: 1.f3 by White." in text and "Better was White's 1.e4" in text and "How f3 can be punished" in text
    # objective state only where it differs from the practical one
    assert objective_text(ai, {"wdl": [0.3, 0.4, 0.3]}, True).startswith("With perfect play White is winning")
    assert objective_text(dict(ai, now=dict(ai["now"], wp=0.5)), {"wdl": [0.3, 0.4, 0.3]}, True) is None


def white_moves(g, ply, ps):
    """Toby's moves for White at ply: [(uci, san, p, mark or None)]."""
    g.analysis[ply]["toby"]["moves"] = [{"uci": u, "san": s, "p": p, "es": 0.6, "cls": "good", **({"mark": mk} if mk
                                                                                              else {})}
                                        for u, s, p, mk in ps]


def test_a_position_without_news_gets_a_summary_not_an_invitation_to_fill(monkeypatch):
    from humanboard import facts as F
    from humanboard.facts import facts
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)  # past the opening: the plan is the topic
    t, g = coach_game("e2e4")
    white_moves(g, 2, [("g1f3", "Nf3", 0.6, None), ("d2d4", "d4", 0.2, None)])
    text = facts(g, 2, g.analysis[2], {})
    assert "No big change" in text and "SUMMARY (computed)" in text and "who is pressing" not in text
    assert "Standing: the practical chances are about even." in text and "Topic: Plan." in text
    assert "Main idea: White's 2.Nf3 (likely move)" in text
    white_moves(g, 2, [("g1f3", "Nf3", 0.3, None), ("d2d4", "d4", 0.3, None), ("c2c3", "c3", 0.2, None)])
    text = facts(g, 2, g.analysis[2], {})
    assert "that White has a free choice of plans, without naming any move" in text
    assert "differently from the EARLIER TEXTS" in text


def test_quiet_plan_main_idea_is_relative_two_plans_are_equals_and_unseen_moves_are_not_named(monkeypatch):
    from humanboard import facts as F
    from humanboard.facts import brief, main_move
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)
    t, g = coach_game("e2e4")
    # 0.45 vs 0.30 is exactly 1.5 x: a main idea; 0.40 vs 0.30 is not
    white_moves(g, 2, [("g1f3", "Nf3", 0.45, None), ("d2d4", "d4", 0.30, None)])
    assert main_move(g.analysis[2]["toby"])["san"] == "Nf3"
    white_moves(g, 2, [("g1f3", "Nf3", 0.40, None), ("d2d4", "d4", 0.30, None), ("c2c3", "c3", 0.05, None)])
    assert main_move(g.analysis[2]["toby"]) is None
    text = brief(g, 2, g.analysis[2], {})["text"]
    assert "Two plans: White's 2.Nf3 and White's 2.d4 (both likely moves)" in text  # c3 (5%) is no plan
    # the most common move marked ?: no main idea from it
    white_moves(g, 2, [("g1f3", "Nf3", 0.70, "mistake"), ("d2d4", "d4", 0.20, None)])
    assert main_move(g.analysis[2]["toby"]) is None
    # the main idea's own line (searched as "main"); a quiet text gets no other line, and Stockfish's own move
    # (not a likely move) is not named in it
    white_moves(g, 2, [("g1f3", "Nf3", 0.6, None), ("d2d4", "d4", 0.2, None)])
    ai = {"now": {"uci": "b1c3", "san": "Nc3", "pv": ["Nc3", "Nc6"], "pvUci": ["b1c3", "b8c6"], "cp": 30, "mate": None,
                  "wp": 0.55},
          "main": {"uci": "g1f3", "san": "Nf3", "pv": ["Nf3", "Nc6", "Bb5", "a6"], "pvUci": ["g1f3", "b8c6", "f1b5", "a7a6"],
                   "cp": 30, "mate": None, "wp": 0.55}}
    b = brief(g, 2, g.analysis[2], ai)
    assert "Main idea: White's 2.Nf3 (likely move); its line with perfect play (computed): White 2.Nf3, Black 2...Nc6" \
        in b["text"]
    assert "Nc3" not in b["text"] and b["said"] == {"plan:g1f3": "White's plan Nf3"}
    assert "No percentages, and never call a move popular" in b["text"] and "arrow" not in b["text"].lower()
    assert "Form: QUIET. One sentence, at most 25 words" in b["text"]


def test_decided_needs_a_reason_on_the_board_never_the_rating_alone():
    from humanboard.facts import brief, decided
    t, g = coach_game("e2e4")
    g.white["elo"], g.black["elo"] = 2400, 1500
    for p in (1, 2):
        g.analysis[p]["toby"]["wdl"] = [0.92, 0.06, 0.02]
    # practical chances 0.95 from the rating gap at move 2: not decided
    assert decided(g, 2, g.analysis[2]["toby"], {}) is None
    b = brief(g, 2, g.analysis[2], {})
    assert "Decided" not in b["text"]
    # winning with perfect play is a board reason
    ai = {"now": {"uci": "g1f3", "san": "Nf3", "pv": ["Nf3"], "pvUci": ["g1f3"], "cp": 900, "mate": None, "wp": 0.95}}
    assert decided(g, 2, g.analysis[2]["toby"], ai) == ("White", "with perfect play White is winning")
    b = brief(g, 2, g.analysis[2], ai)
    assert "Topic: Decided." in b["text"] and "no lines and no moves" in b["text"]
    assert b["said"] == {"decided:White": "that White is winning"}
    # material: three pawn units more
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "d7d5", "e4d5", "g8f6", "d5d6", "f6e4", "d6c7", "e4c5", "c7d8q",
                                                "e8d8"]))
    for p in range(11):
        g.analysis[p] = {"fen": g.fens[p], "toby": {"final": True, "wdl": [0.92, 0.05, 0.03], "nMoves": 20, "moves": []}}
    assert decided(g, 10, g.analysis[10]["toby"])[1].startswith("10 pawn units more material")


def test_punishing_line_without_an_outcome_is_not_given_and_a_recapture_is_named():
    from humanboard.facts import facts
    t, g = coach_game("f2f3")
    flat = {"uci": "e7e5", "san": "e5", "pv": ["e5", "e4"], "pvUci": ["e7e5", "e2e4"], "cp": -30, "mate": None,
            "wp": 0.45}
    text = facts(g, 1, g.analysis[1], {"now": flat})
    assert "How f3 can be punished: Black's 1...e5 (likely move; the line shows nothing concrete" in text
    rare = dict(flat, uci="a7a6", san="a6", pv=["a6", "e4"], pvUci=["a7a6", "e2e4"])
    assert "How f3 can be punished: Black's 1...a6 (a move few players at this level see; the line shows nothing" in \
        facts(g, 1, g.analysis[1], {"now": rare})
    # taking back what the last move captured punishes nothing: 1...exd4 Qxd4 is no "punishing" line
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "d2d4", "e5d4"]))
    for ply in range(5):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": [
            {"uci": "d1d4", "san": "Qxd4", "p": 0.8, "es": 0.5, "cls": "good"}]}}
    g.analysis[3]["toby"]["played"] = {"uci": "e5d4", "san": "exd4", "mark": "mistake"}
    back = {"uci": "d1d4", "san": "Qxd4", "pv": ["Qxd4", "Nc6"], "pvUci": ["d1d4", "b8c6"], "cp": 60, "mate": None,
            "wp": 0.6}
    text = facts(g, 4, g.analysis[4], {"now": back})
    assert "How exd4 can be punished: White's 3.Qxd4 (likely move; the line shows nothing concrete" in text
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "d7d5", "e4d5"]))
    for ply in range(4):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": [
            {"uci": "d8d5", "san": "Qxd5", "p": 0.8, "es": 0.5, "cls": "good"}]}}
    assert "White captured on d5; the usual answer is to take back with Black's 2...Qxd5." in \
        facts(g, 3, g.analysis[3], {})


def test_one_ai_call_answers_in_every_language():
    from humanboard.llm import Coach
    d = Coach.__new__(Coach)
    d.langs, d.page_langs = {"en": "English", "hr": "Croatian"}, ["en", "hr"]
    assert d.out_langs() == ["en", "hr"] and '"hr" (Croatian' in d.with_langs("Task.")
    assert 'never "Bijelijev"' in d.with_langs("Task.")  # the Croatian note, only when Croatian is written
    d.page_langs = ["en"]
    assert "Bijelijev" not in d.with_langs("Task.")
    d.page_langs = ["en", "hr"]
    assert d.split('```json\n{"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!", "de": "x"}\n```') == \
        {"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!"}
    assert d.split("Plain text.") == {"en": "Plain text."}


def test_coach_icon_comes_from_the_code_and_the_model_writes_none():
    from humanboard.facts import finish
    t = {"en": "⏰ Black’s clock runs low. 🔥 Wow.", "hr": "⏰ Crni ima manje od pet minuta. 🔥"}
    assert finish(t, "⏰") == {"en": "⏰ Black's clock runs low. Wow.", "hr": "⏰ Crni ima manje od pet minuta."}
    assert finish(t)["en"] == "Black's clock runs low. Wow."


def toby_pos(best, played=None, mark=None, p_best=0.3):
    """A final Toby answer whose best option is best (uci, san); played: (uci, san) of the move played from here."""
    moves = [{"uci": best[0], "san": best[1], "p": p_best, "es": 0.60, "cls": "good"}]
    t = {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": moves}
    if played and played[0] != best[0]:
        moves.append({"uci": played[0], "san": played[1], "p": 0.5, "es": 0.55, "cls": "good"})
        t["played"] = {"uci": played[0], "san": played[1], **({"mark": mark} if mark else {})}
    return t


def skip_game(mark=None):
    """1.e4 e5 2.Nf3 Nc6 3.Bc4 Nf6 4.Nc3: White's best option was d4 at moves 2, 3 and 4 and was never played."""
    t = tournament()
    uci = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "g8f6", "b1c3"]
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(uci))
    for ply in range(len(uci) + 1):
        if ply in (2, 4, 6):
            g.analysis[ply] = {"fen": g.fens[ply], "toby": toby_pos(("d2d4", "d4"), (uci[ply], g.sans[ply]),
                                                                    mark if ply == 6 else None)}
        else:
            nxt = (uci[ply], g.sans[ply]) if ply < len(uci) else ("a7a6", "a6")
            g.analysis[ply] = {"fen": g.fens[ply], "toby": toby_pos(nxt, nxt, p_best=0.6)}
    return g


def test_coach_form_follows_the_importance_of_the_moment(monkeypatch):
    from humanboard import facts as F
    from humanboard.facts import brief, moment
    t, g = coach_game("f2f3")
    assert moment(g, 1, g.analysis[1], {}) == ("key", "Blunder: 1.f3 by White.")
    assert brief(g, 1, g.analysis[1], {})["icon"] is None  # the mark is shown: no icon
    t, g = coach_game("e2e4")
    b = brief(g, 2, g.analysis[2], {})
    assert b["form"] == "quiet" and b["icon"] is None and "changed little" in b["text"]  # only as "do not say"
    assert "Form: QUIET. One or two sentences, at most 40 words" in b["text"]  # 1.e4 e5 is a named opening
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)
    b = brief(g, 2, g.analysis[2], {})
    assert "Form: QUIET. One sentence, at most 25 words" in b["text"] and "SUMMARY (computed)" in b["text"]
    assert moment(g, 0, g.analysis[0], {})[0] == "event"
    # a ?! move: a note about the better move, no headline
    g = skip_game("inaccuracy")
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "note" and "again passes on White's 4.d4" in head
    # a Miss by a ? move is an event without an exclamation mark; by a ?? move it stays key
    g.analysis[5]["toby"] = toby_pos(("a7a6", "a6"), ("g8f6", "Nf6"), "mistake")
    g.analysis[6]["toby"]["played"]["mark"] = "mistake"
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "event" and head.startswith("Miss") and "No exclamation mark" in head
    g.analysis[6]["toby"]["played"]["mark"] = "blunder"
    assert moment(g, 7, g.analysis[7], {})[0] == "key"
    # the second Miss in a row (three costly moves in a row) is told as a run, in at most two sentences
    g.analysis[6]["toby"]["played"]["mark"] = "mistake"
    g.analysis[4]["toby"]["played"]["mark"] = "mistake"
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "event" and head.startswith("Another miss: 4.Nc3 by White") and "third costly move" in head
    assert "off the hook" in head and "No exclamation mark" in head  # only as "do not say"
    assert "Form: EVENT. The headline and at most one more short sentence" in brief(g, 7, g.analysis[7], {})["text"]


def test_time_trouble_only_when_a_threshold_is_crossed():
    from humanboard.facts import moment, time_crossed
    g = skip_game()
    g.clocks = [5000, 5000, 250, 5000, 5000, 5000, 5000]
    assert time_crossed(g, 4) == 300  # White: 5000 before its previous move, 250 now
    g.clocks[2] = 100
    assert time_crossed(g, 4) == 120  # the smallest threshold crossed
    g.clocks[0] = 110
    assert time_crossed(g, 4) is None  # was already under two minutes and stays above one
    t, g = coach_game("e2e4")
    assert moment(g, 2, g.analysis[2], {})[0] == "quiet"
    g.clocks[0] = 250  # White crossed five minutes with 1.e4
    assert moment(g, 2, g.analysis[2], {}) == ("event", "Time trouble: White has under five minutes left.")
    # once per threshold: the increment lifts Black above five minutes, the next move takes it below again: no news
    g = skip_game()
    g.clocks = [5000, 250, 5000, 320, 5000, 290, 5000]
    assert time_crossed(g, 3) == 300  # Black to move, its clock after 1...e5 was 250
    assert time_crossed(g, 7) is None and time_crossed(g, 5) is None
    g.clocks[5] = 100
    assert time_crossed(g, 7) == 120  # a new, lower threshold still counts


def test_standing_is_told_again_only_when_it_changed():
    from humanboard.facts import brief
    t, g = coach_game("e2e4")
    b = brief(g, 2, g.analysis[2], {})
    assert b["standing"] == "even" and "Standing: the practical chances are about even." in b["text"]
    g.analysis[1]["llm"] = {"text": "Black has several plans.", "standing": "even"}
    b = brief(g, 2, g.analysis[2], {})
    assert b["standing"] is None and "Standing: unchanged; do not say who is better." in b["text"]
    g.analysis[1]["llm"]["standing"] = "White:material"
    assert brief(g, 2, g.analysis[2], {})["standing"] == "even"


def test_rating_is_no_reason_in_the_opening():
    from humanboard.facts import standing
    t, g = coach_game("e2e4")
    g.white["elo"], g.black["elo"] = 2400, 1800
    a = {"toby": dict(g.analysis[2]["toby"], wdl=[0.7, 0.2, 0.1], ratings=[2400, 1800])}
    key, line = standing(g, 2, a, {})
    assert key == "White:" and "rated" not in line


def test_a_move_passed_on_again_and_again_is_a_pattern():
    from humanboard.facts import facts, skip_pattern
    g = skip_game()
    pat = skip_pattern(g, 7)
    assert pat == {"uci": "d2d4", "san": "d4", "side": "White", "n": 3, "since": 2}
    assert "Pattern: White has passed on d4 for 3 moves in a row (since move 2)" in facts(g, 7, g.analysis[7], {})
    g.analysis[2]["toby"] = toby_pos(("c2c3", "c3"), ("g1f3", "Nf3"))  # only twice in a row
    assert skip_pattern(g, 7) is None


def test_openings_are_named_from_the_table():
    from humanboard import openings
    from humanboard.facts import facts, opening_lines
    b = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6", "Bb5"):
        b.push_san(san)
    assert openings.name(b) == ("C60", "Ruy Lopez")
    assert openings.san_moves("1. e4 e5 2. Nf3") == ["e4", "e5", "Nf3"]
    g = skip_game()
    lines = opening_lines(g, 6, g.analysis[6]["toby"])
    # the full name, no ECO code
    assert lines[0] == "OPENING (from the opening table; name no other opening or variation): Italian Game: Two Knights Defense."
    # Nc3 is a named continuation among the likely moves (Italian Game: Two Knights Defense, ... or a four knights line)
    assert lines[1].startswith("Named continuations: White's 4.Nc3 (likely move) -> ") and "C5" not in lines[1]
    text = facts(g, 7, g.analysis[7], {})
    assert "Topic: Opening." in text and "Form: QUIET. One or two sentences, at most 40" in text
    # out of the named lines for more than OPENING_AFTER plies, or after OPENING_MAX_PLY: nothing
    assert opening_lines(g, 31, {}) == []


def test_opening_name_is_told_once_then_its_family_then_the_plan():
    from humanboard.facts import brief, opening_info
    g = skip_game()
    t6 = g.analysis[6]["toby"]
    full = "Italian Game: Two Knights Defense"
    assert opening_info(g, 6, t6)["key"] == f"opening:{full}"
    # the full name told already: the family; both told: no opening topic
    assert opening_info(g, 6, t6, {f"opening:{full}": "x"})["key"] == "opening:Italian Game"
    assert "(the opening family)" in opening_info(g, 6, t6, {f"opening:{full}": "x"})["lines"][0]
    assert opening_info(g, 6, t6, {f"opening:{full}": "x", "opening:Italian Game": "x"}) is None
    # an opening text among the newest earlier texts: the quiet text moves on to the plan
    g.analysis[5]["llm"] = {"text": "The Italian Game.", "said": {"opening:Italian Game": "the opening name"}}
    b = brief(g, 6, g.analysis[6], {})
    assert "Topic: Plan." in b["text"] and "Topic: Opening." not in b["text"]


def test_what_the_newest_texts_said_is_not_said_again():
    from humanboard import facts as F
    from humanboard.facts import brief, recent_said
    g = skip_game()
    F_max = F.OPENING_MAX_PLY
    try:
        F.OPENING_MAX_PLY = -1
        b = brief(g, 6, g.analysis[6], {})
        assert b["form"] == "quiet" and "plan:" in next(iter(b["said"]))
        key = next(iter(b["said"]))
        # the same plan two plies later, said in one of the 2 newest texts within 4 plies: "still"
        g.analysis[4]["llm"] = {"text": "White can play d4.", "said": {key: "White's plan"}}
        g.analysis[5]["llm"] = {"text": "Black develops."}
        assert key in recent_said(g, 6)
        b = brief(g, 6, g.analysis[6], {})
        assert "Already said recently: White's plan Nc3; say \"still\" in a few words." in b["text"]
        # three newer texts in between: forgotten
        for p in (3, 4, 5):
            g.analysis[p]["llm"] = {"text": "x"}
        g.analysis[2]["llm"] = {"text": "White can play d4.", "said": {key: "White's plan"}}
        assert recent_said(g, 6) == {}
    finally:
        F.OPENING_MAX_PLY = F_max
    # a note about the same better move: kept short with "still"
    g = skip_game("inaccuracy")
    g.analysis[6]["toby"]["played"]["mark"] = "inaccuracy"
    g.analysis[5]["llm"] = {"text": "d4 would have been better.", "said": {"skip:d2d4": "that White did not play d4"}}
    b = brief(g, 7, g.analysis[7], {})
    assert b["form"] == "note" and "Already said recently: that White did not play d4; say it in a few words with " \
                                    "\"still\"." in b["text"]
    # the pattern line is not given again either
    assert "Pattern: White again did not play d4; already said recently" in b["text"]


def test_key_and_event_texts_keep_the_headline_and_shorten_a_repeat():
    from humanboard.facts import brief, threat_said
    t, g = coach_game("e2e4")
    board = chess.Board("3rk3/8/8/8/8/8/8/3R2K1 w - - 0 1")
    nb = board.copy()
    nb.push(chess.Move.null())
    threat = {"fen": nb.fen(), "pv": ["Rxd1+", "Kg2"], "pvUci": ["d8d1", "g1g2"], "cp": -500, "mate": None, "wp": 0.1}
    assert threat_said(threat) == {"threat:d8d1:d1": "the threat Rxd1+ (aimed at d1)"}
    # in a game: the same threat as one of the newest texts -> one sentence
    g.fens[2] = board.fen()
    g.analysis[2]["fen"] = board.fen()
    ai = {"now": {"uci": "d1d8", "san": "Rxd8+", "pv": ["Rxd8+"], "pvUci": ["d1d8"], "cp": 0, "mate": None, "wp": 0.9},
          "threat": threat}
    b = brief(g, 2, g.analysis[2], ai)
    assert b["form"] in ("key", "event") and b["said"] == {"threat:d8d1:d1": "the threat Rxd1+ (aimed at d1)"}
    assert "Already said recently" not in b["text"]
    g.analysis[1]["llm"] = {"text": "Black threatens the rook.", "said": dict(b["said"])}
    b = brief(g, 2, g.analysis[2], ai)
    assert "Already said recently: the threat Rxd1+ (aimed at d1); keep the headline, but explain it in one sentence" \
        in b["text"]


def test_texts_name_moves_without_numbers_and_never_an_unplayed_move_in_the_past():
    from pathlib import Path
    from humanboard.llm import MOVE_NUMBER
    for bad in ("Black's 14...Bd7 is good.", "15.Rc3 wins", "After 3. e4 the", "O-O after 12.O-O"):
        assert MOVE_NUMBER.search(bad), bad
    for good in ("Black's Bd7 is good.", "White has 2 pawns more.", "under 1:30 left", "Rc3, then h5.",
                 "supported from c6. Black's a6", "1. The first sentence"):
        assert not MOVE_NUMBER.search(good), good
    prompts = Path(__file__).resolve().parent.parent / "prompts"
    common = (prompts / "common.txt").read_text(encoding="utf-8")
    system = (prompts / "system.txt").read_text(encoding="utf-8")
    assert "Write every move WITHOUT its number" in common and "then h5 and later" in common  # G1
    assert "Never describe any other move in the past tense" in common  # G2
    assert "(likely move)" in common  # G3
    assert "because of the ratings or the clocks alone" in common  # G4
    assert "always write a move with its number" not in system and "write moves without numbers" in system
    # the prompts' own examples have no numbered moves
    for line in (common + system).splitlines():
        if "never \"14...Bd7\"" in line or "23...Bb7" in line:
            continue
        assert not MOVE_NUMBER.search(line), line


def test_earlier_texts_are_given_newest_two_of_the_last_four_plies():
    from humanboard.facts import facts
    g = skip_game()
    for p, s in ((1, "one"), (3, "⚠️ three"), (5, "five"), (6, "six")):
        g.analysis[p]["llm"] = {"text": s}
    text = facts(g, 7, g.analysis[7], {})
    assert 'EARLIER TEXTS' in text and '- after 3.Bc4: "five"' in text and '- after 3...Nf6: "six"' in text
    assert '"three"' not in text and '"one"' not in text


def test_coach_text_keeps_its_form_and_standing():
    from humanboard.llm import Coach
    t, g = coach_game("e2e4")
    c = Coach.__new__(Coach)
    c.langs, c.page_langs, c.key, c.fake, c.cap = {"en": "English", "hr": "Croatian"}, ["en", "hr"], "k", None, 10
    c.spent, c.stats = {}, {"done": 0, "errors": 0, "over_cap": 0}

    async def call(user, system=None):
        return '{"en": "White’s plans: several.", "hr": "Bijeli ima više planova."}', 0.001
    c.call = call
    out = asyncio.run(c.write(g, 2, g.analysis[2], {}))
    assert out["en"] == {"text": "White's plans: several.", "form": "quiet", "ms": out["en"]["ms"], "usd": 0.001,
                         "standing": "even", "said": {"opening:King's Pawn Game": "the opening name (King's Pawn Game)"}}
    assert out["hr"]["form"] == "quiet" and "standing" not in out["hr"]


def test_coach_endpoint_says_when_the_ai_is_not_available():
    from aiohttp.test_utils import TestClient, TestServer
    from humanboard.pipeline import Pipeline
    from humanboard.server import make_app

    class FakeCoach:
        calls = 0

        def available(self):
            return True

        async def write(self, g, ply, a, ai):
            FakeCoach.calls += 1
            await asyncio.sleep(0.02)
            return {"en": {"text": "White wins.", "ms": 1}, "hr": {"text": "Bijeli dobiva.", "ms": 1}}

    async def go():
        t, g = coach_game("e2e4")
        hub = Hub(t)
        p = Pipeline(t.cfg, t, hub.publish)
        p.sf_free.put_nowait(FakeSF())
        async with TestClient(TestServer(make_app(t.cfg, t, p, hub))) as c:
            r = await c.post("/api/coach", json={"key": g.key, "ply": 1})
            assert r.status == 503 and (await r.json()) == {"off": True}  # no AI coach
            p.llm = FakeCoach()
            rs = await asyncio.gather(*(c.post("/api/coach", json={"key": g.key, "ply": 1, "lang": lg})
                                        for lg in ("en", "hr", "en")))
            assert [(await r.json())["text"] for r in rs] == ["White wins.", "Bijeli dobiva.", "White wins."]
            assert FakeCoach.calls == 1 and g.analysis[1]["llm_hr"]["text"] == "Bijeli dobiva."
            r = await c.post("/api/coach", json={"key": g.key, "ply": 99})
            assert r.status == 400
    asyncio.run(go())


# ---- ratings, time controls, games, the event stream -------------------------------------------------------------
@pytest.mark.parametrize("w,b,group,expected", [
    (2100, 1900, "A", (2100, 1900)),
    (2100, None, "B", (2100, 1400)),
    (None, None, "B", (1400, 1400)),
])
def test_effective_ratings(w, b, group, expected):
    assert effective_ratings(w, b, {"unrated": 1400}, group) == expected


@pytest.mark.parametrize("tc,expected", [
    ("5400+30", (5400, 30)),
    ("90+30", (5400, 30)),
    ("40/5400+30:1800+30", (5400, 30)),
    ("3600", (3600, 0)),
    ("?", (5400, 30)),
    (None, (5400, 30)),
])
def test_parse_tc(tc, expected):
    assert parse_tc(tc, {"base": 5400, "increment": 30}) == expected


def test_upsert_new_game_then_moves_then_correction():
    t = tournament()
    g, frm, changed = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3"]))
    assert g.key == "A-3" and g.ply == 3 and changed and frm == 0
    g.analysis = {p: {"fen": g.fens[p], "toby": {}} for p in range(4)}
    g, frm, changed = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3", "b8c6"]))
    assert g.ply == 4 and frm == 3 and g.move_at is not None  # a live move starts the clock
    # DGT correction: 2... e5 was really 2... c5 -> everything after the divergence goes
    g, frm, changed = t.upsert(0, {"group": "A"}, pgn(["e2e4", "c7c5", "g1f3"]))
    assert g.moves == ["e2e4", "c7c5", "g1f3"] and frm == 1
    assert sorted(g.analysis) == [0, 1]


def test_upsert_without_board_number_keys_by_lichess_id():
    t = tournament()
    g1, _, _ = t.upsert(0, {"group": "B"}, pgn(["e2e4"], board="1", gid="game0001"))
    g2, _, _ = t.upsert(0, {"group": "B"}, pgn(["d2d4"], board="1", gid="game0002"))
    assert g1.key == "B-game0001" and g2.key == "B-game0002"


def test_rating_change_drops_human_analysis():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
    g.analysis[1] = {"fen": g.fens[1], "toby": {"wdl": [0.3, 0.4, 0.3]}, "llm": {"text": "x"}}
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], white_elo="2050"))
    assert "toby" not in g.analysis[1] and "llm" not in g.analysis[1]


def test_overview_row_has_the_chances_only():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
    g.analysis[0] = {"fen": g.fens[0], "toby": {"wdl": [0.3, 0.4, 0.3], "final": True}}
    row = g.summary()
    assert row["chances"] == {"ply": 0, "wdl": [0.3, 0.4, 0.3]} and "eval" not in row
    assert set(t.overview()["cfg"]) == {"groupLabel", "sourceUrl", "glow", "arrows", "arrowMinP", "langs"}


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait().decode().split("\n")[0])
    return out


def test_hub_sends_each_client_only_what_it_shows():
    t = tournament()
    ga, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="1.1", gid="ga"))
    gb, _, _ = t.upsert(1, {"group": "B"}, pgn(["e2e4"], board="1.1", gid="gb"))
    hub = Hub(t)
    lst, game, other = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
    hub.clients[lst] = Hub.parse_sub({"rows": ["A"]})
    hub.clients[game] = Hub.parse_sub({"rows": [], "game": "A-1"})
    hub.clients[other] = Hub.parse_sub({"rows": ["B"]})

    async def run():
        await hub.publish("game", {"key": "A-1", "moves": [], "fens": [], "from": 1})
        cur = {"key": "A-1", "ply": 1, "fen": ga.fens[1], "stage": "toby", "data": {"wdl": [0.4, 0.3, 0.3], "moves": []}}
        await hub.publish("analysis", dict(cur, data={"moves": [], "final": False}))  # arrows only: not for the list
        await hub.publish("analysis", cur)
        await hub.publish("analysis", dict(cur, ply=0, fen=ga.fens[0]))  # an earlier position
        await hub.publish("broadcast", {"idx": 0})
    asyncio.run(run())
    assert drain(lst) == ["event: row", "event: rowa", "event: broadcast"]
    assert drain(game) == ["event: game", "event: analysis", "event: analysis", "event: analysis", "event: broadcast"]
    assert drain(other) == ["event: broadcast"]
    assert ga.aver == 3


def test_hub_row_has_no_moves():
    t = tournament()
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="1.1", gid="ga"))
    hub = Hub(t)
    q = asyncio.Queue()
    hub.clients[q] = Hub.parse_sub({"rows": ["*"]})
    asyncio.run(hub.publish("game", {"key": "A-1", "moves": [{"uci": "e2e4"}], "fens": ["x"], "from": 0, "ply": 1}))
    data = json.loads(q.get_nowait().decode().split("data: ")[1])
    assert data == {"key": "A-1", "ply": 1}


# ---- settings.toml -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("link,expected", [
    ("https://lichess.org/broadcast/example-open--open-a/AbCd1234", {"broadcast_id": "AbCd1234"}),
    ("lichess.org/broadcast/example-open--open-a/AbCd1234/", {"broadcast_id": "AbCd1234"}),
    ("https://lichess.org/broadcast/example-open--open-a/round-3/RnDm5678", {"round_id": "RnDm5678"}),
    ("https://lichess.org/broadcast/example-open--open-a/round-3/RnDm5678/GaMe0001#12", {"round_id": "RnDm5678"}),
    ("AbCd1234", {"broadcast_id": "AbCd1234"}),
])
def test_broadcast_links(link, expected):
    assert config_mod.parse_link(link) == expected


def test_bad_link_explains_what_to_paste():
    with pytest.raises(config_mod.SettingsError, match="copy the address"):
        config_mod.parse_link("https://lichess.org/study/xyz")


SETTINGS = """
[tournament]
name = "Example Open"
colour = "#123456"
group_label = "Open"
[broadcasts]
A = "https://lichess.org/broadcast/x/AbCd1234 boards 1-10"
B = "https://lichess.org/broadcast/x/AbCd1234 boards 11-20"
C = "EfGh5678"
[players]
unrated_rating = 1500
time_control = "60+30"
[website]
language = "hr"
domain = "https://live.example.org/"
embedded_in = "https://example.org, https://www.example.org"
[ai_coach]
enabled = "on"
daily_limit_usd = 10
"""


def test_settings_map_onto_the_internal_configuration():
    import tomllib
    cfg = config_mod._merge(config_mod.DEFAULTS, config_mod.from_settings(tomllib.loads(SETTINGS)))
    assert cfg["broadcasts"] == [{"broadcast_id": "AbCd1234", "groups": {"A": [1, 10], "B": [11, 20]}},
                                 {"broadcast_id": "EfGh5678", "group": "C"}]
    assert cfg["event"]["title"] == "Example Open" and cfg["event"]["group_label"] == "Open {group}"
    assert cfg["event"]["accent"] == "#123456" and cfg["event"]["language"] == "hr"
    assert cfg["rating"]["unrated"] == 1500 and cfg["time_control"] == {"base": 3600, "increment": 30}
    assert cfg["server"]["domain"] == "live.example.org" and cfg["server"]["trust_proxy"] is True
    assert cfg["server"]["embedded_in"] == ["https://example.org", "https://www.example.org"]
    assert cfg["llm"]["enabled"] is True and cfg["llm"]["daily_cap_usd"] == 10


@pytest.mark.parametrize("text,message", [
    ('[tournament]\ntitel = "X"', 'Unknown setting "titel"'),
    ('[tournamnet]\ntitle = "X"', "Unknown section"),
    ('[advanced.stockfish]\nnodes = 1', "Unknown section"),
    ('[tournament]\ncolour = "red"', "hex colour"),
    ('[broadcasts]\nA = "AbCd1234"\nB = "AbCd1234"', "boards of each group"),
    ('[players]\ntime_control = "1h"', 'should look like'),
    ('[ai_coach]\nenabled = "maybe"', '"on" or "off"'),
])
def test_settings_problems_are_explained(text, message):
    import tomllib
    with pytest.raises(config_mod.SettingsError, match=message):
        config_mod.from_settings(tomllib.loads(text))


def test_settings_file_errors(tmp_path):
    with pytest.raises(config_mod.SettingsError, match="setup wizard"):
        config_mod.load(str(tmp_path / "settings.toml"))
    bad = tmp_path / "settings.toml"
    bad.write_text('[tournament]\ntitle = "unclosed\n', encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match="quotes"):
        config_mod.load(str(bad))
    bad.write_text('[website]\nlanguage = "de"\n[broadcasts]\nA = "AbCd1234"\n', encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match='"auto" or one of'):
        config_mod.load(str(bad))


def wizard():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("wizard", Path(__file__).resolve().parent.parent / "tools" / "wizard.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    return w


def test_wizard_writes_settings_the_program_accepts():
    import tomllib
    w = wizard()
    cfg = config_mod.from_settings(tomllib.loads(w.render(w.EXAMPLE)))
    assert cfg["broadcasts"][0] == {"broadcast_id": "AbCd1234", "group": "A"}


def test_wizard_writes_demo_settings():
    import tomllib
    w = wizard()
    v = dict(w.EXAMPLE, **w.DEMO, demo=True)
    cfg = config_mod.from_settings(tomllib.loads(w.render(v)))
    assert cfg["demo"] == {"enabled": True, "games": "demo/nzc2026.pgn"} and "broadcasts" not in cfg


# ---- demo mode ---------------------------------------------------------------------------------------------------
def demo_files(tmp_path, analysed=True):
    """A demo PGN with one game (A, board 2) and, optionally, its pack with analysis of every position."""
    import gzip
    from humanboard import demo
    text = pgn(["e2e4", "e7e5", "g1f3", "b8c6"], board="4.2", result="1-0").replace('[Event "Test"]', '[Event "Test"]\n[Group "A"]')
    games = tmp_path / "demo.pgn"
    games.write_text(text, encoding="utf-8")
    (group, stored), = demo.read_games(games)
    rg = demo.ReplayGame(group, stored)
    if analysed:
        an = {str(p): {"fen": rg.fens[p], "toby": {"wdl": [0.3, 0.4, 0.3], "final": True,
                                                   "moves": [{"uci": "a2a3", "san": "a3", "p": 0.5, "es": 0.5}]}}
              for p in range(rg.length + 1)}
        pack = {"version": demo.PACK_VERSION, "label": "Demo", "games": [{"group": "A", "pgn": stored, "analysis": an}],
                "curves": {rg.fens[1]: {"grid": [1000], "moves": []}}}
        with gzip.open(demo.pack_path(games), "wt", encoding="utf-8") as f:
            json.dump(pack, f)
    return games


def test_demo_pgn_cut_at_any_ply_and_thinking_times():
    from humanboard import demo
    from humanboard.state import parse_pgn_game
    rg = demo.ReplayGame("A", pgn(["e2e4", "e7e5", "g1f3"], result="1-0"))
    h, moves, sans, clocks, fens = parse_pgn_game(rg.text(2))
    assert moves == ["e2e4", "e7e5"] and clocks == [5340.0, 5340.0] and h["Result"] == "*"
    assert parse_pgn_game(rg.text(3))[0]["Result"] == "1-0"
    # every move left 1:29:00 on a 90+30 clock: 90 s thought (5400 + 30 - 5340), then 30 s
    assert rg.spent(0, 5400, 30) == 90 and rg.spent(2, 5400, 30) == 30


def test_demo_settings_need_no_broadcast(tmp_path):
    games = demo_files(tmp_path)
    s = tmp_path / "settings.toml"
    s.write_text(f'[demo]\nenabled = "on"\ngames = "{games.name}"\n', encoding="utf-8")
    cfg = config_mod.load(str(s))
    assert cfg["demo"]["enabled"] and cfg["demo"]["games"] == str(games.resolve())
    games.unlink()
    with pytest.raises(config_mod.SettingsError, match="demo games are missing"):
        config_mod.load(str(s))
    s.write_text("[tournament]\nname = \"X\"\n", encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match="No Lichess broadcast"):
        config_mod.load(str(s))


def test_demo_replay_shows_arrows_then_marks_and_keeps_texts_across_loops(tmp_path, monkeypatch):
    from humanboard.demo import DemoPlayer
    from humanboard.pipeline import Pipeline
    monkeypatch.setattr(C, "DEMO_FIRST_DELAY", (0.05, 0.05))
    monkeypatch.setattr(C, "DEMO_DEEP_DELAY", (0.05, 0.05))
    games = demo_files(tmp_path)
    events = []

    async def publish(event, data):
        events.append((event, data.get("ply"), (data.get("data") or {}).get("final")))

    async def go():
        cfg = config(demo={"enabled": True, "games": str(games)})
        t = Tournament(cfg)
        p = Pipeline(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        rg = d.games[0]
        assert len(rg.store) == 5 and await p.by_rating([], rg.fens[1]) == {"grid": [1000], "moves": []}
        g = await d.show(rg, 2)
        # the new position's analysis is not there at once: the arrows first, then the rest, as on a live server
        assert g.key == "A-2" and g.ply == 2 and g.result == "*" and sorted(g.analysis) == [0, 1]
        await p.set_view(1, g, 2)
        assert p.held == {"A-2": 2} and not p.q.jobs  # a viewer looking does not send it to Toby
        await asyncio.sleep(0.07)
        assert g.analysis[2]["toby"] == {"final": False, "moves": [{"uci": "a2a3", "san": "a3", "p": 0.5}]}
        assert ("analysis", 2, False) in events
        await asyncio.sleep(0.07)
        assert g.analysis[2] is rg.store[2] and ("analysis", 2, True) in events and not p.held
        # the next move before the marks: the previous position's results are sent with it
        g = await d.show(rg, 3)
        events.clear()
        g = await d.show(rg, 4)
        assert ("analysis", 3, True) in events and sorted(g.analysis) == [0, 1, 2, 3]
        await asyncio.sleep(0.12)
        g.analysis[2]["llm"] = {"text": "kept"}
        assert g.result == "1-0" and g.move_at is None
        g = await d.show(rg, 0)  # the next loop starts from the beginning
        assert g.ply == 0 and g.result == "*" and sorted(g.analysis) == []
        g = await d.show(rg, 3)
        assert g.analysis[2]["llm"]["text"] == "kept"
        # 90 s thought x speed 0.1; the clock runs 10 s a second meanwhile (30 s: cut to 3 s, so 10 again)
        assert d.delay(rg, g, 0) == (9.0, 10.0) and d.delay(rg, g, 2) == (3.0, 10.0)
        g = await d.show(rg, 1)
        assert g.clock_rate == 10.0 and g.meta()["clockRate"] == 10.0
    asyncio.run(go())


def test_demo_without_pack_analyses_live(tmp_path):
    from humanboard.demo import DemoPlayer
    from humanboard.pipeline import Pipeline
    games = demo_files(tmp_path, analysed=False)

    async def publish(event, data):
        pass

    async def go():
        cfg = config(demo={"enabled": True, "games": str(games)})
        t = Tournament(cfg)
        p = Pipeline(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        await d.show(d.games[0], 1)
        assert p.q.jobs  # the current position goes to Toby
    asyncio.run(go())


def test_old_demo_pack_is_converted_without_stockfish():
    from humanboard.demo import convert
    old_t = toby_summary(parse_block(BLOCK), white_to_move=True, ply=0)
    old_t["moves"][0].update(cpLoss=0, maia=0.5, tempting=False, es0=0.5)
    old_t.update(sfCheck={"x": 1}, covered=0.9, reeval=True, level="view", final=True)
    old = {"version": 1, "label": "D", "made": "2026-12-08", "curves": {"f": {}},
           "games": [{"group": "A", "pgn": "p", "analysis": {"0": {
               "fen": "f0", "sf": {"cp": 1}, "threat": None, "toby": old_t,
               "llm": {"source": "llm", "text": "Hi", "usd": 0.01, "ms": 9}, "llm_hr": {"source": "template", "text": "x"}}}}]}
    new = convert(old)
    a = new["games"][0]["analysis"]["0"]
    assert set(a) == {"fen", "toby", "llm"} and a["llm"] == {"text": "Hi", "usd": 0.01, "ms": 9}
    assert set(a["toby"]["moves"][0]) <= {"uci", "san", "p", "wdl", "es", "cls", "mark", "drop"}
    assert a["toby"]["final"] and a["toby"]["moves"][2]["mark"] == "blunder" and new["version"] == 2
