"""Every round of the tournament, the saved games and the archive server (state.py, store.py, ingest.py), and the
graphs and AI texts written for every position (analysis.py)."""
import asyncio
import json
import time

from humanboard.analysis import Analyser
from humanboard.ingest import split_games
from humanboard.server import Hub
from humanboard.state import Game
from humanboard.store import Saver, Store, restore_info
from helpers import pgn, tournament

FINAL = {"wdl": [0.4, 0.3, 0.3], "moves": [], "final": True}


def rounds(t, statuses):
    t.rounds[0] = [{"n": i + 1, "id": f"r{i + 1}", "name": f"Round {i + 1}", "status": s, "startsAt": None}
                   for i, s in enumerate(statuses)]


# ---- rounds -------------------------------------------------------------------------------------------------------
def test_key_has_group_round_and_board():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="3.7"), 3, "r3")
    assert g.key == "A-3-7" and g.round == 3 and g.round_id == "r3" and g.summary()["round"] == 3
    h, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="1.7", gid="other"), 1, "r1")
    assert h.key == "A-1-7" and len(t.games) == 2  # the rounds no longer overwrite each other


def test_current_round_is_the_live_one_else_the_latest_with_games():
    t = tournament()
    rounds(t, ["finished", "live", "upcoming"])
    assert t.current_round() == 2
    rounds(t, ["finished", "finished", "upcoming"])
    assert t.current_round() == 2
    rounds(t, ["upcoming", "upcoming"])
    assert t.current_round() == 1
    t.upsert(0, {"group": "A"}, pgn(["e2e4"]), 2, "r2")  # pairings published early
    assert t.current_round() == 2
    assert [r["status"] for r in t.round_list()] == ["upcoming", "upcoming"]


def test_overview_has_the_rounds_and_the_current_rounds_games():
    t = tournament()
    rounds(t, ["finished", "live"])
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="1.1", gid="a"), 1, "r1")
    t.upsert(0, {"group": "A"}, pgn(["d2d4"], board="2.1", gid="b"), 2, "r2")
    ov = t.overview()
    assert ov["current"] == 2 and [r["n"] for r in ov["rounds"]] == [1, 2]
    assert [g["key"] for g in ov["games"]] == ["A-2-1"]
    assert [g["key"] for g in t.round_games(1)] == ["A-1-1"]


def test_hub_rows_only_of_the_round_shown():
    t = tournament()
    rounds(t, ["finished", "live"])
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], board="1.1", gid="a"), 1, "r1")
    t.upsert(0, {"group": "A"}, pgn(["d2d4"], board="2.1", gid="b"), 2, "r2")
    hub = Hub(t)
    now, old = asyncio.Queue(), asyncio.Queue()
    hub.clients[now] = Hub.parse_sub({"rows": ["A"]})              # the current round
    hub.clients[old] = Hub.parse_sub({"rows": ["A"], "round": 1})

    async def run():
        await hub.publish("game", {"key": "A-1-1", "moves": [], "fens": [], "from": 1})
        await hub.publish("game", {"key": "A-2-1", "moves": [], "fens": [], "from": 1})
        await hub.publish("rounds", t.rounds_info())
    asyncio.run(run())
    keys = lambda q: [json.loads(m.decode().split("data: ")[1]).get("key") for m in
                      [q.get_nowait() for _ in range(q.qsize())]]
    assert keys(now) == ["A-2-1", None] and keys(old) == ["A-1-1", None]


def test_split_games_of_a_round_file():
    text = pgn(["e2e4"], gid="a") + "\n\n" + pgn(["d2d4"], gid="b") + "\n"
    parts = split_games(text)
    assert len(parts) == 2 and parts[1].startswith("[Event") and "d4" in parts[1]


def test_empty_duplicate_on_a_board_does_not_replace_the_game():
    t = tournament()
    t.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5"], board="3.13", gid="real"), 3)
    assert t.upsert(0, {"group": "A"}, pgn([], board="3.13", gid="stale"), 3) is None
    assert t.games["A-3-13"].lichess_id == "real"


# ---- saved games --------------------------------------------------------------------------------------------------
def game_with_analysis(t):
    g, _, _ = t.upsert(0, {"group": "B"}, pgn(["e2e4", "e7e5"], board="2.4"), 2, "r2")
    g.analysis[1] = {"fen": g.fens[1], "toby": FINAL, "coach": {"text": "x"}, "curve": {"grid": [1], "moves": []},
                     "ai": {"now": None}}
    return g


def test_store_round_trip(tmp_path):
    t = tournament()
    g = game_with_analysis(t)
    s = Store(tmp_path / "hb.sqlite")
    s.write([(g.key, g.round, json.dumps(g.to_store()))])
    (h,) = s.load()
    assert h.to_store() == g.to_store() and h.key == "B-2-4" and h.analysis[1]["curve"]
    # viewers get the game without the server's own parts
    assert "curve" not in h.full()["analysis"]["1"] and "ai" not in h.full()["analysis"]["1"]
    assert h.full()["analysis"]["1"]["coach"] == {"text": "x"}


def test_store_of_other_broadcasts_is_kept_aside(tmp_path):
    s = Store(tmp_path / "hb.sqlite")
    assert s.claim("one") is None
    s.write([("A-1-1", 1, json.dumps(Game("A-1-1", "A", 1, "x").to_store()))])
    assert s.claim("one") is None and len(s.load()) == 1
    moved = s.claim("two")
    assert moved is not None and moved.exists() and s.load() == []


def test_saver_writes_only_changed_games_and_the_rounds(tmp_path):
    t = tournament()
    rounds(t, ["finished", "live"])
    g = game_with_analysis(t)
    s = Store(tmp_path / "hb.sqlite")
    sv = Saver(s, t)
    rows, vers, info = sv._collect()
    assert [r[0] for r in rows] == [g.key] and info["rounds"][1]["status"] == "live"
    sv.flush()
    assert len(s.load()) == 1 and s.get_meta("info")["rounds"][0]["n"] == 1
    assert sv._collect()[0] == [] and sv._collect()[2] is None  # nothing new
    g.aver += 1
    assert [r[0] for r in sv._collect()[0]] == [g.key]


def test_archive_reads_an_exported_copy(tmp_path):
    t = tournament()
    rounds(t, ["finished", "finished"])
    g = game_with_analysis(t)
    s = Store(tmp_path / "hb.sqlite")
    sv = Saver(s, t)
    sv.flush()
    s.export(tmp_path / "copy.sqlite")
    a = Store(tmp_path / "copy.sqlite", read_only=True)
    t2 = tournament()
    restore_info(t2, a)
    for h in a.load():
        t2.games[h.key] = h
    assert list(t2.games) == [g.key] and t2.current_round() == 2
    assert [r["status"] for r in t2.round_list()] == ["finished", "finished"]


def test_archive_computes_nothing():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
    p = Analyser(dict(t.cfg, archive=True), t, None)

    async def run():
        await p.game_changed(g)
        return p.start()
    assert asyncio.run(run()) == [] and not p.q.jobs


# ---- graphs and AI texts for every position ------------------------------------------------------------------------
def analysed(t, moves, result="*", rnd=1, board="1.1", gid="ga", curve=True):
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(moves, board=board, gid=gid, result=result), rnd, f"r{rnd}")
    for p in range(g.ply + 1):
        g.analysis[p] = {"fen": g.fens[p], "toby": dict(FINAL), **({"curve": {"grid": [], "moves": []}} if curve else {})}
    return g


def test_graph_of_a_position_is_queued_once_or_copied():
    t = tournament()
    g = analysed(t, ["e2e4", "e7e5"], curve=False)
    p = Analyser(t.cfg, t, None)

    async def run():
        await p.want_curve(g, 2)
        await p.want_curve(g, 2)
        assert len(p.q.jobs) == 1 and p.curve_wait[g.fens[2]] == {(g.key, 2)}
        p.curves[g.fens[1]] = {"grid": [1], "moves": []}  # the same position was computed for another game
        await p.want_curve(g, 1)
        assert g.analysis[1]["curve"] == {"grid": [1], "moves": []} and len(p.q.jobs) == 1
    asyncio.run(run())


def test_texts_current_positions_first_then_each_game_in_move_order():
    t = tournament()
    rounds(t, ["finished", "live"])
    old = analysed(t, ["e2e4", "e7e5"], result="1-0", rnd=1, gid="old")
    live = analysed(t, ["d2d4", "d7d5", "c2c4"], rnd=2, gid="live")
    live.analysis[1]["coach"] = {"text": "done"}
    p = Analyser(t.cfg, t, None)
    first, rest, again = p.coach_todo()
    # the live game's current position, then its first position without a text, then the earlier round
    assert [(g.key, ply) for g, ply in first] == [(live.key, 3)]
    assert [(g.key, ply) for g, ply in rest] == [(live.key, 0), (old.key, 0)]
    assert again == []
    # a position without its graph waits (and the graph is queued again); its game's later ones wait too
    del live.analysis[0]["curve"]
    p.coach_tried[(old.key, 0, old.fens[0])] = time.time()  # failed a moment ago
    first, rest, again = p.coach_todo()
    assert [(g.key, ply) for g, ply in first] == [(live.key, 3)] and rest == [] and again == [(live, "curve", 0)]
