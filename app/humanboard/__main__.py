"""HumanBoard: python -m humanboard [--config settings.toml] [--check]"""
import argparse
import asyncio
import logging
import logging.handlers
import os
import signal
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from . import config as config_mod
from . import constants as C
from .ingest import BroadcastFollower
from .analysis import Analyser
from .server import Hub, make_app
from .state import Tournament

log = logging.getLogger("humanboard")


def open_store(cfg, tournament):
    """The saved games (store.py), loaded into the tournament: (store, saver), or (None, None) in the demo."""
    if cfg["demo"]["enabled"]:
        return None, None
    from . import store as store_mod
    path = store_mod.default_path(cfg)
    if cfg.get("archive"):
        try:
            st = store_mod.Store(path, read_only=True)
        except FileNotFoundError:
            log.error("archive: no saved games at %s (see docs/install.md, \"Archive\")", path)
            sys.exit(2)
        store_mod.restore_info(tournament, st)
    else:
        st = store_mod.Store(path)
        moved = st.claim(store_mod.source_of(cfg))
        if moved:
            log.warning("the saved games belong to other broadcasts: kept as %s, starting a new file", moved)
    games = st.load()
    for g in games:
        tournament.games[g.key] = g
    log.info("saved games: %d loaded from %s", len(games), path)
    if cfg.get("archive"):
        return st, None
    saver = store_mod.Saver(st, tournament)
    saver.mark_loaded(games)
    return st, saver


async def main_async(cfg):
    tournament = Tournament(cfg)
    hub = Hub(tournament)
    analyser = Analyser(cfg, tournament, hub.publish)
    store, saver = open_store(cfg, tournament)
    if cfg["ai_coach"].get("enabled") and not cfg.get("archive"):
        from .coach import Coach
        analyser.coach = Coach(cfg)
    tasks = analyser.start()
    app = make_app(cfg, tournament, analyser, hub)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg["server"]["host"], cfg["server"]["port"])
    await site.start()
    log.info("serving on http://%s:%d%s", cfg["server"]["host"], cfg["server"]["port"],
             " (archive: nothing is computed)" if cfg.get("archive") else "")
    headers = {"User-Agent": C.USER_AGENT}
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            if cfg.get("archive"):
                pass
            elif cfg["demo"]["enabled"]:
                from .demo import DemoPlayer
                tasks.append(asyncio.create_task(DemoPlayer(cfg, tournament, analyser, hub.publish).run()))
            else:
                for g in list(tournament.games.values()):  # saved games: queue only what they still lack
                    await analyser.game_changed(g)
                for i, b in enumerate(cfg["broadcasts"]):
                    f = BroadcastFollower(cfg, i, b, tournament, analyser, hub.publish, session)
                    tasks.append(asyncio.create_task(f.run()))
            if saver is not None:
                tasks.append(asyncio.create_task(saver.run()))

            async def report():
                while True:
                    await asyncio.sleep(60)
                    log.info("status %s", analyser.status())
            tasks.append(asyncio.create_task(report()))
            await asyncio.gather(*tasks)
    finally:
        if saver is not None:
            saver.flush()
        if store is not None:
            store.close()
        try:  # end Toby and Stockfish with us
            await asyncio.wait_for(analyser.stop([t for t in tasks if not t.done()]), 5)
        except (Exception, asyncio.CancelledError):
            pass


def default_settings():
    """settings.toml next to the program."""
    return str(Path(__file__).resolve().parent.parent / config_mod.DEFAULT_SETTINGS)


def main():
    ap = argparse.ArgumentParser(description="HumanBoard: live chess broadcast with human-like analysis")
    ap.add_argument("--config", default=os.environ.get("HUMANBOARD_CONFIG") or default_settings(),
                    help="settings file (default: settings.toml next to the program)")
    ap.add_argument("--host", help="listen address (overrides the port settings; 0.0.0.0 in a container)")
    ap.add_argument("--port", type=int, help="port")
    ap.add_argument("--check", action="store_true", help="check the settings, engines and broadcasts, then exit")
    ap.add_argument("--archive", action="store_true", default=os.environ.get("HUMANBOARD_ARCHIVE") == "1",
                    help="only show the saved games of a finished tournament: no Lichess, no Toby, no Stockfish, no AI")
    ap.add_argument("--demo", action="store_true", default=os.environ.get("HUMANBOARD_DEMO") == "1",
                    help="replay the demo games, also when the settings follow broadcasts")
    a = ap.parse_args()
    try:
        cfg = config_mod.load(a.config, need_source=not a.archive)
    except config_mod.SettingsError as e:
        print(f"Settings problem: {e}", file=sys.stderr)
        sys.exit(2)
    cfg["archive"] = a.archive
    if a.archive:
        cfg["demo"]["enabled"] = False
    elif a.demo:  # the demo image: its games, whatever the settings say (they give the title, language and AI)
        cfg["demo"]["enabled"] = True
        if not Path(cfg["demo"]["games"]).exists():
            print(f"Settings problem: the demo games are missing ({cfg['demo']['games']}).", file=sys.stderr)
            sys.exit(2)
    if a.check:
        from . import check
        sys.exit(0 if check.run(cfg) else 1)
    from .check import engines
    probs = [] if a.archive else engines(cfg)
    if probs:
        for p in probs:
            print(f"Problem: {p}", file=sys.stderr)
        sys.exit(2)
    if a.host:
        cfg["server"]["host"] = a.host
    if a.port:
        cfg["server"]["port"] = a.port
    log_dir = Path(cfg["log_dir"] or Path(cfg["_path"]).parent / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(),
              logging.handlers.RotatingFileHandler(log_dir / "humanboard.log", maxBytes=20_000_000, backupCount=3)):
        h.setFormatter(fmt)
        root.addHandler(h)
    from . import hardware
    from .engines import kill_leftovers
    if not a.archive and kill_leftovers(cfg["toby"]["path"]):  # a crashed run's Toby holds memory: size again
        time.sleep(2)
        cfg["_derived"] = hardware.plan(cfg["_derived"]["device"])
    log.info("config %s; machine %s", cfg["_path"], cfg["_derived"])
    g = cfg["_derived"].get("gpu") or {}
    if g.get("memory_limited"):
        log.warning("only %d MB of the GPU's memory is free: %d Toby processes instead of %d. Close programs that "
                    "use the GPU (games, video) and restart.", g["free_mb"], cfg["_derived"]["toby_processes"],
                    C.TOBY_GPU_MAX)
    async def guarded():
        # docker compose stop sends SIGTERM: end the tasks, so the saved games are written before the exit
        main = asyncio.current_task()
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
        except (NotImplementedError, RuntimeError):
            pass
        try:
            await main_async(cfg)
        except asyncio.CancelledError:
            log.info("stopped")
            logging.shutdown()
            os._exit(0)  # the games are saved; nothing else has to wind down
        except Exception:
            log.exception("fatal error; exiting (Docker restarts the program)")
            logging.shutdown()
            os._exit(1)
    try:
        asyncio.run(guarded())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
