"""Demo mode: finished games replayed in a loop, with their analysis computed in advance.

A demo needs no Lichess broadcast and almost no CPU, so it runs on the smallest server and works right after
installation. Two files (settings [demo] games, default demo/nzc2026.pgn):
  * <name>.pgn          the games: clean PGN with clocks and a Group tag per game (Round "4.2" gives board 2);
  * <name>.pack.json.gz their analysis (Stockfish, Toby, ↑, refutations, "moves by rating" graphs), made once with
                        python -m humanboard.demo build  (on a strong machine, ~20 min for 8 games).
Without the pack the demo still runs and the server analyses the positions itself (slowly on a small server).

The replay: every game is played again, a move every (time the player really took × speed) seconds, between min_s
and max_s; the games start at different points, so some are in the opening and some in the endgame. A finished game
stays on its final position for final_s seconds and starts again. A new position's results appear after short random
delays (Stockfish, then Toby; the AI coach text when asked for), so the demo looks like a live server. Each position's analysis is the same dict on every
loop, so AI coach texts written on a viewer's request are kept and paid for only once. Viewers' own lines, the AI
coach and the move explanations work as in a tournament (computed on request, AI within its daily limit).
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

from .ingest import game_event
from .state import Tournament, parse_pgn_game

log = logging.getLogger("demo")
PACK_VERSION = 1


def pack_path(games_path):
    p = Path(games_path)
    return p.with_name(p.stem + ".pack.json.gz")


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
        self.result = self.headers.get("Result", "*")
        self.store = {int(p): a for p, a in (analysis or {}).items()}  # ply -> analysis dict
        self.cur = None   # the ply shown now
        self.got = 2      # stages of its analysis that have "arrived" (0 none, 1 Stockfish, 2 also Toby)
        self.task = None  # the delayed arrival
        self.wait = 0.0   # seconds until the next move is shown

    def stored(self, ply):
        a = self.store.get(ply)
        return bool(a and a.get("fen") == self.fens[ply] and a.get("sf") and (a.get("toby") or {}).get("final", True))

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

    def __init__(self, cfg, tournament, pipeline, publish):
        self.cfg, self.t, self.pipeline, self.publish = cfg, tournament, pipeline, publish
        self.dcfg = cfg["demo"]
        games, pack = load(cfg)
        by_pgn = {}
        if pack:
            for pg in pack["games"]:
                by_pgn[pg["pgn"].strip()] = pg.get("analysis")
            # positions computed in advance are reused by everything that searches them again (explanations,
            # viewers' lines that reach a game position, "moves by rating")
            for a in (a for pg in pack["games"] for a in (pg.get("analysis") or {}).values()):
                if a.get("sf"):
                    pipeline.sf_cache[a["fen"]] = a["sf"]
                ref = (a.get("toby") or {}).get("refute")
                if ref and ref.get("sf"):
                    pipeline.sf_cache[ref["fen"]] = ref["sf"]
            pipeline.curves_fixed.update(pack.get("curves") or {})
        else:
            log.warning("no analysis pack next to %s: the server analyses the demo games itself "
                        "(make one with python -m humanboard.demo build)", self.dcfg["games"])
        self.games = [ReplayGame(g, text, by_pgn.get(text.strip())) for g, text in games]
        missing = sum(1 for g in self.games if not g.store)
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
        d = self.dcfg
        s = rg.spent(i, game.base, game.inc)
        s = 30.0 if s is None else s
        wait = min(d["max_s"], max(d["min_s"], s * d["speed"]))
        return wait, (s / wait if s > 0 else 1.0 / d["speed"])

    async def show(self, rg, ply):
        """Put game rg at ply (forward, or back to the start for a new loop) and tell the viewers. The new
        position's analysis from the pack arrives after short delays, as it would on a live server."""
        res = self.t.upsert(0, {"group": rg.group}, rg.text(ply))
        if res is None:
            return None
        g, frm, changed = res
        if rg.task:
            rg.task.cancel()
            rg.task = None
        self.pipeline.held.pop(g.key, None)
        prev, rg.cur = rg.cur, ply
        # positions analysed live (no pack) join the store, then the game gets the store's analysis before ply
        for p, a in g.analysis.items():
            if p not in rg.store and a.get("fen") == rg.fens[p] and a.get("sf") and (a.get("toby") or {}).get("final", True):
                rg.store[p] = a
        g.analysis = {p: rg.store[p] for p in range(ply) if rg.stored(p)}
        g.move_at = time.time() if g.result == "*" else None
        rg.wait, g.clock_rate = self.delay(rg, g, ply) if ply < rg.length else (self.dcfg["final_s"], 1.0)
        g.aver += 1
        await self.publish("game", game_event(g, frm))
        if prev is not None and prev < ply and rg.got < 2 and prev in g.analysis:
            await self.tell(g, prev, g.analysis[prev], ("sf", "toby")[rg.got:])  # it came before the next move
        if rg.stored(ply):
            rg.got = 0
            self.pipeline.held[g.key] = ply  # a viewer opening it now does not send it to the engines
            rg.task = asyncio.create_task(self.arrive(rg, g, ply, rg.store[ply]))
        else:
            rg.got = 2
            await self.pipeline.position_added(g, ply, live=g.result == "*", head=g.result != "*")
        return g

    async def tell(self, g, ply, a, stages):
        for stage in stages:
            if a.get(stage):
                await self.publish("analysis", {"key": g.key, "ply": ply, "fen": a["fen"], "stage": stage,
                                                 "data": a[stage]})

    async def arrive(self, rg, g, ply, a):
        """Stockfish's result after sf_delay seconds, Toby's toby_delay seconds later (random within the ranges)."""
        try:
            await asyncio.sleep(random.uniform(*self.dcfg["sf_delay"]))
            g.analysis[ply] = {"fen": a["fen"], "sf": a["sf"]}
            rg.got = 1
            await self.tell(g, ply, a, ("sf",))
            await asyncio.sleep(random.uniform(*self.dcfg["toby_delay"]))
            g.analysis[ply] = a
            rg.got = 2
            await self.tell(g, ply, a, ("toby",))
        finally:
            if self.pipeline.held.get(g.key) == ply:
                self.pipeline.held.pop(g.key, None)

    async def play(self, k):
        rg = self.games[k]
        n = len(self.games)
        ply = int(rg.length * k / max(1, n)) if self.dcfg.get("stagger", True) else 0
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

class _NoLLM:
    """Stands in for the AI module while building: the pipeline then also searches the refutations of tempting
    moves (the AI coach uses them), but no text is written."""

    def status(self):
        return None


async def build_async(cfg, games_path, out_path):
    from .pipeline import Pipeline

    async def publish(event, data):
        pass

    cfg = dict(cfg, backfill=False, llm=dict(cfg["llm"], auto=False), stockfish=dict(cfg["stockfish"], facts="eager"))
    t = Tournament(cfg)
    from .hardware import size
    await size(cfg)
    p = Pipeline(cfg, t, publish)
    p.llm = _NoLLM()
    done = {}

    def signal(g, ply):  # a position's analysis is complete (Pipeline._maybe_done)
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
            g, _, _ = t.upsert(0, {"group": group}, rg.text(ply))
            g.move_at = None  # Toby gets the clocks of the position exactly (no thinking time running)
            counter["n"] += 1
            if chess.Board(g.fens[ply]).is_game_over(claim_draw=False):
                continue
            ev = done[(g.key, ply)] = asyncio.Event()
            await p.position_added(g, ply, live=True)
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
    jobs = []
    for rg, g in results:
        for ply in range(rg.length + 1):
            if not chess.Board(rg.fens[ply]).is_game_over(claim_draw=False):
                jobs.append(curve(rg.moves[:ply], rg.fens[ply]))
    await asyncio.gather(*jobs)
    await p.stop(workers)
    pack = {"version": PACK_VERSION, "label": cfg["demo"].get("label") or "", "made": time.strftime("%Y-%m-%d"),
            "games": [], "curves": curves}
    for (group, text), (rg, g) in zip(games, results):
        an = {}
        for ply, a in sorted(g.analysis.items()):
            if a.get("fen") == rg.fens[ply] and a.get("sf") and (a.get("toby") or {}).get("final", True):
                an[str(ply)] = {k: v for k, v in a.items() if not k.startswith("llm") and k != "explain"}
        pack["games"].append({"group": group, "pgn": text.strip(), "analysis": an})
    with gzip.open(out_path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(pack, f, separators=(",", ":"))
    log.info("wrote %s (%d games, %d positions, %d graphs, %.1f MB) in %.0f s", out_path, len(pack["games"]),
             sum(len(x["analysis"]) for x in pack["games"]), len(curves), Path(out_path).stat().st_size / 1e6,
             time.time() - t0)


def tappable(a, ply, fcfg):
    """The moves a viewer can tap on the board in this position (as app.js boardShapes / engineMoves draw them):
    Toby's likeliest moves (p >= arrow_min_p, at most arrows) and the ! and !! moves, the engine's best move and
    those within engine_close_wp of it (at most engine_max, likeliest for humans first)."""
    from .features import PRAISE
    t, sf = a.get("toby") or {"moves": []}, a.get("sf") or {}
    out = [m["uci"] for m in t["moves"] if m["p"] >= fcfg["arrow_min_p"]][: fcfg["arrows"]]
    out += [m["uci"] for m in t["moves"] if m.get("mark") in PRAISE and m["uci"] not in out]
    lines = sf.get("lines") or ([{"uci": sf["best"], "wp": sf.get("wp")}] if sf.get("best") else [])
    if lines:
        white = ply % 2 == 0
        mv = lambda l: 0.5 if l.get("wp") is None else (l["wp"] if white else 1 - l["wp"])
        tp = lambda u: next((m["p"] for m in t["moves"] if m["uci"] == u), 0.0)
        close = sorted((l for l in lines[1:] if mv(lines[0]) - mv(l) <= fcfg["engine_close_wp"]), key=lambda l: -tp(l["uci"]))
        for l in ([lines[0]] + close)[: fcfg["engine_max"]]:
            if l["uci"] not in out:
                out.append(l["uci"])
    return out


async def add_threats(cfg, pack, engines=4):
    """The threat search (coachfacts.threat_search, as the pipeline does for a live position) of every pack
    position that has none yet, so the AI coach texts of an older pack get the THREAT facts too."""
    from .coachfacts import threat_search
    from .engines import Stockfish
    todo = [a for pg in pack["games"] for a in pg["analysis"].values() if "threat" not in a and a.get("fen")]
    if not todo:
        return
    log.info("threat searches for %d positions", len(todo))
    t0 = time.time()

    async def run(idx, items):
        sf = Stockfish(cfg, idx)
        try:
            for a in items:
                try:
                    a["threat"] = await threat_search(sf, a["fen"], cfg["stockfish"]["threat_nodes"])
                except Exception as e:
                    log.warning("threat search failed (%s)", e)
        finally:
            await sf.close()
    await asyncio.gather(*(run(i, todo[i::engines]) for i in range(engines)))
    log.info("threat searches done in %.0f s", time.time() - t0)


async def ai_async(cfg, games_path, limit_usd, explanations, redo=False):
    """Write the AI coach texts of every demo position (and with explanations also the texts of a tap on the bar and
    on each arrow) in every interface language into the pack, so the demo never pays for them. Resumable: texts
    already in the pack are kept (redo: written again); the pack is saved every 100 calls. Stops at limit_usd."""
    from .llm import Describer, stage
    from .pipeline import Pipeline

    async def publish(event, data):
        pass
    pp = pack_path(games_path)
    with gzip.open(pp, "rt", encoding="utf-8") as f:
        pack = json.load(f)
    cfg = dict(cfg, llm=dict(cfg["llm"], enabled=True, daily_cap_usd=limit_usd, explain_daily_cap_usd=limit_usd))
    t = Tournament(cfg)
    p = Pipeline(cfg, t, publish)
    for a in (a for pg in pack["games"] for a in pg["analysis"].values()):
        p.sf_cache[a["fen"]] = a["sf"]
    llm = Describer(cfg, t, publish)
    if not llm.key:
        sys.exit("No API key for the AI coach (app/secrets.env).")
    workers = [asyncio.create_task(p.sf_worker(i)) for i in range(cfg["_derived"]["stockfish_instances"])] \
        if explanations else []
    langs = ["en"] + [l for l in cfg["_langs"] if l != "en"]
    spent = lambda: llm.today_spent() + llm.explain_spent()
    sem, state = asyncio.Semaphore(6), {"n": 0, "stop": False}
    t0 = time.time()

    def save():
        with gzip.open(pp, "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump(pack, f, separators=(",", ":"))

    async def one(g, ply, a, uci=None):
        """One call writes the text in every language: the coach text (uci None) or a tap explanation."""
        async with sem:
            if state["stop"]:
                return
            if spent() >= limit_usd:
                state["stop"] = True
                log.warning("limit of $%.2f reached; stopping (run again to continue)", limit_usd)
                return
            if uci is None:
                out = await llm.describe(g, ply, [], a)
                for lang, res in out.items():
                    if res.get("source") == "llm":
                        a[stage(lang)] = res
            else:
                sf_after = None
                if uci != "position":
                    sf_after = await p.sf_after(g.moves[:ply] + [uci])
                try:
                    res = await llm.explain(g, ply, [], a, None if uci == "position" else uci, sf_after)
                except Exception as e:
                    log.warning("explanation failed: %s", e)
                    return
                if not res:
                    return
                for lang, text in res[0].items():
                    a.setdefault("explain", {})[uci if lang == "en" else f"{uci}|{lang}"] = text
            state["n"] += 1
            if state["n"] % 100 == 0:
                save()
                log.info("%d calls, $%.2f, %.0f s", state["n"], spent(), time.time() - t0)

    await add_threats(cfg, pack)
    jobs = []
    for pg in pack["games"]:
        rg = ReplayGame(pg["group"], pg["pgn"], pg["analysis"])
        g, _, _ = t.upsert(0, {"group": pg["group"]}, rg.text(rg.length))
        g.move_at = None
        g.analysis = rg.store  # the same dicts as in the pack: texts land in the pack
        for ply, a in sorted(rg.store.items()):
            # redo overwrites a text only when the new one is written, so a run stopped by the limit keeps the rest
            if redo or any(not a.get(stage(lang)) for lang in langs):
                jobs.append(one(g, ply, a))
            if explanations:
                have = {} if redo else (a.get("explain") or {})
                for uci in ["position"] + tappable(a, ply, cfg["features"]):
                    if any((uci if lang == "en" else f"{uci}|{lang}") not in have for lang in langs):
                        jobs.append(one(g, ply, a, uci))
    log.info("%d calls to make (each writes %s)", len(jobs), ", ".join(langs))
    await asyncio.gather(*jobs)
    await p.stop(workers)
    if llm._session is not None:
        await llm._session.close()
    save()
    log.info("done: %d calls, $%.2f, %.0f s; pack %s (%.1f MB)", state["n"], spent(), time.time() - t0, pp,
             pp.stat().st_size / 1e6)


def main():
    from . import config as config_mod
    from .__main__ import default_settings
    ap = argparse.ArgumentParser(description="HumanBoard demo: build the analysis pack of the demo games (build), "
                                             "then add the AI coach texts to it (ai)")
    ap.add_argument("command", choices=["build", "ai"])
    ap.add_argument("--config", default=default_settings(), help="settings file (engines and their settings)")
    ap.add_argument("--games", help="demo PGN (default: [demo] games from the settings)")
    ap.add_argument("--limit-usd", type=float, default=10.0, help="ai: stop after spending this much (default 10)")
    ap.add_argument("--explanations", action="store_true",
                    help="ai: also the texts of a tap on the bar and on every arrow (several times the cost)")
    ap.add_argument("--redo", action="store_true", help="ai: write every text again (after a prompt change)")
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
        asyncio.run(ai_async(cfg, games, a.limit_usd, a.explanations, a.redo))


if __name__ == "__main__":
    main()
