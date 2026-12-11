"""Demo mode: replayed games with their analysis computed in advance (humanboard/demo.py)."""
import asyncio
import json
import pytest
from humanboard import config as config_mod
from humanboard import constants as C
from humanboard.state import Tournament
from helpers import pgn, config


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
    from humanboard.analysis import Analyser
    monkeypatch.setattr(C, "DEMO_FIRST_DELAY", (0.05, 0.05))
    monkeypatch.setattr(C, "DEMO_DEEP_DELAY", (0.05, 0.05))
    games = demo_files(tmp_path)
    events = []

    async def publish(event, data):
        events.append((event, data.get("ply"), (data.get("data") or {}).get("final")))

    async def go():
        cfg = config(demo={"enabled": True, "games": str(games)})
        t = Tournament(cfg)
        p = Analyser(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        rg = d.games[0]
        assert len(rg.store) == 5 and await p.by_rating([], rg.fens[1]) == {"grid": [1000], "moves": []}
        g = await d.show(rg, 2)
        # the new position's analysis is not there at once: the arrows first, then the rest, as on a live server
        assert g.key == "A-1-2" and g.ply == 2 and g.result == "*" and sorted(g.analysis) == [0, 1]
        await p.set_view(1, g, 2)
        assert p.held == {"A-1-2": 2} and not p.q.jobs  # a viewer looking does not send it to Toby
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
        g.analysis[2]["coach"] = {"text": "kept"}
        assert g.result == "1-0" and g.move_at is None
        g = await d.show(rg, 0)  # the next loop starts from the beginning
        assert g.ply == 0 and g.result == "*" and sorted(g.analysis) == []
        g = await d.show(rg, 3)
        assert g.analysis[2]["coach"]["text"] == "kept"
        # 90 s thought x speed 0.1; the clock runs 10 s a second meanwhile (30 s: cut to 3 s, so 10 again)
        assert d.delay(rg, g, 0) == (9.0, 10.0) and d.delay(rg, g, 2) == (3.0, 10.0)
        g = await d.show(rg, 1)
        assert g.clock_rate == 10.0 and g.meta()["clockRate"] == 10.0
    asyncio.run(go())


def test_demo_without_pack_analyses_live(tmp_path):
    from humanboard.demo import DemoPlayer
    from humanboard.analysis import Analyser
    games = demo_files(tmp_path, analysed=False)

    async def publish(event, data):
        pass

    async def go():
        cfg = config(demo={"enabled": True, "games": str(games)})
        t = Tournament(cfg)
        p = Analyser(cfg, t, publish)
        d = DemoPlayer(cfg, t, p, publish)
        await d.show(d.games[0], 1)
        assert p.q.jobs  # the current position goes to Toby
    asyncio.run(go())
