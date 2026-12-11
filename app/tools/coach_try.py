"""Try the AI coach on positions of the demo pack, without a running server: the Stockfish searches it needs, then one
call per position, as on a live server. Prints each text with its times and cost, and writes them all to a JSON lines
file, so two models (or two prompt versions) can be compared on the same positions. Costs money: stops at --limit-usd.

Usage (from app/):
  .venv/bin/python tools/coach_try.py --n 20 --out /tmp/sol.jsonl
  .venv/bin/python tools/coach_try.py --n 20 --model gpt-6-luna --out /tmp/luna.jsonl
  .venv/bin/python tools/coach_try.py --positions 0:27,3:24 --out /tmp/new.jsonl   (game index:half-move)
"""
import argparse
import asyncio
import gzip
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from humanboard import config as config_mod  # noqa: E402
from humanboard.demo import ReplayGame, pack_path  # noqa: E402
from humanboard.coach_brief import brief_text  # noqa: E402
from humanboard.coach import Coach  # noqa: E402
from humanboard.analysis import Analyser  # noqa: E402
from humanboard.state import Tournament  # noqa: E402


def pick(games, n, seed):
    """n positions spread over the games: half where the last move got a mark (the coach has more to say), half
    other positions from half-move 10 on."""
    marked, other = [], []
    for gi, (g, rg) in enumerate(games):
        for ply, a in sorted(rg.store.items()):
            if ply < 10 or not a.get("toby"):
                continue
            prev = rg.store.get(ply - 1) or {}
            pl = ((prev.get("toby") or {}).get("played") or {})
            (marked if pl.get("mark") else other).append((gi, ply))
    rnd = random.Random(seed)
    rnd.shuffle(marked)
    rnd.shuffle(other)
    k = min(len(marked), n // 2)
    return sorted(marked[:k] + other[:n - k])


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "settings.toml"))
    ap.add_argument("--n", type=int, default=20, help="positions (default 20)")
    ap.add_argument("--model", help="model or Azure deployment name (default: the settings')")
    ap.add_argument("--seed", type=int, default=1, help="which positions (the same seed gives the same ones)")
    ap.add_argument("--limit-usd", type=float, default=0.20, help="stop after spending this much (default 0.20)")
    ap.add_argument("--out", help="JSON lines file for the results")
    ap.add_argument("--positions", help="exact positions instead of --n: game index:half-move, comma separated")
    ap.add_argument("--facts", action="store_true", help="also print the facts sent to the model")
    a = ap.parse_args()
    cfg = config_mod.load(a.config, need_source=False)
    coach_cfg = dict(cfg["ai_coach"], enabled=True, daily_cap_usd=a.limit_usd)
    if a.model:
        coach_cfg["model"] = a.model
    cfg = dict(cfg, ai_coach=coach_cfg)

    async def publish(event, data):
        pass
    with gzip.open(pack_path(Path(cfg["demo"]["games"])), "rt", encoding="utf-8") as f:
        pack = json.load(f)
    t = Tournament(cfg)
    p = Analyser(cfg, t, publish)
    p.start_stockfish()
    p.curves.update(pack.get("curves") or {})  # the "moves by rating" graphs, as the demo has them
    coach = Coach(cfg)
    if not coach.key:
        sys.exit("No API key for the AI coach (app/secrets.env).")
    games = []
    for pg in pack["games"]:
        rg = ReplayGame(pg["group"], pg["pgn"], pg["analysis"])
        g, _, _ = t.upsert(0, {"group": pg["group"]}, rg.text(rg.length))
        g.move_at = None
        g.analysis = {ply: {k: v for k, v in x.items() if not k.startswith("coach")} for ply, x in rg.store.items()}
        games.append((g, rg))
    out = open(a.out, "w", encoding="utf-8") if a.out else None
    sf_ms, ai_ms = [], []
    todo = ([tuple(map(int, x.split(":"))) for x in a.positions.split(",")] if a.positions
            else pick(games, a.n, a.seed))
    for gi, ply in todo:
        if not coach.available():
            print(f"stopped: ${coach.today_spent():.3f} spent (limit {a.limit_usd})")
            break
        g = games[gi][0]
        an = g.analysis[ply]
        t0 = time.time()
        ai = await p.coach_searches(g, ply)
        t1 = time.time()
        res = await coach.write(g, ply, an, ai)
        t2 = time.time()
        sf_ms.append(round((t1 - t0) * 1000))
        ai_ms.append(round((t2 - t1) * 1000))
        last = g.sans[ply - 1] if ply else ""
        en = (res or {}).get("en", {})
        print(f"=== {g.key} ply {ply} (after {last}) · Stockfish {t1 - t0:.1f} s · model {t2 - t1:.1f} s · "
              f"${en.get('usd', 0):.4f}")
        if a.facts:
            print(brief_text(g, ply, an, ai))
            print("---")
        for lang, x in (res or {}).items():
            print(f"[{lang}] {x['text']}")
        if not res:
            print("(no answer)")
        if out:
            out.write(json.dumps({"game": gi, "key": g.key, "ply": ply, "last": last, "model": coach.model,
                                  "sf_ms": sf_ms[-1], "ai_ms": ai_ms[-1], "usd": en.get("usd"),
                                  "texts": {k: x["text"] for k, x in (res or {}).items()},
                                  "facts": brief_text(g, ply, an, ai)}, ensure_ascii=False) + "\n")
    if out:
        out.close()

    def p90(v):
        return sorted(v)[max(0, round(0.9 * len(v)) - 1)] / 1000 if v else 0
    print(f"\n{len(ai_ms)} texts, model {coach.model}, ${coach.today_spent():.3f}; Stockfish p90 {p90(sf_ms):.1f} s, "
          f"model p90 {p90(ai_ms):.1f} s, together p90 {p90([x + y for x, y in zip(sf_ms, ai_ms)]):.1f} s")
    if coach.session:
        await coach.session.close()
    await p.stop([])


asyncio.run(main())
