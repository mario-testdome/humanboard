"""Compare the AI coach text with the earlier plain facts (llm.facts_v1, prompts without "How to read the facts") and
with the structured facts in use now (llm.facts) on demo positions: 10 key moments and 10 quiet ones by default.

Usage (from app/):
  python tools/facts_ab.py                      # facts only, no AI calls (free): writes ab/facts_ab.md
  python tools/facts_ab.py --call               # also the coach texts, before and after (costs a few cents)
Options: --config settings-demo.toml, --key 10, --quiet 10, --limit-usd 1.0, --out ab/facts_ab.md

Nothing is changed in the pack or in the running program; the texts are written to the report only."""
import argparse
import asyncio
import gzip
import json
import sys
import time
from pathlib import Path

import aiohttp
import chess
import chess.engine

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
from humanboard import config as config_mod  # noqa: E402
from humanboard import llm as L  # noqa: E402
from humanboard.coachfacts import compute_threat, facts_plus  # noqa: E402
from humanboard.demo import ReplayGame, pack_path  # noqa: E402
from humanboard.state import Tournament  # noqa: E402


def spread(items, n):
    """n items evenly spread over the list (keeps games and phases mixed)."""
    if len(items) <= n:
        return items
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)] if n > 1 else items[:1]


def load_games(cfg):
    games_path = APP / cfg["demo"]["games"]
    with gzip.open(pack_path(games_path), "rt", encoding="utf-8") as f:
        pack = json.load(f)
    t = Tournament(cfg)
    out = []
    for pg in pack["games"]:
        rg = ReplayGame(pg["group"], pg["pgn"], pg["analysis"])
        g, _, _ = t.upsert(0, {"group": pg["group"]}, rg.text(rg.length))
        g.move_at = None
        g.analysis = rg.store
        out.append(g)
    return t, out


# The three positions whose target texts Mario approved (demo game Bro Jacobsen - Anic: after 18...Rf4, 21.Nxc6
# and 24...Rxe8), always among the key moments so the result can be compared with those texts.
PINNED = ("Bro Jacobsen", (36, 41, 48))


def select(games, n_key, n_quiet):
    key, quiet, pinned = [], [], []
    for g in games:
        for ply, a in sorted(g.analysis.items()):
            if ply < 8 or not a.get("sf") or not a.get("toby") or a.get("fen") != g.fens[ply]:
                continue
            k, head = L.moment(g, ply, a)
            if PINNED[0] in (g.white.get("name") or "") and ply in PINNED[1]:
                pinned.append((g, ply, head))
            elif k:
                key.append((g, ply, head))
            elif head.startswith("A quiet moment") and ply >= 16:
                quiet.append((g, ply, head))
    return pinned + spread(key, max(0, n_key - len(pinned))), spread(quiet, n_quiet)


async def run(args):
    cfg = config_mod.load(str(APP / args.config), need_source=False)
    t, games = load_games(cfg)
    key, quiet = select(games, args.key, args.quiet)
    engine = chess.engine.SimpleEngine.popen_uci(cfg["stockfish"]["path"])
    engine.configure({"Threads": 1, "Hash": 64})
    desc = None
    if args.call:
        cfg["llm"]["enabled"] = True
        desc = L.Describer(cfg, t, None)
        desc.page_langs = ["en"]  # English only: the comparison is about content, not translation
        if not desc.key:
            sys.exit("No API key for the AI coach (app/secrets.env).")
        # the earlier prompt: the same, without the section on reading the structured facts
        start = desc.system.index("How to read the facts")
        system_before = desc.system[:start] + desc.system[desc.system.index("Plain language:", start):]
    rows, spent = [], 0.0
    session = aiohttp.ClientSession() if args.call else None
    try:
        for kind, items in (("KEY", key), ("QUIET", quiet)):
            for g, ply, head in items:
                a = g.analysis[ply]
                board = chess.Board(g.fens[ply])
                t0 = time.time()
                threat = compute_threat(engine, board)
                threat_ms = round((time.time() - t0) * 1000)
                before, after = L.facts_v1(g, ply, a), facts_plus(g, ply, a, threat)
                row = {"kind": kind, "game": f"{g.white.get('name')} - {g.black.get('name')}", "key": g.key, "ply": ply,
                       "move": f"{(ply - 1) // 2 + 1}{'.' if (ply - 1) % 2 == 0 else '...'}{g.sans[ply - 1]}",
                       "fen": g.fens[ply], "headline": head, "threat_ms": threat_ms,
                       "facts_before": before, "facts_after": after,
                       "chars_before": len(before), "chars_after": len(after)}
                if args.call and spent < args.limit_usd:
                    for name, user, system in (("before", before, system_before), ("after", after, None)):
                        try:
                            text, cost = await desc.call(session, user, system)
                            spent += cost
                            row[f"text_{name}"] = desc.split(text).get("en", text)
                            row[f"usd_{name}"] = round(cost, 5)
                        except Exception as e:
                            row[f"text_{name}"] = f"(call failed: {e})"
                rows.append(row)
                print(f"{kind} {row['game']} {row['move']}: {row['chars_before']} -> {row['chars_after']} chars, "
                      f"threat {threat_ms} ms", file=sys.stderr)
    finally:
        engine.quit()
        if session:
            await session.close()
    out = APP / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    out.write_text(report(rows, spent, args.call), encoding="utf-8")
    print(f"wrote {out} ({len(rows)} positions, ${spent:.3f})", file=sys.stderr)


def report(rows, spent, called):
    lines = ["# AI coach: today's facts vs structured facts", "",
             f"{len(rows)} demo positions; AI cost ${spent:.3f}." if called else
             f"{len(rows)} demo positions; facts only (no AI calls).", ""]
    avg = lambda k: round(sum(r[k] for r in rows) / max(1, len(rows)))
    lines.append(f"Average facts length: {avg('chars_before')} characters today, {avg('chars_after')} structured "
                 f"(about {avg('chars_before') // 4} vs {avg('chars_after') // 4} tokens).")
    lines.append("")
    for i, r in enumerate(rows, 1):
        lines += [f"## {i}. {r['kind']}: {r['game']}, after {r['move']}", "",
                  f"`{r['fen']}`  ", f"Headline from the code: {r['headline']}", ""]
        if called:
            lines += [f"**Before:** {r.get('text_before', '-')}", "", f"**After:** {r.get('text_after', '-')}", ""]
    lines += ["# Appendix: the facts the model got", ""]
    for i, r in enumerate(rows, 1):
        lines += [f"## {i}. {r['game']}, after {r['move']}", "", "### Before", "```", r["facts_before"], "```",
                  "### After", "```", r["facts_after"], "```", ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="settings-demo.toml")
    ap.add_argument("--key", type=int, default=10)
    ap.add_argument("--quiet", type=int, default=10)
    ap.add_argument("--call", action="store_true", help="write the coach texts (costs money)")
    ap.add_argument("--limit-usd", type=float, default=1.0)
    ap.add_argument("--out", default="ab/facts_ab.md")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
