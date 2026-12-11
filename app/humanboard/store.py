"""Saved games: one SQLite file with every game of the tournament and its analysis (Toby's answers, "moves by rating"
graphs, AI coach texts), so that a restart computes nothing again and a finished tournament can be moved to a small
server that only shows it (python -m humanboard --archive).

One table, one row per game: the game as JSON (state.Game.to_store). Changed games are written every SAVE_S seconds
and when the program stops. The file belongs to one set of broadcasts: when the settings name other broadcasts, the
old file is renamed (kept) and a new one is started.

    python -m humanboard.store export FILE     a copy of the saved games for an archive server (safe while running)
    python -m humanboard.store info [FILE]     what the file holds
"""
import asyncio
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

from . import constants as C
from .state import Game

log = logging.getLogger("store")
VERSION = 1


def default_path(cfg):
    """HUMANBOARD_STORE, else store/humanboard.sqlite next to the settings file (in Docker a volume)."""
    return os.environ.get("HUMANBOARD_STORE") or str(Path(cfg["_path"]).parent / "store" / "humanboard.sqlite")


def source_of(cfg):
    """The broadcasts the saved games come from, as the settings name them."""
    return json.dumps([{k: v for k, v in b.items() if k in ("broadcast_id", "round_id", "group", "groups")}
                       for b in cfg["broadcasts"]], sort_keys=True)


class Store:
    def __init__(self, path, read_only=False):
        self.path = Path(path)
        self.read_only = read_only
        self.lock = threading.Lock()
        if read_only:
            if not self.path.exists():
                raise FileNotFoundError(self.path)
            # an archive's file never changes: no locks, no journal (works on a read-only mount)
            self.db = sqlite3.connect(f"file:{self.path}?immutable=1", uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = self._open()

    def _open(self):
        db = sqlite3.connect(str(self.path), check_same_thread=False)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("CREATE TABLE IF NOT EXISTS games (key TEXT PRIMARY KEY, round INTEGER NOT NULL, data TEXT NOT NULL, "
                   "saved REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        db.commit()
        return db

    def get_meta(self, k, default=None):
        try:
            row = self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        except sqlite3.OperationalError:
            return default
        return json.loads(row[0]) if row else default

    def set_meta(self, **kv):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)",
                                [(k, json.dumps(v)) for k, v in kv.items()])

    def claim(self, source):
        """Make sure the file holds the games of these broadcasts: a file of other broadcasts is renamed (kept) and a
        new one started. Returns the old file's new name, or None."""
        old = self.get_meta("source")
        if old is None or old == source:
            self.set_meta(source=source, version=VERSION)
            return None
        self.db.close()
        moved = self.path.with_name(f"{self.path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{self.path.suffix}")
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.rename(str(moved) + suffix)
        self.db = self._open()
        self.set_meta(source=source, version=VERSION)
        return moved

    def load(self):
        """Every saved game (state.Game), in no particular order."""
        out = []
        for key, data in self.db.execute("SELECT key, data FROM games"):
            try:
                out.append(Game.from_store(json.loads(data)))
            except Exception:
                log.exception("saved game %s cannot be read: skipped", key)
        return out

    def write(self, rows):
        """rows: [(key, round, json)] written in one transaction."""
        now = time.time()
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO games (key, round, data, saved) VALUES (?, ?, ?, ?)",
                                [(k, r, d, now) for k, r, d in rows])

    def export(self, dest):
        """A consistent copy of the file (SQLite's backup), as one self-contained file."""
        dest = Path(dest)
        if dest.exists():
            dest.unlink()
        out = sqlite3.connect(str(dest))
        with self.lock:
            self.db.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
        out.commit()
        out.close()

    def close(self):
        self.db.close()


class Saver:
    """Writes the games that changed since their last save, every SAVE_S seconds and when the program stops, with
    the rounds and broadcasts as the page shows them (an archive server has no Lichess to ask)."""

    def __init__(self, store, tournament):
        self.store, self.t = store, tournament
        self.saved = {}   # key -> Game.version() written
        self.info = None  # rounds and broadcasts written

    def mark_loaded(self, games):
        for g in games:
            self.saved[g.key] = g.version()

    def _collect(self):
        rows, vers = [], {}
        for g in list(self.t.games.values()):
            v = g.version()
            if self.saved.get(g.key) != v:
                rows.append((g.key, g.round, json.dumps(g.to_store(), separators=(",", ":"))))
                vers[g.key] = v
        info = {"rounds": self.t.round_list(), "broadcasts": list(self.t.broadcasts.values())}
        return rows, vers, (info if info != self.info else None)

    def _done(self, vers, info):
        self.saved.update(vers)
        if info is not None:
            self.info = info

    async def run(self):
        while True:
            await asyncio.sleep(C.SAVE_S)
            try:
                rows, vers, info = self._collect()
                if rows:
                    await asyncio.to_thread(self.store.write, rows)
                if info is not None:
                    await asyncio.to_thread(self.store.set_meta, info=info)
                self._done(vers, info)
            except Exception:
                log.exception("saving the games failed; trying again")

    def flush(self):
        """Write everything not saved yet (at the end, from the main thread)."""
        rows, vers, info = self._collect()
        if rows:
            self.store.write(rows)
        if info is not None:
            self.store.set_meta(info=info)
        self._done(vers, info)
        log.info("saved %d game(s) on exit", len(rows))


def restore_info(tournament, store):
    """The rounds and broadcasts the page showed when the file was last written (archive server)."""
    info = store.get_meta("info") or {}
    for i, b in enumerate(info.get("broadcasts") or []):
        tournament.broadcasts[i] = b
    if info.get("rounds"):
        tournament.rounds[0] = [dict(r, id=None) for r in info["rounds"]]


def main():
    import argparse
    from . import config as config_mod
    from .__main__ import default_settings
    ap = argparse.ArgumentParser(description="HumanBoard saved games")
    ap.add_argument("command", choices=["export", "info"])
    ap.add_argument("file", nargs="?", help="export: the copy to write; info: the file to read (default: the saved games)")
    ap.add_argument("--config", default=os.environ.get("HUMANBOARD_CONFIG") or default_settings())
    a = ap.parse_args()
    try:
        cfg = config_mod.load(a.config, need_source=False)
    except config_mod.SettingsError as e:
        sys.exit(f"Settings problem: {e}")
    src = default_path(cfg)
    if a.command == "export":
        if not a.file:
            sys.exit("Name the copy to write, e.g. python -m humanboard.store export /app/store/archive.sqlite")
        if not Path(src).exists():
            sys.exit(f"No saved games at {src}")
        Store(src).export(a.file)
        print(f"Copied {src} to {a.file}")
    else:
        s = Store(a.file or src, read_only=True)
        n = s.db.execute("SELECT round, COUNT(*) FROM games GROUP BY round ORDER BY round").fetchall()
        print(f"{s.path}: " + (", ".join(f"round {r}: {c} games" for r, c in n) or "no games"))


if __name__ == "__main__":
    main()
