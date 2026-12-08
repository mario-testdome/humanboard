"""Unit tests for the parts that need no engine: Toby output parsing, ratings, time controls, the move summary,
game updates with corrections, and the per-client event filter. Run: python -m pytest tests"""
import asyncio
import json

import chess
import pytest

from humanboard import config as config_mod
from humanboard.engines import TobyError, parse_block
from humanboard.features import (apply_reeval, grade, mark_stronger, reeval_candidates, set_played, toby_summary,
                              update_cp_loss)
from humanboard.server import Hub
from humanboard.state import Tournament, effective_ratings, parse_tc

FEATURES = config_mod.DEFAULTS["features"]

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
    assert e4["san"] == "e4" and e4["p"] == 0.55 and e4["maia"] == 0.50 and e4["es"] == 0.575
    assert e4["wdl"] == [400, 350, 250] and e4["cp_stm"] == 30
    assert r["moves"][2]["cp_stm"] == -10000  # mate against the mover
    assert r["pos_wdl"] == [395, 352, 253] and r["others"] == 0.05


def test_parse_block_without_position_wdl_fails():
    with pytest.raises(TobyError):
        parse_block([l for l in BLOCK if "position wdl" not in l])


def test_toby_summary_classes_chances_and_tempting():
    s = toby_summary(parse_block(BLOCK), white_to_move=False, fcfg=FEATURES)
    cls = {m["uci"]: m["cls"] for m in s["moves"]}
    assert cls == {"e2e4": "good", "d2d4": "good", "f2f3": "mistake"}
    assert s["wdl"] == [0.253, 0.352, 0.395]  # black to move: turned to White's point of view
    assert s["moves"][0]["wdl"] == [0.25, 0.35, 0.4]
    assert s["mine"] == pytest.approx(0.05)
    f3 = next(m for m in s["moves"] if m["uci"] == "f2f3")
    assert f3["tempting"] and f3["cpLoss"] == 10030
    # marks against the best sure option (e4, 0.575 for the mover): f3 gives away 0.225
    assert f3["mark"] == "blunder" and f3["drop"] == pytest.approx(0.225) and "mark" not in s["moves"][0]
    assert not any(m.get("find") for m in s["moves"])


def test_find_mark_for_a_rare_strong_move():
    block = [l.replace("f2f3 san f3 prob 0.05 maia 0.15 wdl 200 300 500 es 0.350",
                       "f2f3 san f3 prob 0.05 maia 0.15 wdl 500 300 200 es 0.650") for l in BLOCK]
    s = toby_summary(parse_block(block), white_to_move=True, fcfg=FEATURES)
    f3 = next(m for m in s["moves"] if m["uci"] == "f2f3")
    assert f3["find"] and f3["cls"] == "good" and "mark" not in f3
    grade(s, True, FEATURES, ply=FEATURES["find_min_ply"] - 1)  # in the opening: no "!"
    assert not f3.get("find") and f3["cls"] == "good"
    grade(s, True, FEATURES, ply=FEATURES["find_min_ply"])
    assert f3["find"]


def test_disagreement_with_stockfish_revalues_the_move_from_the_position_after_it():
    s = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    d4 = next(m for m in s["moves"] if m["uci"] == "d2d4")
    assert d4["cls"] == "good"
    sf = {"lines": [{"uci": "e2e4", "cp": 30, "mate": None, "wp": 0.528}]}
    # our Stockfish: d4 loses clearly; Toby thought it kept the chances -> Toby looks at the position after d4
    checks = {"d2d4": {"san": "d4", "cp": -150, "mate": None, "wp": 0.365, "pv": ["d4"], "pvUci": ["d2d4"]}}
    assert reeval_candidates(s, sf, checks, True, FEATURES) == ["d2d4"]
    update_cp_loss(s, sf, checks, True)
    assert d4["cpLoss"] == 180
    mine = s["mine"]
    apply_reeval(s, {"d2d4": [0.2, 0.3, 0.5]}, True)  # Toby after d4: White's chances are worse
    grade(s, True, FEATURES)
    assert d4["cls"] == "mistake" and d4["mark"] == "blunder" and d4["reeval"] and s["mine"] > mine
    # ... or Toby confirms the move in practice (a draw it is happy with): it stays good, Stockfish marks nothing
    s = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    apply_reeval(s, {"d2d4": [0.395, 0.352, 0.253]}, True)
    grade(s, True, FEATURES)
    assert next(m for m in s["moves"] if m["uci"] == "d2d4")["cls"] == "good"
    # small disagreement: no extra Toby call
    checks["d2d4"].update(cp=10, wp=0.51)
    assert reeval_candidates(s, sf, checks, True, FEATURES) == []

def test_a_move_most_players_choose_is_marked_when_it_throws_chances_away():
    block = [l.replace("e2e4 san e4 prob 0.55 maia 0.50 wdl 400 350 250 es 0.575",
                       "e2e4 san e4 prob 0.80 maia 0.80 wdl 250 300 450 es 0.400")
              .replace("d2d4 san d4 prob 0.35 maia 0.30 wdl 390 360 250 es 0.570",
                       "d2d4 san d4 prob 0.15 maia 0.15 wdl 450 300 250 es 0.600")
              .replace("score cp 30 wdl", "score cp -40 wdl").replace("score cp 25 nodes", "score cp 50 nodes")
             for l in BLOCK]
    s = toby_summary(parse_block(block), white_to_move=True, fcfg=FEATURES)
    e4 = next(m for m in s["moves"] if m["uci"] == "e2e4")
    # the position's average is close to e4 (most players choose it), but d4 kept 0.2 more of the expected score
    assert e4["mark"] == "blunder" and e4["drop"] == pytest.approx(0.2) and s["mine"] >= 0.8


def test_played_move_is_valued_from_the_position_after_it():
    s = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    # a move outside Toby's list, valued from Toby's chances after it (never from Stockfish)
    set_played(s, "g1f3", "Nf3", [0.2, 0.3, 0.5], True, cp_loss=150)
    grade(s, True, FEATURES)
    assert s["played"]["mark"] == "blunder" and s["played"]["cls"] == "mistake"
    assert s["mine"] == pytest.approx(0.05) and all(m["uci"] != "g1f3" for m in s["moves"])  # f3 only
    # Toby's quick check liked d4, the position after it shows the damage: its arrow and its mark agree
    s = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    d4 = next(m for m in s["moves"] if m["uci"] == "d2d4")
    d4["cpLoss"] = 120
    set_played(s, "d2d4", "d4", [0.3, 0.3, 0.4], True)
    grade(s, True, FEATURES)
    assert d4["mark"] == s["played"]["mark"] == "mistake" and d4["played"] and s["played"]["p"] == 0.35
    # within near_best_cp of the engine's best move: no mark, however the chances went
    d4["cpLoss"] = 20
    grade(s, True, FEATURES)
    assert "mark" not in d4 and d4["cls"] == "good" and "mark" not in s["played"]


def test_pipeline_grades_the_played_move_once_the_next_position_is_known():
    from humanboard.pipeline import Pipeline

    async def publish(event, data):
        pass
    t = Tournament(config_mod.DEFAULTS)
    p = Pipeline(config_mod.DEFAULTS, t, publish)
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["g1f3", "e7e5"]))
    res = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    g.analysis[0] = {"fen": g.fens[0], "sf": {"cp": 30}, "toby": res}
    assert p.grade_played(g, 0) is None  # the position after Nf3 is not analysed yet
    g.analysis[1] = {"fen": g.fens[1], "sf": {"cp": -120}, "toby": {"wdl": [0.2, 0.3, 0.5]}}
    assert p.grade_played(g, 0) is res and res["played"]["san"] == "Nf3" and res["played"]["mark"] == "blunder"
    assert p.grade_played(g, 0) is None  # nothing changed


def test_queue_levels_viewed_shown_watched_rest():
    from humanboard.pipeline import JobQueue

    async def go():
        q = JobQueue()
        j = lambda k, p: {"key": k, "ply": p, "fen": f"{k}{p}"}
        for p in range(4):
            await q.put(j("B-1", p), False)          # nobody looks at these
        await q.put(j("A-1", 9), True)                # current position of a game (on the game list)
        await q.place([j("B-1", 3), j("B-1", 1)], "watched")  # a viewer opened B-1 ...
        await q.place([j("B-1", 2)], "view")          # ... and looks at ply 2
        await q.place([j("B-1", 2)], "back")          # never moved down
        out = [(await q.get()) for _ in range(5)]
        assert [(x["key"], x["ply"]) for x, _ in out] == [("B-1", 2), ("A-1", 9), ("B-1", 3), ("B-1", 1), ("B-1", 0)]
        assert [live for _, live in out] == [False, True, False, False, False] and not q.pending
    asyncio.run(go())


def test_stronger_players_move():
    s = toby_summary(parse_block(BLOCK), white_to_move=True, fcfg=FEATURES)
    s["level"] = {"own": 1800, "strong": 2000,
                  "distOwn": [{"uci": "e2e4", "p": 0.60}, {"uci": "d2d4", "p": 0.30}],
                  "distStrong": [{"uci": "e2e4", "p": 0.45}, {"uci": "d2d4", "p": 0.45}]}
    mark_stronger(s, FEATURES["stronger_gain"])
    assert [m["uci"] for m in s["moves"] if m.get("stronger")] == ["d2d4"]
    s["level"]["distStrong"][1]["p"] = 0.33  # +0.03 only: not clearly more often
    mark_stronger(s, FEATURES["stronger_gain"])
    assert not any(m.get("stronger") for m in s["moves"])


@pytest.mark.parametrize("w,b,group,expected", [
    (2100, 1900, "A", (2100, 1900)),
    (2100, None, "B", (2100, 1400)),
    (None, None, "B", (1400, 1400)),
    (None, 1700, "A", (1900, 1700)),  # group override
])
def test_effective_ratings(w, b, group, expected):
    assert effective_ratings(w, b, {"unrated": 1400, "unrated_by_group": {"A": 1900}}, group) == expected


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


def tournament():
    cfg = config_mod._merge(config_mod.DEFAULTS, {})
    return Tournament(cfg)


def test_upsert_new_game_then_moves_then_correction():
    t = tournament()
    g, frm, changed = t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "g1f3"]))
    assert g.key == "A-3" and g.ply == 3 and changed and frm == 0
    g.analysis = {p: {"fen": g.fens[p], "sf": {}} for p in range(4)}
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
    g.analysis[1] = {"fen": g.fens[1], "sf": {"cp": 20}, "toby": {"wdl": [0.3, 0.4, 0.3]}}
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], white_elo="2050"))
    assert "toby" not in g.analysis[1] and "sf" in g.analysis[1]


def test_reclock_timer_fires_when_the_clock_has_run_and_is_cancelled_by_a_move():
    import time
    from humanboard.pipeline import Pipeline

    async def go():
        t = tournament()
        p = Pipeline(t.cfg, t, None)
        g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))  # black to move, 1:30:00 on its clock
        g.analysis[1] = {"fen": g.fens[1], "sf": {}, "toby": {"clocks": [5340.0, 5400.0]}}
        g.move_at = 1000.0
        # due once black has used 10% of the 5400 s it had at the calculation (more than the 120 s minimum)
        assert p._reclock_target(g) == (1, g.fens[1], 1000.0 + 540)
        g.move_at = time.time() - 600  # already due: fires at once
        p.schedule_reclock(g)
        await asyncio.sleep(0.7)
        job, live = await asyncio.wait_for(p.toby_q.get(), 1)
        assert job["redo"] and job["ply"] == 1 and live is True and not p.reclock_timers
        # not due for a while; a move comes first and cancels the timer
        g.move_at = time.time()
        p.schedule_reclock(g)
        assert g.key in p.reclock_timers
        t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5"]))
        await p.position_added(g, g.ply, live=True)
        assert g.key not in p.reclock_timers
    asyncio.run(go())

def test_results_are_reused_for_the_same_position_ratings_and_close_clocks():
    from humanboard.pipeline import Pipeline

    class FakeEngine:
        calls = 0

        async def analyse(self, *a, **k):
            self.calls += 1
            return {"n": self.calls}

    async def go():
        t = tournament()
        p = Pipeline(t.cfg, t, None)
        g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
        toby, sf = FakeEngine(), FakeEngine()
        args = (toby, g, g.moves, g.fens[1], 2000, 1900)
        raw, clocks = await p._toby_raw(*args, 5400, 5400, "toby")
        assert clocks == [5400, 5400] and toby.calls == 1
        # 100 s later (under the 120 s / 10 % of the recalculation on the clock): the same answer, its clocks
        raw2, clocks2 = await p._toby_raw(*args, 5400, 5300, "toby")
        assert raw2 is raw and clocks2 == [5400, 5400] and toby.calls == 1
        await p._toby_raw(*args, 5400, 4800, "toby")  # 600 s later: computed again
        await p._toby_raw(toby, g, g.moves, g.fens[1], 2050, 1900, 5400, 5400, "toby")  # other rating
        await p._toby_raw(*args, 5400, 5400, "toby", fresh=True)  # recalculation asked for
        assert toby.calls == 4
        a = await p._sf_full(sf, g.moves, g.fens[1], "refute")
        assert await p._sf_full(sf, g.moves, g.fens[1], "sf") is a and sf.calls == 1
    asyncio.run(go())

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
        await hub.publish("analysis", cur)
        await hub.publish("analysis", dict(cur, ply=0, fen=ga.fens[0]))  # backfill of an earlier position
        await hub.publish("broadcast", {"idx": 0})
    asyncio.run(run())
    assert drain(lst) == ["event: row", "event: rowa", "event: broadcast"]
    assert drain(game) == ["event: game", "event: analysis", "event: analysis", "event: broadcast"]
    assert drain(other) == ["event: broadcast"]
    assert ga.aver == 2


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
[advanced.stockfish]
nodes = 1000000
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
    assert cfg["llm"]["enabled"] is True and cfg["llm"]["daily_cap_usd"] == 5 and cfg["llm"]["explain_daily_cap_usd"] == 5
    assert cfg["stockfish"]["nodes"] == 1000000 and cfg["stockfish"]["multipv"] == 5


@pytest.mark.parametrize("text,message", [
    ('[tournament]\ntitel = "X"', 'Unknown setting "titel"'),
    ('[tournamnet]\ntitle = "X"', "Unknown section"),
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


def test_wizard_writes_settings_the_program_accepts(tmp_path):
    import importlib.util, tomllib
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("wizard", Path(__file__).resolve().parent.parent / "tools" / "wizard.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    text = w.render(w.EXAMPLE, "[advanced.toby]\nthreads = 4\n")
    cfg = config_mod.from_settings(tomllib.loads(text))
    assert cfg["broadcasts"][0] == {"broadcast_id": "AbCd1234", "group": "A"} and cfg["toby"]["threads"] == 4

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
        an = {str(p): {"fen": rg.fens[p], "sf": {"wp": 0.5, "cp": 0, "mate": None}, "toby": {"wdl": [0.3, 0.4, 0.3]}}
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
    assert cfg["stockfish"]["check_engines"] == 1
    games.unlink()
    with pytest.raises(config_mod.SettingsError, match="demo games are missing"):
        config_mod.load(str(s))
    s.write_text("[tournament]\nname = \"X\"\n", encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match="No Lichess broadcast"):
        config_mod.load(str(s))


def test_demo_replay_uses_the_pack_and_keeps_texts_across_loops(tmp_path):
    from humanboard.demo import DemoPlayer
    from humanboard.pipeline import Pipeline
    games = demo_files(tmp_path)
    events = []

    async def publish(event, data):
        events.append((event, data.get("ply"), data.get("stage")))

    async def go():
        cfg = config_mod._merge(config_mod.DEFAULTS, {"demo": {"enabled": True, "games": str(games),
                                                               "sf_delay": [0.05, 0.05], "toby_delay": [0.05, 0.05]}})
        t = Tournament(cfg)
        p = Pipeline(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        rg = d.games[0]
        assert len(rg.store) == 5 and p.curves_fixed and await p.by_rating([], rg.fens[1]) == {"grid": [1000], "moves": []}
        g = await d.show(rg, 2)
        # the new position's analysis is not there at once: Stockfish first, then Toby, as on a live server
        assert g.key == "A-2" and g.ply == 2 and g.result == "*" and sorted(g.analysis) == [0, 1]
        await p.set_view(1, g, 2)
        assert p.held == {"A-2": 2} and not p.sf_q.pending  # a viewer looking does not send it to the engines
        await asyncio.sleep(0.07)
        assert g.analysis[2] == {"fen": rg.fens[2], "sf": rg.store[2]["sf"]} and ("analysis", 2, "sf") in events
        await asyncio.sleep(0.07)
        assert g.analysis[2] is rg.store[2] and ("analysis", 2, "toby") in events and not p.held
        assert not p.reclock_timers and not p.sf_q.pending
        # the next move before Toby: the previous position's results are sent with it
        g = await d.show(rg, 3)
        events.clear()
        g = await d.show(rg, 4)
        assert ("analysis", 3, "sf") in events and ("analysis", 3, "toby") in events and sorted(g.analysis) == [0, 1, 2, 3]
        await asyncio.sleep(0.12)
        g.analysis[2]["llm"] = {"source": "llm", "text": "kept"}  # a coach text written on request
        assert g.result == "1-0" and g.move_at is None
        g = await d.show(rg, 0)  # the next loop starts from the beginning
        assert g.ply == 0 and g.result == "*" and sorted(g.analysis) == []
        g = await d.show(rg, 3)
        assert g.analysis[2]["llm"]["text"] == "kept"
        # 90 s thought x speed 0.1; the clock runs 10 s a second meanwhile (30 s: cut to min_s 3, so 10 again)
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
        cfg = config_mod._merge(config_mod.DEFAULTS, {"demo": {"enabled": True, "games": str(games)}})
        t = Tournament(cfg)
        p = Pipeline(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        await d.show(d.games[0], 1)
        assert p.sf_q.pending  # the current position goes to the engines
    asyncio.run(go())


def test_demo_tappable_moves_match_the_board():
    from humanboard.demo import tappable
    a = {"toby": {"moves": [{"uci": "e2e4", "p": 0.5}, {"uci": "d2d4", "p": 0.3}, {"uci": "c2c4", "p": 0.1},
                            {"uci": "g1f3", "p": 0.05}, {"uci": "b2b3", "p": 0.01, "stronger": True}]},
         "sf": {"best": "d2d4", "lines": [{"uci": "d2d4", "wp": 0.55}, {"uci": "g1f3", "wp": 0.54},
                                          {"uci": "a2a3", "wp": 0.40}]}}
    assert tappable(a, 0, FEATURES) == ["e2e4", "d2d4", "c2c4", "b2b3", "g1f3"]


def test_wizard_writes_demo_settings(tmp_path):
    import importlib.util, tomllib
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("wizard", Path(__file__).resolve().parent.parent / "tools" / "wizard.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    v = dict(w.EXAMPLE, **w.DEMO, demo=True)
    cfg = config_mod.from_settings(tomllib.loads(w.render(v)))
    assert cfg["demo"] == {"enabled": True, "games": "demo/nzc2026.pgn"} and "broadcasts" not in cfg


def test_one_ai_call_answers_in_every_language():
    from humanboard.llm import Describer
    d = Describer.__new__(Describer)
    d.langs, d.page_langs = {"en": "English", "hr": "Croatian"}, ["en", "hr"]
    assert d.out_langs() == ["en", "hr"] and '"hr" (Croatian' in d.with_langs("Task.")
    assert d.split('```json\n{"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!", "de": "x"}\n```') == \
        {"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!"}
    assert d.split("Plain text.") == {"en": "Plain text."}

def test_coach_icons_only_from_the_list_and_the_same_in_every_language():
    from humanboard.llm import icons
    t = {"en": "⏰ Black has under five minutes. 🔥 Wow.", "hr": "⏰ Crni ima manje od pet minuta. 🔥"}
    assert icons(t, True) == {"en": "⏰ Black has under five minutes. Wow.", "hr": "⏰ Crni ima manje od pet minuta."}
    assert icons(t, False)["en"] == "Black has under five minutes. Wow."
    assert icons({"en": "⚠ Qxb7 hangs.", "hr": "Qxb7 visi."}, True)["hr"] == "⚠️ Qxb7 visi."
    assert icons({"en": "🔥 Great.", "hr": "🔥 Sjajno."}, True) == {"en": "Great.", "hr": "Sjajno."}