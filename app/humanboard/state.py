"""In-memory tournament state: games, positions (full FEN per ply) and analysis results."""
import io
import logging
import re
import time

import chess
import chess.pgn

log = logging.getLogger("state")


def effective_ratings(white_raw, black_raw, cfg_rating, group=None):
    """Rating fed to Toby: the FIDE rating from the PGN; an unrated player gets a fixed rating (config
    rating.unrated, or rating.unrated_by_group for the game's group)."""
    fixed = (cfg_rating.get("unrated_by_group") or {}).get(group, cfg_rating["unrated"])
    return white_raw or fixed, black_raw or fixed


def _int(s):
    try:
        v = int(s)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def parse_tc(tc: str, default):
    """PGN TimeControl -> (base s, increment s). Several periods ("40/5400+30:1800+30"): the first one, since
    Toby takes a single base and increment (the real clocks come from %clk anyway). Minutes are accepted
    for small values ("90+30")."""
    first = (tc or "").split(":")[0]
    m = re.match(r"^(?:\d+/)?(\d+)(?:\+(\d+))?$", first)
    if m:
        base = int(m.group(1))
        return (base * 60 if base < 1000 else base), int(m.group(2) or 0)
    return default["base"], default["increment"]


class Game:
    def __init__(self, key, group, board, lichess_id):
        self.key, self.group, self.board, self.lichess_id = key, group, board, lichess_id
        self.white = {}
        self.black = {}
        self.result = "*"
        self.base, self.inc = 5400, 30
        self.moves = []      # uci
        self.sans = []
        self.clocks = []     # seconds on the mover's clock after each ply (None if unknown)
        self.fens = [chess.STARTING_FEN]  # fens[p] = full FEN before ply p (after p half-moves)
        self.analysis = {}   # ply -> {"fen": ..., "sf": ..., "toby": ..., "llm": ...}
        self.rev = 0         # bumped on every change of moves / meta
        self.aver = 0        # bumped on every published analysis result (cache key of the full game JSON)
        self.move_at = None  # server time the last move arrived live (None: loaded in bulk, unknown)
        self.clock_rate = 1.0  # game seconds per real second of the running clock (faster in the demo)
        self.url = None      # the game on Lichess

    @property
    def ply(self):
        return len(self.moves)

    def is_current(self, ply, fen):
        return ply == self.ply and self.fens[ply] == fen

    def fen_at(self, ply):
        return self.fens[ply] if 0 <= ply < len(self.fens) else None

    def clocks_before(self, ply):
        """(white_s, black_s) before ply, from the last %clk of each side; base time if none yet."""
        w = b = float(self.base)
        for p in range(min(ply, len(self.clocks))):
            c = self.clocks[p]
            if c is None:
                continue
            if p % 2 == 0:
                w = c
            else:
                b = c
        return w, b

    def ratings(self):
        return self.white.get("elo_eff"), self.black.get("elo_eff")

    def meta(self):
        w, b = self.clocks_before(self.ply)
        return {
            "key": self.key, "group": self.group, "board": self.board, "lichessId": self.lichess_id,
            "white": self.white, "black": self.black, "result": self.result, "ply": self.ply,
            "fen": self.fens[-1], "lastMove": self.moves[-1] if self.moves else None,
            "clock": [w, b], "tc": [self.base, self.inc], "rev": self.rev, "moveAt": self.move_at, "url": self.url,
            "clockRate": round(self.clock_rate, 3),
        }

    def summary(self):
        """Overview row: meta plus latest engine eval and practical chances."""
        d = self.meta()
        d["eval"] = None
        d["chances"] = None
        for p in range(self.ply, -1, -1):
            a = self.analysis.get(p)
            if not a:
                continue
            if d["eval"] is None and a.get("sf"):
                d["eval"] = {"ply": p, "wp": a["sf"]["wp"], "cp": a["sf"]["cp"], "mate": a["sf"]["mate"]}
            if d["chances"] is None and a.get("toby"):
                d["chances"] = {"ply": p, "wdl": a["toby"]["wdl"]}
            if d["eval"] is not None and d["chances"] is not None:
                break
        return d

    def full(self):
        d = self.meta()
        d["moves"] = [{"uci": u, "san": s, "clk": c} for u, s, c in zip(self.moves, self.sans, self.clocks)]
        d["fens"] = self.fens
        d["analysis"] = {str(p): a for p, a in self.analysis.items()}
        return d


def parse_pgn_game(text):
    """Parse one PGN game; returns (headers, uci moves, sans, clocks, fens) or None."""
    g = chess.pgn.read_game(io.StringIO(text))
    if g is None:
        return None
    board = g.board()
    if board.fen() != chess.STARTING_FEN:
        log.warning("non-standard start position ignored: %s", g.headers.get("Event"))
        return None
    moves, sans, clocks, fens = [], [], [], [board.fen()]
    for node in g.mainline():
        mv = node.move
        sans.append(board.san(mv))
        moves.append(mv.uci())
        board.push(mv)
        fens.append(board.fen())
        clocks.append(node.clock())
    return g.headers, moves, sans, clocks, fens


class Tournament:
    """All games, keyed "A-7" (group-board)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.games = {}
        self.broadcasts = {}  # broadcast index -> {"name": broadcast name, "round": name, "roundId": id, "status": ...}

    def upsert(self, bidx, bcfg, pgn_text):
        """Apply one game PGN from a broadcast. Returns (game, first_new_ply, changed) or None."""
        parsed = parse_pgn_game(pgn_text)
        if parsed is None:
            return None
        h, moves, sans, clocks, fens = parsed
        board_no = None
        m = re.match(r"^\s*\d+\.(\d+)", h.get("Round", ""))
        if m:
            board_no = int(m.group(1))
        gid = (h.get("GameURL") or h.get("Site") or "").rstrip("/").split("/")[-1]
        group = bcfg.get("group")
        if bcfg.get("groups") and board_no is not None:
            for gname, (lo, hi) in bcfg["groups"].items():
                if lo <= board_no <= hi:
                    group = gname
                    break
        group = group or "X"
        # no board number in the PGN: key by the Lichess game id, which stays the same on every reload
        key = f"{group}-{board_no}" if board_no is not None else f"{group}-{gid}"
        if board_no is None:
            board_no = 1 + sum(1 for g in self.games.values() if g.group == group and g.lichess_id != gid)
        g = self.games.get(key)
        fresh = g is None or g.lichess_id != gid
        if fresh:
            g = Game(key, group, board_no, gid)
            g.bidx = bidx
            self.games[key] = g
        changed = False
        wr, br = _int(h.get("WhiteElo")), _int(h.get("BlackElo"))
        we, be = effective_ratings(wr, br, self.cfg["rating"], group)
        if wr is None or br is None:
            log.debug("%s: unrated player(s) get %s / %s", key, we, be)
        white = {"name": h.get("White", "?"), "title": h.get("WhiteTitle"), "elo": wr, "elo_eff": we,
                 "fed": h.get("WhiteFed"), "fideId": h.get("WhiteFideId")}
        black = {"name": h.get("Black", "?"), "title": h.get("BlackTitle"), "elo": br, "elo_eff": be,
                 "fed": h.get("BlackFed"), "fideId": h.get("BlackFideId")}
        g.url = h.get("GameURL") or (h.get("Site") if "lichess.org" in (h.get("Site") or "") else None)
        ratings_changed = bool(g.white) and (g.white.get("elo_eff"), g.black.get("elo_eff")) != (we, be)
        if (white, black) != (g.white, g.black):
            g.white, g.black, changed = white, black, True
        if ratings_changed:  # Toby output depends on ratings: recompute
            for a in g.analysis.values():
                a.pop("toby", None)
                for k in [k for k in a if k.startswith("llm")]:
                    a.pop(k)
                a.pop("explain", None)
        base, inc = parse_tc(h.get("TimeControl"), self.cfg["time_control"])
        if (base, inc) != (g.base, g.inc):
            g.base, g.inc, changed = base, inc, True
        res = h.get("Result", "*")
        if res != g.result:
            g.result, changed = res, True
        # common prefix with what we have
        k = 0
        while k < min(len(moves), len(g.moves)) and moves[k] == g.moves[k]:
            k += 1
        if k < len(g.moves):  # correction (DGT): drop everything after the divergence
            log.info("%s: moves replaced from ply %d (%d -> %d plies)", key, k, len(g.moves), len(moves))
            for p in [p for p in g.analysis if p > k]:
                del g.analysis[p]
        if k < len(moves) or k < len(g.moves):
            changed = True
        # first index whose move or clock differs: the client replaces its copy from there on
        c = 0
        while c < min(k, len(g.clocks)) and clocks[c] == g.clocks[c]:
            c += 1
        frm = min(k, c)
        if frm < len(moves) or len(moves) != len(g.moves):
            changed = True
        if not fresh and len(moves) > len(g.moves):  # a move arrived live: the mover's clock runs from now
            g.move_at = time.time()
        g.moves, g.sans, g.clocks, g.fens = moves, sans, clocks, fens
        if changed:
            g.rev += 1
        return g, frm, changed or ratings_changed

    def remove_broadcast(self, bidx):
        for key in [k for k, g in self.games.items() if getattr(g, "bidx", None) == bidx]:
            del self.games[key]

    def overview(self):
        games = sorted(self.games.values(), key=lambda g: (g.group, g.board))
        f = self.cfg["features"]
        ev = self.cfg["event"]
        return {"serverTime": time.time(), "games": [g.summary() for g in games], "broadcasts": list(self.broadcasts.values()),
                "cfg": {"groupLabel": ev["group_label"], "sourceUrl": ev["source_url"], "glow": f["minefield_glow"],
                        "engineClose": f["engine_close_wp"], "engineMax": f["engine_max"], "langs": self.cfg["_langs"]}}
