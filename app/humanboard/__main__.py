"""HumanBoard: python -m humanboard [--config settings.toml] [--check]"""
import argparse
import asyncio
import logging
import logging.handlers
import os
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


async def main_async(cfg):
    tournament = Tournament(cfg)
    hub = Hub(tournament)
    analyser = Analyser(cfg, tournament, hub.publish)
    if cfg["ai_coach"].get("enabled"):
        from .coach import Coach
        analyser.coach = Coach(cfg)
    tasks = analyser.start()
    app = make_app(cfg, tournament, analyser, hub)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg["server"]["host"], cfg["server"]["port"])
    await site.start()
    log.info("serving on http://%s:%d", cfg["server"]["host"], cfg["server"]["port"])
    headers = {"User-Agent": C.USER_AGENT}
    async with aiohttp.ClientSession(headers=headers) as session:
        if cfg["demo"]["enabled"]:
            from .demo import DemoPlayer
            tasks.append(asyncio.create_task(DemoPlayer(cfg, tournament, analyser, hub.publish).run()))
        else:
            for i, b in enumerate(cfg["broadcasts"]):
                f = BroadcastFollower(cfg, i, b, tournament, analyser, hub.publish, session)
                tasks.append(asyncio.create_task(f.run()))

        async def report():
            while True:
                await asyncio.sleep(60)
                log.info("status %s", analyser.status())
        tasks.append(asyncio.create_task(report()))
        await asyncio.gather(*tasks)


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
    a = ap.parse_args()
    try:
        cfg = config_mod.load(a.config)
    except config_mod.SettingsError as e:
        print(f"Settings problem: {e}", file=sys.stderr)
        sys.exit(2)
    if a.check:
        from . import check
        sys.exit(0 if check.run(cfg) else 1)
    from .check import engines
    probs = engines(cfg)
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
    if kill_leftovers(cfg["toby"]["path"]):  # a crashed run's Toby processes hold memory: size the machine again
        time.sleep(2)
        cfg["_derived"] = hardware.plan(cfg["_derived"]["device"])
    log.info("config %s; machine %s", cfg["_path"], cfg["_derived"])
    g = cfg["_derived"].get("gpu") or {}
    if g.get("memory_limited"):
        log.warning("only %d MB of the GPU's memory is free: %d Toby processes instead of %d. Close programs that "
                    "use the GPU (games, video) and restart.", g["free_mb"], cfg["_derived"]["toby_processes"],
                    C.TOBY_GPU_MAX)
    async def guarded():
        try:
            await main_async(cfg)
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
