"""Demo mode: finished games replayed in a loop, with their analysis computed in advance (for us, to get the feel of it).

A demo needs no Lichess broadcast and almost no CPU. Two files (settings [demo] games, default demo/nzc2026.pgn):
  * <name>.pgn             the games: clean PGN with clocks, a Group tag per game and optionally a DemoRound tag
                           (the round it is shown in, default 1; Round "4.2" gives board 2);
  * <name>.v3.pack.json.gz their analysis (Toby's answers, "moves by rating" graphs, AI coach texts), made with
                           python -m humanboard.demo build (Toby), then ai (texts; costs money).
Without the pack the demo still runs and the server analyses the positions itself.

The replay: the games of earlier rounds stand finished; every game of the last round is played again from its first
move, a move every (time the player really took x speed) seconds, between DEMO_MIN_S and DEMO_MAX_S. A finished game stays on its final position for DEMO_FINAL_S
seconds and starts again. A new position's arrows appear after a short random delay, their colours and marks a little
later, as on a live server. AI coach texts come from the pack only (nothing is paid for while it loops).
"""
import argparse
import asyncio
import gzip
import io
import json
import logging
import random
import sys
import time
from pathlib import Path

import chess
import chess.pgn

from . import constants as C
from .grading import best_option, first_view
from .ingest import game_event
from .state import Tournament, parse_pgn_game

log = logging.getLogger("demo")
PACK_VERSION = 3  # 3: coach texts under coach/coach_<lang> (were llm/llm_<lang>)


def pack_path(games_path):
    p = Path(games_path)
    return p.with_name(f"{p.stem}.v{PACK_VERSION}.pack.json.gz")


def read_games(path):
    """The demo PGN -> list of (group, pgn text)."""
    text = Path(path).read_text(encoding="utf-8-sig")
    out, pg = [], io.StringIO(text)
    while (g := chess.pgn.read_game(pg)) is not None:
        group = g.headers.get("Group") or "A"
        out.append((group, str(g)))
    return out


def _clock(s):
    s = max(0, int(round(s)))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def pgn_upto(headers, sans, clocks, ply, result):
    """The game's PGN after ply half-moves, with result (\"*\" while it is being replayed)."""
    h = dict(headers)
    h["Result"] = result
    out = [f'[{k} "{str(v).replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"]' for k, v in h.items()]
    moves = []
    for i in range(ply):
        if i % 2 == 0:
            moves.append(f"{i // 2 + 1}.")
        moves.append(sans[i])
        if clocks[i] is not None:
            moves.append("{ [%clk " + _clock(clocks[i]) + "] }")
    moves.append(result)
    return "\n".join(out) + "\n\n" + " ".join(moves) + "\n"


class ReplayGame:
    """One demo game: its moves, its clocks and its analysis per ply (kept across loops)."""

    def __init__(self, group, pgn_text, analysis=None):
        self.group = group
        h, self.moves, self.sans, self.clocks, self.fens = parse_pgn_game(pgn_text)
        self.headers = {k: v for k, v in h.items()}
        self.round = int(self.headers.get("DemoRound") or 1)
        self.result = self.headers.get("Result", "*")
        self.store = {int(p): a for p, a in (analysis or {}).items()}  # ply -> analysis dict
        self.cur = None   # the ply shown now
        self.got = 2      # stages of its analysis that have "arrived" (0 none, 1 the arrows, 2 everything)
        self.task = None  # the delayed arrival
        self.wait = 0.0   # seconds until the next move is shown

    def stored(self, ply):
        a = self.store.get(ply)
        return bool(a and a.get("fen") == self.fens[ply] and (a.get("toby") or {}).get("final"))

    @property
    def length(self):
        return len(self.moves)

    def text(self, ply):
        return pgn_upto(self.headers, self.sans, self.clocks, ply, self.result if ply == self.length else "*")

    def spent(self, i, base, inc):
        """Seconds the player of move i really took (from the clocks), or None."""
        after = self.clocks[i] if i < len(self.clocks) else None
        if after is None:
            return None
        before = base
        for p in range(i - 2, -1, -2):
            if self.clocks[p] is not None:
                before = self.clocks[p]
                break
        return max(0.0, before + inc - after)  # the clock after a move includes its increment


def load(cfg):
    """(games, pack or None) of the configured demo."""
    path = Path(cfg["demo"]["games"])
    games = read_games(path)
    pp = pack_path(path)
    pack = None
    if pp.exists():
        with gzip.open(pp, "rt", encoding="utf-8") as f:
            pack = json.load(f)
        if pack.get("version") != PACK_VERSION:
            log.warning("demo pack %s has version %s, expected %s: ignored", pp, pack.get("version"), PACK_VERSION)
            pack = None
    return games, pack


class DemoPlayer:
    """Replays the demo games into the tournament, as the broadcast followers do with Lichess."""

    def __init__(self, cfg, tournament, analyser, publish):
        self.cfg, self.t, self.analyser, self.publish = cfg, tournament, analyser, publish
        self.dcfg = cfg["demo"]
        games, pack = load(cfg)
        # a pack game belongs to the demo game with the same moves (its tags, such as Group, may have changed)
        by_moves = {}
        if pack:
            for pg in pack["games"]:
                parsed = parse_pgn_game(pg["pgn"])
                if parsed:
                    by_moves[tuple(parsed[1])] = pg.get("analysis")
            analyser.curves.update(pack.get("curves") or {})
        else:
            log.warning("no analysis pack next to %s: the server analyses the demo games itself "
                        "(make one with python -m humanboard.demo build)", self.dcfg["games"])
        self.games = [ReplayGame(g, text) for g, text in games]
        for rg in self.games:
            rg.store = {int(p): a for p, a in (by_moves.get(tuple(rg.moves)) or {}).items()}
            for a in rg.store.values():  # packs made before grading named the best likely move (13. 12. 2026)
                t = a.get("toby")
                if t and t.get("final") and "best" not in t:
                    b = best_option(t)
                    t["best"] = b["uci"] if b else None
        self.by_key = {}  # game key -> ReplayGame
        analyser.demo_entry = self.entry
        missing =sum(1 for g in self.games if not g.store)
        if pack and missing:
            log.warning("%d demo game(s) are not in the analysis pack (the PGN changed?): analysed live", missing)
        self.bcfg = {"group": None}
        self.info = {"idx": 0, "name": self.dcfg.get("label") or (pack or {}).get("label") or "Demo",
                     "round": self.dcfg.get("label") or (pack or {}).get("label") or "Demo", "roundId": None,
                     "status": "live", "group": None, "groups": sorted({g.group for g in self.games})}
        tournament.broadcasts[0] = self.info

    def delay(self, rg, game, i):
        """(seconds before move i is shown, how fast the mover's clock runs meanwhile). The clock runs 1 / speed
        seconds per second (10 at speed 0.1), faster or slower where the delay is cut to min_s..max_s, so it
        reaches the time the move really left on the clock."""
        speed = self.dcfg["speed"]
        s = rg.spent(i, game.base, game.inc)
        s = 30.0 if s is None else s
        wait = min(C.DEMO_MAX_S, max(C.DEMO_MIN_S, s * speed))
        return wait, (s / wait if s > 0 else 1.0 / speed)

    async def show(self, rg, ply):
        """Put game rg at ply (forward, or back to the start for a new loop) and tell the viewers. The new
        position's analysis from the pack arrives after short delays, as it would on a live server."""
        res = self.t.upsert(0, {"group": rg.group}, rg.text(ply), rg.round)
        if res is None:
            return None
        g, frm, changed = res
        self.by_key[g.key] = rg
        if rg.task:
            rg.task.cancel()
            rg.task = None
        self.analyser.held.pop(g.key, None)
        prev, rg.cur = rg.cur, ply
        # positions analysed live (no pack) join the store, then the game gets the store's analysis before ply
        for p, a in g.analysis.items():
            if p not in rg.store and a.get("fen") == rg.fens[p] and (a.get("toby") or {}).get("final"):
                rg.store[p] = a
        g.analysis = {p: rg.store[p] for p in range(ply) if rg.stored(p)}
        g.move_at = time.time() if g.result == "*" else None
        rg.wait, g.clock_rate = self.delay(rg, g, ply) if ply < rg.length else (C.DEMO_FINAL_S, 1.0)
        g.aver += 1
        await self.publish("game", game_event(g, frm))
        if prev is not None and prev < ply and rg.got < 2 and prev in g.analysis:
            await self.tell(g, prev, g.analysis[prev])  # everything came before the next move
        if rg.stored(ply):
            rg.got = 0
            self.analyser.held[g.key] = ply  # a viewer opening it now does not send it to the engines
            rg.task = asyncio.create_task(self.arrive(rg, g, ply, rg.store[ply]))
        else:
            rg.got = 2
            await self.analyser.position_added(g, ply, live=g.result == "*")
        return g

    def entry(self, g, ply, fen):
        """Position ply's entry in the pack (its AI coach texts), or None."""
        rg = self.by_key.get(g.key)
        a = rg.store.get(ply) if rg else None
        return a if a and a.get("fen") == fen else None

    async def tell(self, g, ply, a, data=None):
        await self.publish("analysis", {"key": g.key, "ply": ply, "fen": a["fen"], "stage": "toby",
                                         "data": data or a["toby"]})

    async def arrive(self, rg, g, ply, a):
        """The arrows (Toby's first block) after DEMO_FIRST_DELAY seconds, the colours, marks and chances
        DEMO_DEEP_DELAY seconds later (random within the ranges)."""
        try:
            await asyncio.sleep(random.uniform(*C.DEMO_FIRST_DELAY))
            first = first_view(a["toby"])
            g.analysis[ply] = {"fen": a["fen"], "toby": first}
            rg.got = 1
            await self.tell(g, ply, a, first)
            await asyncio.sleep(random.uniform(*C.DEMO_DEEP_DELAY))
            g.analysis[ply] = a
            rg.got = 2
            await self.tell(g, ply, a)
        finally:
            if self.analyser.held.get(g.key) == ply:
                self.analyser.held.pop(g.key, None)

    async def play(self, k):
        """Games of earlier rounds stand finished; the last round's games are replayed from their first move."""
        rg = self.games[k]
        if rg.round < max(g.round for g in self.games):
            if await self.show(rg, rg.length) is None:
                log.error("demo game %d cannot be shown", k)
            return
        ply = 0
        while True:
            g = await self.show(rg, ply)
            if g is None:
                log.error("demo game %d cannot be shown; stopped", k)
                return
            await asyncio.sleep(rg.wait)
            ply = 0 if ply >= rg.length else ply + 1

    async def run(self):
        log.info("demo: %d games, %d positions analysed in advance", len(self.games),
                 sum(len(g.store) for g in self.games))
        await asyncio.gather(*(self.play(k) for k in range(len(self.games))))


# ---- building the analysis pack ------------------------------------------------------------------------------------
async def build_async(cfg, games_path, out_path):
    """Toby's analysis of every position of the demo games and their "moves by rating" graphs, into a new pack."""
    from .analysis import Analyser

    async def publish(event, data):
        pass

    cfg = dict(cfg, demo=dict(cfg["demo"], enabled=True))  # no recalculation on the clock
    t = Tournament(cfg)
    p = Analyser(cfg, t, publish)
    done = {}

    def signal(g, ply):  # a position's final analysis is there
        ev = done.get((g.key, ply))
        if ev:
            ev.set()
    p.on_done = signal
    workers = p.start()
    games = read_games(games_path)
    t0 = time.time()
    total = sum(len(parse_pgn_game(text)[1]) + 1 for _, text in games)
    counter = {"n": 0}

    async def one(group, text):
        rg = ReplayGame(group, text)
        g = None
        for ply in range(rg.length + 1):
            g, _, _ = t.upsert(0, {"group": group}, rg.text(ply), rg.round)  # the round as in the demo (game key)
            g.move_at = None  # Toby gets the clocks of the position exactly (no thinking time running)
            counter["n"] += 1
            if chess.Board(g.fens[ply]).is_game_over(claim_draw=False):
                continue
            ev = done[(g.key, ply)] = asyncio.Event()
            await p.position_added(g, ply)
            try:
                await asyncio.wait_for(ev.wait(), 600)
            except asyncio.TimeoutError:
                log.warning("%s ply %d: no analysis after 10 min; skipped", g.key, ply)
            if counter["n"] % 25 == 0:
                el = time.time() - t0
                log.info("analysed %d / %d positions (%.0f s, ~%.0f s left)", counter["n"], total, el,
                         el / counter["n"] * (total - counter["n"]))
        return rg, g

    results = await asyncio.gather(*(one(gr, tx) for gr, tx in games))
    log.info("positions done in %.0f s; now the \"moves by rating\" graphs", time.time() - t0)
    curves, sem = {}, asyncio.Semaphore(8)

    async def curve(moves, fen):
        async with sem:
            c = await p.by_rating(moves, fen)
            if c:
                curves[fen] = c
    await asyncio.gather(*(curve(rg.moves[:ply], rg.fens[ply]) for rg, g in results for ply in range(rg.length + 1)
                           if not chess.Board(rg.fens[ply]).is_game_over(claim_draw=False)))
    await p.stop(workers)
    pack = {"version": PACK_VERSION, "label": cfg["demo"].get("label") or "", "made": time.strftime("%Y-%m-%d"),
            "games": [], "curves": curves}
    for (group, text), (rg, g) in zip(games, results):
        an = {str(ply): {"fen": a["fen"], "toby": a["toby"]} for ply, a in sorted(g.analysis.items())
              if a.get("fen") == rg.fens[ply] and (a.get("toby") or {}).get("final")}
        pack["games"].append({"group": group, "pgn": text.strip(), "analysis": an})
    save(pack, out_path)
    log.info("wrote %s (%d games, %d positions, %d graphs) in %.0f s", out_path, len(pack["games"]),
             sum(len(x["analysis"]) for x in pack["games"]), len(curves), time.time() - t0)


def save(pack, path):
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(pack, f, separators=(",", ":"))


async def ai_async(cfg, games_path, limit_usd, redo=False, only=None):
    """Write the AI coach text of every pack position (every interface language, one call each) into the pack, with
    the Stockfish lines the live server would search for it. Each game's positions are written in ply order (one chain
    per game, the games side by side), so that a text sees the earlier texts and their standing (coach_brief.py). Resumable
    (texts already there are kept unless redo); saved every 50 calls; stops at limit_usd. only: pack game indices
    (from 0) to write, or None for all."""
    from .coach import Coach, stage
    from .analysis import Analyser

    async def publish(event, data):
        pass
    pp = pack_path(games_path)
    with gzip.open(pp, "rt", encoding="utf-8") as f:
        pack = json.load(f)
    cfg = dict(cfg, ai_coach=dict(cfg["ai_coach"], enabled=True, daily_cap_usd=limit_usd))
    t = Tournament(cfg)
    p = Analyser(cfg, t, publish)
    p.curves.update(pack.get("curves") or {})  # the "moves by rating" graphs come from the pack (no Toby here)
    p.start_stockfish()
    coach = Coach(cfg)
    if not coach.key:
        sys.exit("No API key for the AI coach (app/secrets.env).")
    langs = coach.out_langs()
    sem, state = asyncio.Semaphore(6), {"n": 0, "stop": False}
    t0 = time.time()

    async def one(g, ply, a):
        async with sem:
            if state["stop"] or not coach.available():
                state["stop"] = True
                return
            ai = await p.coach_searches(g, ply)
            for k in [k for k in a if k.startswith("coach")]:
                a.pop(k)  # a failed call leaves no stale text for the next positions to read as an earlier one
            out = await coach.write(g, ply, a, ai)
            for lang, res in (out or {}).items():
                a[stage(lang)] = res
            a.pop("ai", None)  # the lines are not kept in the pack
            state["n"] += 1
            if state["n"] % 50 == 0:
                save(pack, pp)
                log.info("%d calls, $%.2f, %.0f s", state["n"], coach.today_spent(), time.time() - t0)

    async def chain(g, todo):
        for ply, a in todo:
            await one(g, ply, a)

    chains, n = [], 0
    for gi, pg in enumerate(pack["games"]):
        if only is not None and gi not in only:
            continue
        rg = ReplayGame(pg["group"], pg["pgn"], pg["analysis"])
        g, _, _ = t.upsert(0, {"group": pg["group"]}, rg.text(rg.length), rg.round)
        g.move_at = None
        g.analysis = rg.store  # the same dicts as in the pack: texts land in the pack
        todo = [(ply, a) for ply, a in sorted(rg.store.items())
                if redo or any(not a.get(stage(lang)) for lang in langs)]
        n += len(todo)
        chains.append(chain(g, todo))
    log.info("%d calls to make in %d games (each writes %s)", n, len(chains), ", ".join(langs))
    await asyncio.gather(*chains)
    if state["stop"]:
        log.warning("limit of $%.2f reached; stopped (run again to continue)", limit_usd)
    await p.stop([])
    if coach.session is not None:
        await coach.session.close()
    save(pack, pp)
    log.info("done: %d calls, $%.2f, %.0f s; pack %s", state["n"], coach.today_spent(), time.time() - t0, pp)


def main():
    from . import config as config_mod
    from .__main__ import default_settings
    ap = argparse.ArgumentParser(description="HumanBoard demo pack: build (Toby's analysis of the demo games), "
                                             "ai (the AI coach texts; costs money)")
    ap.add_argument("command", choices=["build", "ai"])
    ap.add_argument("--config", default=default_settings(), help="settings file")
    ap.add_argument("--games", help="demo PGN (default: [demo] games from the settings)")
    ap.add_argument("--limit-usd", type=float, default=5.0, help="ai: stop after spending this much (default 5)")
    ap.add_argument("--redo", action="store_true", help="ai: write every text again (after a prompt change)")
    ap.add_argument("--only", help="ai: only these games of the pack, by index from 0 (e.g. 4,7)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = config_mod.load(a.config, need_source=False)
    except config_mod.SettingsError as e:
        print(f"Settings problem: {e}", file=sys.stderr)
        sys.exit(2)
    games = Path(a.games) if a.games else Path(cfg["demo"]["games"])
    if not games.exists():
        print(f"No demo games at {games}", file=sys.stderr)
        sys.exit(2)
    if a.command == "build":
        asyncio.run(build_async(cfg, games, pack_path(games)))
    else:
        if not pack_path(games).exists():
            print(f"No analysis pack yet ({pack_path(games)}): run  python -m humanboard.demo build  first",
                  file=sys.stderr)
            sys.exit(2)
        only = {int(x) for x in a.only.split(",") if x.strip()} if a.only else None
        asyncio.run(ai_async(cfg, games, a.limit_usd, a.redo, only))


if __name__ == "__main__":
    main()
