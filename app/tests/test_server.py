"""Ratings, time controls, game updates and the per-client event stream (humanboard/state.py, server.py)."""
import asyncio
import json
import pytest
from humanboard.server import Hub
from humanboard.state import effective_ratings, parse_tc
from helpers import pgn, tournament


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
    assert g.key == "A-1-3" and g.ply == 3 and changed and frm == 0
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
    assert g1.key == "B-1-game0001" and g2.key == "B-1-game0002"


def test_rating_change_drops_human_analysis():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
    g.analysis[1] = {"fen": g.fens[1], "toby": {"wdl": [0.3, 0.4, 0.3]}, "coach": {"text": "x"}}
    t.upsert(0, {"group": "A"}, pgn(["e2e4"], white_elo="2050"))
    assert "toby" not in g.analysis[1] and "coach" not in g.analysis[1]


def test_overview_row_has_the_chances_only():
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(["e2e4"]))
    g.analysis[0] = {"fen": g.fens[0], "toby": {"wdl": [0.3, 0.4, 0.3], "final": True}}
    row = g.summary()
    assert row["chances"] == {"ply": 0, "wdl": [0.3, 0.4, 0.3]} and "eval" not in row
    assert set(t.overview()["cfg"]) == {"groupLabel", "sourceUrl", "glow", "arrows", "arrowMinP", "langs", "coach"}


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
    hub.clients[game] = Hub.parse_sub({"rows": [], "game": "A-1-1"})
    hub.clients[other] = Hub.parse_sub({"rows": ["B"]})

    async def run():
        await hub.publish("game", {"key": "A-1-1", "moves": [], "fens": [], "from": 1})
        cur = {"key": "A-1-1", "ply": 1, "fen": ga.fens[1], "stage": "toby", "data": {"wdl": [0.4, 0.3, 0.3], "moves": []}}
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
    asyncio.run(hub.publish("game", {"key": "A-1-1", "moves": [{"uci": "e2e4"}], "fens": ["x"], "from": 0, "ply": 1}))
    data = json.loads(q.get_nowait().decode().split("data: ")[1])
    assert data == {"key": "A-1-1", "ply": 1}
