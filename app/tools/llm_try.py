"""Try the AI description prompt on current positions of the running server, with given reasoning efforts.
Usage (from app/): python tools/llm_try.py [n_games] [effort ...]"""
import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from humanboard import config as config_mod  # noqa: E402
from humanboard.llm import Describer, facts  # noqa: E402
from humanboard.state import Game  # noqa: E402


def load_game(key):
    d = json.load(urllib.request.urlopen(f"http://localhost:8080/api/game/{key}"))
    g = Game(d["key"], d["group"], d["board"], d["lichessId"])
    g.white, g.black, g.result = d["white"], d["black"], d["result"]
    g.base, g.inc = d["tc"]
    g.moves = [m["uci"] for m in d["moves"]]
    g.sans = [m["san"] for m in d["moves"]]
    g.clocks = [m["clk"] for m in d["moves"]]
    g.fens = d["fens"]
    g.analysis = {int(k): v for k, v in d["analysis"].items()}
    return g


async def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    efforts = sys.argv[2:] or ["low"]
    cfg = config_mod.load(str(Path(__file__).resolve().parent.parent / config_mod.DEFAULT_SETTINGS))
    st = json.load(urllib.request.urlopen("http://localhost:8080/api/state"))
    games = [load_game(g["key"]) for g in st["games"] if g["result"] == "*"]
    # positions with a refutation line first
    games.sort(key=lambda g: not any(a.get("toby", {}).get("refute") for a in g.analysis.values()))
    async with aiohttp.ClientSession() as session:
        for g in games[:n]:
            key = g.key
            ref = [p for p, a in g.analysis.items() if a.get("toby", {}).get("refute")]
            ply = max(ref) if ref else max(p for p, a in g.analysis.items() if a.get("toby") and a.get("sf"))
            print(f"=== {key} ply {ply} ({g.sans[ply - 1] if ply else ''} just played)")
            f = facts(g, ply, g.analysis[ply])
            for eff in efforts:
                cfg["llm"]["reasoning_effort"] = eff
                d = Describer(cfg, None, None)
                t0 = time.time()
                text, cost = await d.call(session, f)
                print(f"[{eff}, {time.time() - t0:.1f} s, ${cost:.4f}] {text}")
    print("--- facts sample ---")
    print(f)


asyncio.run(main())
