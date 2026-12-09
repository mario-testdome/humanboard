"""Engine wrappers: single-thread Stockfish (via python-chess) and unmodified Toby 2 (own async UCI loop).

Toby is used as shipped (AGPL): "Toby (c) Yosha Iglesias, toby.tribychess.org". We only talk UCI to it.
"""
import asyncio
import logging
import math
import os
import time

import chess
import chess.engine

log = logging.getLogger("engines")


def cp_to_wp(cp):
    """White win probability from centipawns (Lichess formula)."""
    return 1 / (1 + math.exp(-0.00368208 * cp))


class Stockfish:
    def __init__(self, cfg, idx):
        self.cfg, self.idx = cfg["stockfish"], idx
        self.engine = self.transport = None

    @property
    def pid(self):
        return self.transport.get_pid() if self.transport else None

    async def start(self):
        self.transport, self.engine = await chess.engine.popen_uci(self.cfg["path"])
        await self.engine.configure({"Threads": 1, "Hash": self.cfg["hash_mb"]})

    async def analyse(self, moves, root=None, nodes=None, fen=None, multipv=None):
        """root: search only these moves (uci), one line each (checking given candidate moves). fen: search this
        position instead of the one after moves (the threat search: the side to move passing); multipv: lines."""
        if self.engine is None:
            await self.start()
        board = chess.Board(fen) if fen else chess.Board()
        for u in ([] if fen else moves):
            board.push_uci(u)
        t0 = time.time()
        # a fixed number of nodes on one thread from an empty hash (game=object() sends ucinewgame): the same position
        # always gets the same result, whatever ran before; movetime_ms is only a safety cap
        limit = chess.engine.Limit(nodes=nodes or self.cfg["nodes"], time=self.cfg["movetime_ms"] / 1000)
        multipv = len(root) if root else int(multipv or self.cfg.get("multipv", 1))
        root_moves = [chess.Move.from_uci(u) for u in root] if root else None
        try:
            infos = await asyncio.wait_for(self.engine.analyse(board, limit, multipv=multipv, root_moves=root_moves,
                                                               game=object()), timeout=30)
        except Exception:
            log.exception("stockfish %d failed; restarting", self.idx)
            await self.close()
            raise
        ms = (time.time() - t0) * 1000
        if isinstance(infos, dict):
            infos = [infos]
        lines = []
        for info in infos:  # best line first
            pv = info.get("pv") or []
            if not pv or "score" not in info:
                continue
            score = info["score"].white()
            cp = score.score() if not score.is_mate() else None
            mate = score.mate() if score.is_mate() else None
            wp = (1.0 if mate > 0 else 0.0) if mate is not None else cp_to_wp(cp)
            sans, b = [], board.copy()
            for mv in pv[:10]:
                sans.append(b.san(mv))
                b.push(mv)
            lines.append({"uci": pv[0].uci(), "san": sans[0], "cp": cp, "mate": mate, "wp": round(wp, 4),
                          "pv": sans, "pvUci": [m.uci() for m in pv[:10]]})
        top = lines[0] if lines else {"cp": 0, "mate": None, "wp": 0.5, "uci": None, "san": None, "pv": [], "pvUci": []}
        return {
            "cp": top["cp"], "mate": top["mate"], "wp": top["wp"], "best": top["uci"], "bestSan": top["san"],
            "pv": top["pv"], "pvUci": top["pvUci"], "lines": lines,
            "depth": infos[0].get("depth") if infos else None, "nodes": infos[0].get("nodes") if infos else None,
            "ms": round(ms),
        }

    async def close(self):
        if self.engine:
            try:
                await asyncio.wait_for(self.engine.quit(), 5)
            except Exception:
                pass
        self.engine = self.transport = None


class TobyError(Exception):
    pass


class Toby:
    """One unmodified Toby 2 process. analyse() runs a clocked `go infinite` (unlike `go movetime` under a game clock,
    its 'final 1' block includes each move's W/D/L). With the Deepening option (on) Toby then evaluates the positions
    after its likeliest moves and its best move and sends a second, updated final block; analyse() waits for it at
    most deep_wait seconds and otherwise keeps the first one."""

    def __init__(self, cfg, idx):
        self.cfg, self.idx = cfg, idx
        self.tcfg = cfg["toby"]
        self.dev = (cfg.get("_derived") or {}).get("device", "cpu")
        self.threads = (cfg.get("_derived") or {}).get("toby_threads") or self.tcfg.get("threads") or 3
        self.proc = None
        self.opts = None
        self.version = None

    async def _send(self, s):
        self.proc.stdin.write((s + "\n").encode())
        await self.proc.stdin.drain()

    async def _line(self, timeout):
        raw = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
        if not raw:
            raise TobyError("toby exited")
        return raw.decode(errors="replace").rstrip("\n")

    async def _until(self, token, timeout):
        deadline = time.time() + timeout
        while True:
            line = await self._line(max(0.1, deadline - time.time()))
            if line.startswith(token):
                return line

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    async def start(self):
        th = str(self.threads)
        env = dict(os.environ, OMP_NUM_THREADS=th, MKL_NUM_THREADS=th)
        path = self.tcfg["path"]
        self.proc = await asyncio.create_subprocess_exec(
            path, cwd=os.path.dirname(path), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env, limit=1 << 20)
        await self._send("uci")
        deadline = time.time() + 60
        while True:
            line = await self._line(max(0.1, deadline - time.time()))
            if line.startswith("info string toby version"):
                self.version = line.split()[-1]
            if line.startswith("uciok"):
                break
        opts = {
            "Display": "Full", "Rating Source": "FIDE", "Time Control": "Classical", "Toby 2 Product": "Standard",
            "MultiPV": "500", "UCI_ShowWDL": "true", "Move Evaluations": "Toby 2", "Position Evaluation": "Toby 2",
            "Network Threads": th, "Provisional Lines": "false", "Deepening": "true",
            "Network Device": "GPU" if self.dev == "gpu" else "CPU",
        }
        for k, v in opts.items():
            await self._send(f"setoption name {k} value {v}")
        await self._send("isready")
        await self._until("readyok", 120)
        self.opts = None
        log.info("toby %d ready (version %s, %s)", self.idx, self.version, self.dev)

    async def analyse(self, game_key, moves, white, black, base, inc, wtime_s, btime_s, deep_wait=0.0, on_first=None):
        """Toby's answer for the position after moves: parse_block of its final block, with "deep" (the deepened
        block was used), "ms" (time to the answer) and "ms_first" (time to the first block). deep_wait: seconds to
        wait for the deepened block after the first (0: take the first). on_first: awaited with the first block's
        parse_block as soon as it is there (the pipeline shows its arrows and starts the checks meanwhile)."""
        if self.proc is None or self.proc.returncode is not None:
            await self.start()
        try:
            return await asyncio.wait_for(
                self._analyse(game_key, moves, white, black, base, inc, wtime_s, btime_s, deep_wait, on_first),
                self.tcfg["timeout_s"])
        except Exception as e:
            log.warning("toby %d failed (%s); restarting", self.idx, e)
            await self.kill()
            raise TobyError(str(e))

    async def _analyse(self, game_key, moves, white, black, base, inc, wtime_s, btime_s, deep_wait, on_first):
        want = (game_key, int(white), int(black), int(base), int(inc))
        if want != self.opts:
            await self._send(f"setoption name Base Time value {int(base)}")
            await self._send(f"setoption name Increment value {int(inc)}")
            await self._send(f"setoption name White Rating value {int(white)}")
            await self._send(f"setoption name Black Rating value {int(black)}")
            if self.opts is None or self.opts[0] != game_key:
                await self._send("ucinewgame")
            await self._send("isready")
            await self._until("readyok", 30)
            self.opts = want
        t0 = time.time()
        await self._send("position startpos" + (" moves " + " ".join(moves) if moves else ""))
        inc_ms = int(inc * 1000)
        await self._send(f"go infinite wtime {int(wtime_s * 1000)} btime {int(btime_s * 1000)} "
                         f"winc {inc_ms} binc {inc_ms}")
        first = deep = cur = None
        t_first, deadline, stopped = None, None, False
        try:
            while True:
                line = await self._line(60 if deadline is None else max(0.01, deadline - time.time()))
                if line.startswith("bestmove"):
                    stopped = True
                    break
                if line.startswith("info string toby begin stage") and " final 1" in line:
                    cur = []
                    continue
                if cur is None:
                    continue
                if not line.startswith("info string toby end stage"):
                    cur.append(line)
                    continue
                block, cur = parse_block(cur), None
                if first is None:
                    first, t_first = block, time.time()
                    if deep_wait <= 0:
                        break
                    deadline = t_first + deep_wait
                    if on_first is not None:
                        await on_first(dict(first, ms=round((t_first - t0) * 1000)))
                else:
                    deep = block
                    break
        except asyncio.TimeoutError:
            if first is None:
                raise
        if not stopped:
            await self._send("stop")
            await self._until("bestmove", 30)
        if first is None:
            raise TobyError("no final block")
        res = deep or first
        res["deep"] = deep is not None
        res["ms_first"] = round((t_first - t0) * 1000)
        res["ms"] = round((time.time() - t0) * 1000)
        return res
    async def curve(self, moves, elos, n=10):
        """Move distributions for a list of ratings in the position after moves (`toby level ... dist <elo>`,
        Toby's own command, ~0.2 s per rating): from the network and the move values only, without clocks or
        the opponent, so different ratings compare like with like. Used for the graph 'moves by rating' and for
        the AI coach's comparison with a stronger player."""
        if self.proc is None or self.proc.returncode is not None:
            await self.start()
        board = chess.Board()
        for u in moves:
            board.push_uci(u)
        top = next(iter(board.legal_moves)).uci()
        try:
            await self._send("position startpos" + (" moves " + " ".join(moves) if moves else ""))
            return [await asyncio.wait_for(self._dist(board, top, elo, n=n), 20) for elo in elos]
        except Exception as e:
            log.warning("toby %d curve failed (%s); restarting", self.idx, e)
            await self.kill()
            raise TobyError(str(e))

    async def _dist(self, board, top, elo, n=8):
        """Top n moves {uci, san, p} of players rated elo in the current position (set by `position`)."""
        await self._send(f"toby level move {top} dist {elo}")
        out = []
        while True:
            line = await self._line(30)
            if line.startswith("info string toby dist "):
                f = line.split()[5:]
                for i in range(0, min(len(f) - 1, 2 * n), 2):
                    mv = chess.Move.from_uci(f[i])
                    out.append({"uci": f[i], "san": board.san(mv) if mv in board.legal_moves else f[i],
                                "p": round(float(f[i + 1]), 4)})
            elif line.startswith("info string toby level end") or line.startswith("info string toby level error"):
                if line.startswith("info string toby level error"):
                    await self._until("info string toby level end", 10)
                return out

    async def kill(self):
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
                await asyncio.wait_for(self.proc.wait(), 5)
            except Exception:
                pass
        self.proc = None
        self.opts = None


def parse_block(block):
    moves, pos_wdl, others = [], None, 0.0
    for line in block:
        f = line.split()
        if line.startswith("info string toby move "):
            d = {"uci": f[4]}
            i = 5
            while i < len(f):
                k = f[i]
                if k == "wdl":
                    d["wdl"] = None if f[i + 1] == "-" else [int(x) for x in f[i + 1:i + 4]]
                    i += 4
                    continue
                if k in ("san", "prob", "maia", "es") and i + 1 < len(f):
                    d[k] = f[i + 1]
                i += 2
            moves.append({"uci": d["uci"], "san": d.get("san"), "p": float(d.get("prob", 0)),
                          "maia": None if d.get("maia") in (None, "-") else float(d["maia"]),
                          "wdl": d.get("wdl"), "es": None if d.get("es") in (None, "-") else float(d["es"])})
        elif line.startswith("info string toby position wdl"):
            pos_wdl = [int(f[5]), int(f[6]), int(f[7])]
        elif line.startswith("info string toby others"):
            others = float(f[4])
    if pos_wdl is None:
        raise TobyError("no position wdl")
    return {"moves": moves, "pos_wdl": pos_wdl, "others": others}
