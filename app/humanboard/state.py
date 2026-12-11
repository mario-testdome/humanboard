"""In-memory tournament state: games, positions (full FEN per ply) and analysis results."""
import io
import logging
import re
import time

import chess
import chess.pgn

from . import constants as C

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


def game_key(group, rnd, board):
    """A game's key: group-round-board, e.g. "A-3-7" (board may be a Lichess game id when the PGN has no board)."""
    return f"{group}-{rnd}-{board}"


# a position's analysis keeps what only the server needs (the AI coach's Stockfish lines "ai", the "moves by rating"
# graph "curve", sent on request): left out of the game sent to viewers
PRIVATE = ("ai", "curve")


class Game:
    def __init__(self, key, group, board, lichess_id, rnd=1, round_id=None):
        self.key, self.group, self.board, self.lichess_id = key, group, board, lichess_id
        self.round, self.round_id = rnd, round_id
        self.bidx = None     # index of the broadcast it comes from
        self.white = {}
        self.black = {}
        self.result = "*"
        self.base, self.inc = 5400, 30
        self.moves = []      # uci
        self.sans = []
        self.clocks = []     # seconds on the mover's clock after each ply (None if unknown)
        self.fens = [chess.STARTING_FEN]  # fens[p] = full FEN before ply p (after p half-moves)
        self.analysis = {}   # ply -> {"fen": ..., "toby": ..., "ai": ..., "coach": ...}
        self.rev = 0         # bumped on every change of moves / meta
        self.aver = 0        # bumped on every published analysis result (cache key of the full game JSON)
        self.move_at = None  # server time the last move arrived live (None: loaded in bulk, unknown)
        self.clock_rate = 1.0  # game seconds per real second of the running clock (faster in the demo)
        self.url = None      # the game on Lichess

    @property
    def ply(self):
        return len(self.moves)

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
            "key": self.key, "group": self.group, "round": self.round, "board": self.board, "lichessId": self.lichess_id,
            "white": self.white, "black": self.black, "result": self.result, "ply": self.ply,
            "fen": self.fens[-1], "lastMove": self.moves[-1] if self.moves else None,
            "clock": [w, b], "tc": [self.base, self.inc], "rev": self.rev, "moveAt": self.move_at, "url": self.url,
            "clockRate": round(self.clock_rate, 3),
        }

    def summary(self):
        """Overview row: meta plus the latest practical chances."""
        d = self.meta()
        d["chances"] = None
        for p in range(self.ply, -1, -1):
            w = ((self.analysis.get(p) or {}).get("toby") or {}).get("wdl")
            if w:
                d["chances"] = {"ply": p, "wdl": w}
                break
        return d

    def full(self):
        """The whole game for a viewer: meta, moves, FENs and the analysis without its PRIVATE parts."""
        d = self.meta()
        d["moves"] = [{"uci": u, "san": s, "clk": c} for u, s, c in zip(self.moves, self.sans, self.clocks)]
        d["fens"] = self.fens
        d["analysis"] = {str(p): {k: v for k, v in a.items() if k not in PRIVATE} for p, a in self.analysis.items()}
        return d

    def version(self):
        """Changes whenever the game or its analysis changes (the saved copy and the cached JSON follow it)."""
        return (self.lichess_id, self.rev, self.aver)

    def to_store(self):
        """Everything needed to rebuild the game after a restart (store.py)."""
        return {"key": self.key, "group": self.group, "round": self.round, "roundId": self.round_id,
                "board": self.board, "lichessId": self.lichess_id, "bidx": self.bidx, "url": self.url,
                "white": self.white, "black": self.black, "result": self.result, "tc": [self.base, self.inc],
                "moves": self.moves, "sans": self.sans, "clocks": self.clocks, "fens": self.fens,
                "analysis": {str(p): a for p, a in self.analysis.items()}}

    @classmethod
    def from_store(cls, d):
        g = cls(d["key"], d["group"], d["board"], d["lichessId"], d.get("round") or 1, d.get("roundId"))
        g.bidx, g.url = d.get("bidx"), d.get("url")
        g.white, g.black, g.result = d.get("white") or {}, d.get("black") or {}, d.get("result", "*")
        g.base, g.inc = d.get("tc") or (5400, 30)
        g.moves, g.sans, g.clocks = d["moves"], d["sans"], d["clocks"]
        g.fens = d["fens"]
        g.analysis = {int(p): a for p, a in (d.get("analysis") or {}).items()}
        return g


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
    """All games of every round, keyed "A-3-7" (group-round-board)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.games = {}
        self.broadcasts = {}  # broadcast index -> {"name": broadcast name, "round": name, "roundId": id, "status": ...}
        self.rounds = {}      # broadcast index -> [{"n", "id", "name", "status", "startsAt"}] (ingest.py)

    # ---- rounds ------------------------------------------------------------------------------------------------
    def round_list(self):
        """The rounds of all broadcasts merged by number (one broadcast per group has the same rounds):
        [{n, name, status, startsAt}], status "live" if live anywhere, "finished" if finished everywhere, else
        "upcoming" or "started"; a round with games but no broadcast info (saved, demo) is live while one of its
        games is ongoing, else finished."""
        by_n = {}
        for rs in self.rounds.values():
            for r in rs:
                by_n.setdefault(r["n"], []).append(r)
        ongoing = {g.round for g in self.games.values() if g.result == "*"}
        out = []
        for n in sorted(set(by_n) | {g.round for g in self.games.values()}):
            rs = by_n.get(n, [])
            sts = {r["status"] for r in rs}
            st = ("live" if "live" in sts else "finished" if sts == {"finished"} else
                  "upcoming" if sts == {"upcoming"} else "started" if sts else
                  "live" if n in ongoing else "finished")
            name = next((r["name"] for r in rs if r.get("name")), None) or f"Round {n}"
            out.append({"n": n, "name": name, "status": st, "startsAt": min((r.get("startsAt") or 0 for r in rs),
                                                                            default=0) or None})
        return out

    def current_round(self):
        """The round viewers see first: the latest live one, else the latest with games, else the first."""
        rl = self.round_list()
        live = [r["n"] for r in rl if r["status"] == "live"]
        if live:
            return max(live)
        have = {g.round for g in self.games.values()}
        started = [r["n"] for r in rl if r["n"] in have or r["status"] in ("finished", "started")]
        return max(started) if started else (rl[0]["n"] if rl else 1)

    def rounds_info(self):
        return {"rounds": self.round_list(), "current": self.current_round()}

    # ---- games -------------------------------------------------------------------------------------------------
    def upsert(self, bidx, bcfg, pgn_text, rnd=1, round_id=None):
        """Apply one game PGN of round rnd (number, from 1) from a broadcast. Returns (game, first_new_ply, changed)
        or None."""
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
        key = game_key(group, rnd, board_no if board_no is not None else gid)
        if board_no is None:
            board_no = 1 + sum(1 for g in self.games.values()
                               if g.group == group and g.round == rnd and g.lichess_id != gid)
        g = self.games.get(key)
        # two games on one board (a replaced game left in the round, as in some Lichess rounds): an empty one does
        # not push out one with moves
        if g is not None and g.lichess_id != gid and not moves and g.moves:
            return None
        fresh = g is None or g.lichess_id != gid
        if fresh:
            g = Game(key, group, board_no, gid, rnd, round_id)
            self.games[key] = g
        g.bidx = bidx
        g.round_id = round_id or g.round_id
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
                for k in [k for k in a if k.startswith("coach")]:
                    a.pop(k)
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

    def round_games(self, rnd):
        """Overview rows of one round's games."""
        games = sorted((g for g in self.games.values() if g.round == rnd), key=lambda g: (g.group, g.board))
        return [g.summary() for g in games]

    def overview(self):
        """What a viewer gets on connecting: the rounds and the games of the current round (others: /api/round/n)."""
        ev = self.cfg["event"]
        info = self.rounds_info()
        return {"serverTime": time.time(), **info, "games": self.round_games(info["current"]),
                "broadcasts": list(self.broadcasts.values()),
                "cfg": {"groupLabel": ev["group_label"], "sourceUrl": ev["source_url"], "glow": C.MINEFIELD_GLOW,
                        "arrows": C.ARROWS, "arrowMinP": C.ARROW_MIN_P, "langs": self.cfg["_langs"],
                        # the AI coach tab ([ai_coach] enabled; off: "moves by rating" alone, also in the demo)
                        "coach": bool(self.cfg["ai_coach"].get("enabled"))}}
