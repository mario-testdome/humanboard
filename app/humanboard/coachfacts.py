"""Structured facts for the AI coach (experimental, compared with llm.facts by tools/facts_ab.py).

The idea (see the design note "ai-coach-cinjenice"): the code does the chess reading, the model only tells it. The
facts follow the order a strong player thinks in: what just happened, what the opponent threatens (null move,
"0-ply"), the options of the player to move with their best replies ("1-ply" and "2-ply"), then the practical side.
Engine lines come with their computed outcome, so the model never has to read a raw line itself.

Nothing here changes the running program: llm.facts stays as it is until the comparison is judged.
"""
import contextlib

import chess
import chess.engine

from . import llm as L
from .engines import cp_to_wp

PV = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
SIDE = {chess.WHITE: "White", chess.BLACK: "Black"}
THREAT_NODES = 300000
RECENT_SHOWN = 4      # plies of the move list still given as moves
ACTIVITY_PLIES = 12   # plies looked at for the "recent play" sentences
TURN_BACK = 6         # how far back a turning point may be


def pname(board, sq):
    p = board.piece_at(sq)
    return f"{chess.piece_name(p.piece_type)} on {chess.square_name(sq)}"


def hanging(board, sq):
    """A piece is in trouble when it is attacked and undefended, or attacked by a cheaper piece."""
    p = board.piece_at(sq)
    defended = bool(board.attackers(p.color, sq))
    att = [a for a in board.attackers(not p.color, sq)
           if not (defended and board.piece_at(a).piece_type == chess.KING)]  # a king cannot take a defended piece
    if not att:
        return None
    if not defended:
        return "undefended"
    if min(PV[board.piece_at(a).piece_type] for a in att) < PV[p.piece_type]:
        return "attacked by a cheaper piece"
    if len(att) > len(board.attackers(p.color, sq)):
        return "attacked more times than defended"
    return None


def recapture_text(before, move, depth=0):
    """For a capture: can the opponent take back on that square, and if not, why not."""
    if not before.is_capture(move):
        return None
    mover = before.turn
    after = before.copy()
    after.push(move)
    sq = move.to_square
    sqn = chess.square_name(sq)
    if after.is_checkmate():
        return None
    legal = [m for m in after.legal_moves if m.to_square == sq]
    attackers = list(after.attackers(not mover, sq))
    defenders = [d for d in after.attackers(mover, sq)]
    dl = [pname(after, d) for d in defenders][:2]
    dtxt = " and the ".join(dl)
    dverb = "defend" if len(dl) > 1 else "defends"
    if legal:
        m = min(legal, key=lambda x: PV[after.piece_at(x.from_square).piece_type])
        if depth == 0:
            inner = recapture_text(after, m, depth=1)
            if inner and inner.startswith("it cannot be taken back"):
                return f"it can be taken back with {after.san(m)}, but that capture {inner[3:]}"
        if defenders and PV[after.piece_at(m.from_square).piece_type] >= PV[after.piece_at(sq).piece_type]:
            return f"it can be taken back, but the {dtxt} {dverb} {sqn}"
        return None
    if not attackers:
        return f"it cannot be taken back (nothing attacks {sqn})"
    why = []
    for a in attackers:
        p = after.piece_at(a)
        if p.piece_type == chess.KING:
            why.append(f"the king cannot take because the {dtxt} {dverb} {sqn}" if defenders
                       else "the king cannot take")
        elif after.is_pinned(not mover, a):
            why.append(f"the {pname(after, a)} is pinned")
        elif after.is_check():
            why.append(f"the {pname(after, a)} cannot take while the king is in check")
    return "it cannot be taken back" + (": " + "; ".join(why) if why else "")


def move_effect_plus(before, move):
    """What a move does: capture (and whether it can be taken back), check, every enemy piece in trouble after it
    (attacked by any piece, also through an opened line), double attacks, and what it leaves hanging at home."""
    mover = before.turn
    san = before.san(move)
    after = before.copy()
    after.push(move)
    out = []
    cap = before.piece_at(move.to_square) if before.is_capture(move) else None
    if cap is not None:
        out.append(f"captures the {chess.piece_name(cap.piece_type)}")
    elif before.is_en_passant(move):
        out.append("captures a pawn en passant")
    rc = recapture_text(before, move)
    if rc:
        out.append(rc)
    if after.is_checkmate():
        out.append("checkmate")
    elif after.is_check():
        out.append("gives check")
    targets = []
    for sq, p in after.piece_map().items():
        if p.color == mover or p.piece_type in (chess.PAWN, chess.KING):
            continue
        if not after.attackers(mover, sq):
            continue
        h = hanging(after, sq)
        new = not before.attackers(mover, sq) or (before.piece_at(sq) != p)
        if h or new:
            targets.append((sq, h, new))
    if targets:
        parts = []
        for sq, h, new in targets:
            s = f"the {pname(after, sq)}"
            tags = [t for t in (("newly attacked" if new else "already attacked"), h) if t]
            parts.append(s + f" ({', '.join(tags)})")
        out.append("attacks " + "; ".join(parts))
        trouble = [t for t in targets if t[1]]
        if len(trouble) >= 2 or (len(trouble) == 1 and after.is_check()):
            out.append("double attack: two targets at once")
    loose = [pname(after, sq) for sq, p in after.piece_map().items()
             if p.color == mover and p.piece_type != chess.KING and sq != move.to_square
             and move.from_square in before.attackers(mover, sq) and not after.attackers(mover, sq)
             and after.attackers(not mover, sq)]
    if loose:
        out.append("stops defending and leaves attacked: the " + ", the ".join(loose))
    h = hanging(after, move.to_square) if after.piece_at(move.to_square) else None
    if h in ("undefended", "attacked by a cheaper piece") and after.piece_at(move.to_square).piece_type != chess.PAWN:
        out.append(f"the moved piece is {h} on {chess.square_name(move.to_square)}")
    return f"{san}: " + ("; ".join(out) if out else "no capture, check or new attack") + "."


def reply_text(board, move):
    """Short description of a reply: capture (and whether it can be taken back), check, mate, double attack."""
    after = board.copy()
    after.push(move)
    parts = []
    if board.is_capture(move):
        cap = board.piece_at(move.to_square)
        parts.append(f"captures the {chess.piece_name(cap.piece_type) if cap else 'pawn'}")
        rc = recapture_text(board, move)
        if rc:
            parts.append(rc)
    if after.is_checkmate():
        parts.append("checkmate")
    elif after.is_check():
        parts.append("gives check")
    if board.piece_at(move.from_square).piece_type != chess.KING and "double attack" in move_effect_plus(board, move):
        parts.append("double attack")
    san = board.san(move)
    return san + (f" ({'; '.join(parts)})" if parts else "")


def material(board):
    return {c: sum(PV[p.piece_type] for p in board.piece_map().values() if p.color == c) for c in (True, False)}


NUM = {1: "a", 2: "two", 3: "three", 4: "four", 5: "five"}


def pieces_words(pts):
    """[ROOK, PAWN, PAWN] -> 'a rook and two pawns'."""
    parts = []
    for p in sorted(set(pts), key=lambda p: -PV[p]):
        n = pts.count(p)
        name = chess.piece_name(p)
        parts.append(f"{NUM.get(n, n)} {name}{'s' if n > 1 else ''}" if p != chess.QUEEN or n > 1 else "the queen")
    return " and ".join(parts) if len(parts) <= 2 else ", ".join(parts[:-1]) + " and " + parts[-1]


def material_words(lost_w, lost_b, side):
    """What side wins over the line in words: 'a rook for a bishop', 'a knight', 'two pawns'."""
    won, gave = (lost_b, lost_w) if side == chess.WHITE else (lost_w, lost_b)
    w, g = pieces_words(won), pieces_words(gave)
    return f"{w} for {g}" if gave else w


def line_outcome(board, pv_uci, cp_white=None, mate=None, plies=10):
    """(text, plies used): the computed end of an engine line: mate, promotion, material won (only when the engine's
    value of the line agrees with the material count), and how forcing it is. A line that stops right after a
    capture that can be taken back at once is cut before that capture, so it never ends in the middle of a trade."""
    b = board.copy()
    lost = {chess.WHITE: [], chess.BLACK: []}
    log = []  # (side that lost a piece or None, gave check, promoted)
    for u in pv_uci[:plies]:
        mv = chess.Move.from_uci(u)
        if mv not in b.legal_moves:
            break
        victim = None
        if b.is_capture(mv):
            cap = b.piece_at(mv.to_square)
            victim = (not b.turn, cap.piece_type if cap else chess.PAWN)
        log.append((mv, victim, b.gives_check(mv), SIDE[b.turn] if mv.promotion else None))
        b.push(mv)
    while log and log[-1][1] is not None and not b.is_checkmate() and \
            any(m.to_square == log[-1][0].to_square for m in b.legal_moves if b.is_capture(m)):
        b.pop()
        log.pop()
    for _, victim, _, _ in log:
        if victim:
            lost[victim[0]].append(victim[1])
    n = len(log)
    checks = sum(1 for x in log if x[2])
    promo = next((x[3] for x in log if x[3]), None)
    if mate is not None and n == len(pv_uci[:plies]):
        return f"ends in mate for {'White' if mate > 0 else 'Black'}" + (f" ({checks} checks on the way)" if checks >= 2 else ""), n, True
    if b.is_checkmate():
        return f"ends in mate for {SIDE[not b.turn]}", n, True
    m0, m1 = material(board), material(b)
    net = (m1[True] - m1[False]) - (m0[True] - m0[False])  # white's material gain over the line
    out = []
    lw, lb = list(lost[chess.WHITE]), list(lost[chess.BLACK])
    for p in list(lw):  # equal trades cancel out
        if p in lb:
            lw.remove(p)
            lb.remove(p)
    if abs(net) >= 1 and cp_white is not None and (net > 0) == (cp_white > 0) and abs(cp_white) >= 100:
        side = chess.WHITE if net > 0 else chess.BLACK
        out.append(f"{SIDE[side]} wins {material_words(lw, lb, side) or 'material'}")
    elif not lost[chess.WHITE] and not lost[chess.BLACK] and n >= 4:
        out.append("no material changes hands")
    elif net == 0 and n >= 4 and (lost[chess.WHITE] or lost[chess.BLACK]):
        out.append("trades keep material level")
    if promo:
        out.append(f"{promo} promotes a pawn")
    if checks >= 2:
        out.append(f"{checks} checks: a forcing line")
    big = bool(out) and out[0].startswith(("White wins", "Black wins")) and abs(net) >= 3
    return ("; ".join(out) if out else None), n, big


QUIET_NEAR = 8  # in a quiet position a line's outcome is told only when it is big and within this many plies


def line_text(board, pv_san, pv_uci, cp_white=None, mate=None, quiet=False):
    """'Line: <moves>; <outcome>' with exactly the moves the outcome covers (at least 4 shown). In a quiet
    position (quiet=True) the outcome is given only when it is big (mate, or 3 or more pawn units) and near
    (QUIET_NEAR plies); otherwise only the first four moves, so the text tells the idea, not a far result."""
    o, n, big = line_outcome(board, pv_uci, cp_white, mate)
    if quiet and not (big and n <= QUIET_NEAR):
        return f"Line: {' '.join(pv_san[:4])}."
    shown = pv_san[:max(n, min(4, len(pv_san)))]
    return f"Line: {' '.join(shown)}" + (f"; {o}" if o else "") + "."


def mover_wp(sf_line, white):
    wp = sf_line.get("wp")
    return None if wp is None else (wp if white else 1 - wp)


# ---- 0-ply: the threat ---------------------------------------------------------------------------------------------

def threat_board(board):
    """The position with the side to move passing, or None where that makes no sense (in check, or so little
    material that zugzwang matters)."""
    if board.is_check():
        return None
    nonpawn = sum(PV[p.piece_type] for p in board.piece_map().values() if p.piece_type not in (chess.PAWN, chess.KING))
    if nonpawn <= 6:
        return None
    b = board.copy()
    b.push(chess.Move.null())
    return b


def compute_threat(engine, board, nodes=THREAT_NODES):
    """Stockfish on the null-move position: {uci, san, pv, pvUci, cp, mate, wp} (white's view) or None."""
    b = threat_board(board)
    if b is None:
        return None
    info = engine.analyse(chess.Board(b.fen()), chess.engine.Limit(nodes=nodes), game=object())
    pv = info.get("pv") or []
    if not pv:
        return None
    sc = info["score"].white()
    cp, mate = (None, sc.mate()) if sc.is_mate() else (sc.score(), None)
    wp = (1.0 if mate > 0 else 0.0) if mate is not None else cp_to_wp(cp)
    sans, bb = [], b.copy()
    for m in pv[:10]:
        sans.append(bb.san(m))
        bb.push(m)
    return {"uci": pv[0].uci(), "san": sans[0], "pv": sans, "pvUci": [m.uci() for m in pv[:10]], "cp": cp,
            "mate": mate, "wp": wp, "fen": b.fen()}


def line_net(board, pv_uci, plies=10):
    """White's material gain over the line, and whether it ends in mate (for the side that just moved)."""
    b = board.copy()
    m0 = material(b)
    for u in pv_uci[:plies]:
        mv = chess.Move.from_uci(u)
        if mv not in b.legal_moves:
            break
        b.push(mv)
    m1 = material(b)
    return (m1[True] - m1[False]) - (m0[True] - m0[False]), b.is_checkmate()


async def threat_search(sf, fen, nodes=THREAT_NODES):
    """The same as compute_threat, with the program's own Stockfish wrapper (engines.Stockfish): a dict, or None
    where a pass means nothing."""
    b = threat_board(chess.Board(fen))
    if b is None:
        return None
    res = await sf.analyse(None, fen=b.fen(), nodes=nodes, multipv=1)
    if not res.get("best"):
        return None
    return {"uci": res["best"], "san": res["bestSan"], "pv": res["pv"], "pvUci": res["pvUci"], "cp": res["cp"],
            "mate": res["mate"], "wp": res["wp"], "fen": b.fen()}


def threat_lines(board, sf, threat, quiet=False):
    """Facts about the opponent's threat. A threat counts only when it is concrete (mate, material won in the line,
    or a check, a double attack or a piece in trouble right away) and passing would really help the opponent;
    a big gap without anything concrete is the mover's own initiative, not a threat."""
    if board.is_check():
        return ["Threat: none to compute (the player to move is in check)."], None
    if not threat or not sf or sf.get("wp") is None:
        return [], None
    white = board.turn == chess.WHITE
    opp = SIDE[not board.turn]
    now = 1 - sf["wp"] if white else sf["wp"]
    passed = 1 - threat["wp"] if white else threat["wp"]
    gain = passed - now
    b = chess.Board(threat["fen"])
    mv = chess.Move.from_uci(threat["uci"])
    eff = move_effect_plus(b, mv)
    net, mated = line_net(b, threat["pvUci"])
    net_opp = -net if white else net
    mate = mated or (threat.get("mate") is not None and (threat["mate"] > 0) != white)
    immediate = any(k in eff for k in ("gives check", "double attack", "undefended", "cheaper piece",
                                       "more times than defended", "captures the"))
    concrete = mate or net_opp >= 2 or immediate
    if not concrete or gain < 0.07:
        return [f"Threat (computed): {opp} has no serious threat at the moment."], None
    size = "decisive" if mate or net_opp >= 5 or gain >= 0.30 else "large" if net_opp >= 3 or gain >= 0.15 else "small"
    s = (f"Threat (computed, size {size}): if {SIDE[board.turn]} did nothing, {opp} would play {eff} "
         + line_text(b, threat["pv"], threat["pvUci"], threat.get("cp"), threat.get("mate"), quiet))
    return [s], {"uci": threat["uci"], "san": threat["san"], "size": size}


# ---- 1-ply and 2-ply: the options with their best replies --------------------------------------------------------

def options_lines(board, sf, t, threat_info, quiet=False):
    """At most three options of the player to move, each with a role (best / most popular / trap), how many
    players choose it, the verdict, the best reply and the outcome of the line."""
    if not t or not t.get("moves"):
        return []
    white = board.turn == chess.WHITE
    checks = t.get("sfCheck") or {}
    lines = (sf or {}).get("lines") or []
    by_uci = {m["uci"]: m for m in t["moves"]}
    chosen = []
    if sf and sf.get("best"):
        chosen.append(("best", sf["best"]))
    top = max(t["moves"], key=lambda m: m["p"])
    if top["uci"] not in [u for _, u in chosen]:
        chosen.append(("most popular", top["uci"]))
    traps = [m for m in t["moves"] if m.get("cls") == "mistake" and m["p"] >= 0.08 and m["uci"] not in [u for _, u in chosen]]
    if traps:
        chosen.append(("trap", max(traps, key=lambda m: m["p"])["uci"]))
    elif (t.get("refute") or {}).get("uci") and t["refute"]["uci"] not in [u for _, u in chosen]:
        chosen.append(("tempting but worse", t["refute"]["uci"]))
    out = []
    for role, uci in chosen[:3]:
        mv = chess.Move.from_uci(uci)
        if mv not in board.legal_moves:
            continue
        m = by_uci.get(uci)
        san = board.san(mv)
        ln = checks.get(uci) or next((l for l in lines if l["uci"] == uci), None)
        if role == "best" and sf:
            ln = {"pvUci": sf["pvUci"], "pv": sf["pv"], "cp": sf["cp"], "mate": sf["mate"]}
        r = t.get("refute") or {}
        if ln is None and r.get("uci") == uci:
            rs = r["sf"]
            ln = {"pvUci": [uci] + rs["pvUci"], "pv": [san] + rs["pv"], "cp": rs["cp"], "mate": rs["mate"]}
        s = f"- {san} ({role}"
        s += f"; chosen by {L.pct(m['p'])} of players at this level" if m else "; rarely chosen at this level"
        if m and m.get("cls"):
            s += f"; verdict {m.get('mark') or m['cls']}"
        s += "). "
        s += move_effect_plus(board, mv)
        if ln and len(ln.get("pvUci") or []) >= 2:
            after = board.copy()
            after.push(mv)
            rep = chess.Move.from_uci(ln["pvUci"][1])
            if rep in after.legal_moves:
                s += f" Best reply: {reply_text(after, rep)}."
                if threat_info and ln["pvUci"][1] == threat_info["uci"] and threat_info["size"] in ("decisive", "large") \
                        and ((m and m.get("cls") == "mistake") or (m and (m.get("cpLoss") or 0) >= 150)):
                    s += " It ignores the threat."
            s += " " + line_text(board, ln["pv"], ln["pvUci"], ln.get("cp"), ln.get("mate"), quiet)
        if m and m.get("wdl"):
            w = m["wdl"]
            s += f" Practical chances after it: White {L.pct(w[0])} / draw {L.pct(w[1])} / Black {L.pct(w[2])}."
        out.append(s)
    res = ["Options for " + SIDE[board.turn] + " (computed):"] + out
    if len(lines) >= 2 and lines[0].get("wp") is not None and lines[1].get("wp") is not None:
        gap = mover_wp(lines[0], white) - mover_wp(lines[1], white)
        if gap >= 0.20:
            res.append(f"Only move: {lines[0]['san']}; every other move is clearly worse.")
    return res


# ---- the story: turning point, recent play, time ------------------------------------------------------------------

def turning_point(g, ply):
    """The latest marked move or big swing in the last TURN_BACK plies, in words, or None."""
    for p in range(ply - 2, max(-1, ply - 1 - TURN_BACK), -1):  # the last move itself is the headline already
        mark = L.played_mark(g, p)
        a0, a1 = g.analysis.get(p) or {}, g.analysis.get(p + 1) or {}
        t0, t1 = a0.get("toby") or {}, a1.get("toby") or {}
        swing = None
        if t0.get("wdl") and t1.get("wdl"):
            es = lambda w: w[0] + w[1] / 2 if p % 2 == 0 else w[2] + w[1] / 2
            swing = es(t1["wdl"]) - es(t0["wdl"])
        if mark in ("blunder", "mistake", "excellent") or (swing is not None and abs(swing) >= L.SWING):
            mv = f"{p // 2 + 1}{'.' if p % 2 == 0 else '...'}{g.sans[p]}"
            what = {"blunder": "a blunder", "mistake": "a mistake", "excellent": "an excellent move"}.get(mark) or \
                f"a big swing in practical chances"
            now = L.board_word((g.analysis.get(ply) or {}).get("sf")) or "unclear"
            return f"Turning point: {mv} ({what} by {SIDE[p % 2 == 0]}); since then, with best play {now}."
    return None


def recent_play(g, ply):
    """At most two computed sentences about the last moves: piece routes, pawn storms, queen trade, king in the
    centre."""
    k = max(0, ply - ACTIVITY_PLIES)
    b = chess.Board(g.fens[k])
    routes = {}   # current square -> list of squares (one piece's route)
    pawns = {chess.WHITE: set(), chess.BLACK: set()}
    queens_before = len(b.pieces(chess.QUEEN, True)) + len(b.pieces(chess.QUEEN, False))
    for p in range(k, ply):
        mv = chess.Move.from_uci(g.moves[p])
        pc = b.piece_at(mv.from_square)
        if pc.piece_type == chess.PAWN and not b.is_capture(mv):
            pawns[pc.color].add(chess.square_file(mv.from_square))
        elif pc.piece_type in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN) and not b.is_castling(mv):
            r = routes.pop(mv.from_square, [(pc, chess.square_name(mv.from_square))])
            r.append((pc, chess.square_name(mv.to_square)))
            routes[mv.to_square] = r
        routes.pop(mv.to_square, None) if b.is_capture(mv) and mv.to_square in routes and \
            routes[mv.to_square][0][0].color != pc.color else None
        b.push(mv)
    out = []
    long = sorted((r for sq, r in routes.items() if len(r) >= 3 and b.piece_at(sq) and b.piece_at(sq) == r[0][0]),
                  key=lambda r: -len(r))
    if long:
        r = long[0]
        out.append(f"{SIDE[r[0][0].color]}'s {chess.piece_name(r[0][0].piece_type)} went {'-'.join(s for _, s in r)}.")
    for c in (chess.WHITE, chess.BLACK):
        files = pawns[c]
        ks = [f for f in files if f >= 5]
        qs = [f for f in files if f <= 2]
        for grp, wing in ((ks, "king's side"), (qs, "queen's side")):
            if len(grp) >= 2:
                out.append(f"{SIDE[c]} pushed the {' and '.join(chess.FILE_NAMES[f] + '-' for f in sorted(grp))}pawns "
                           f"on the {wing}.".replace("- and", " and").replace("-pawns", "-pawns"))
    q_now = len(b.pieces(chess.QUEEN, True)) + len(b.pieces(chess.QUEEN, False))
    if queens_before == 2 and q_now == 0:
        out.append("The queens were traded.")
    if b.fullmove_number >= 12:
        for c in (chess.WHITE, chess.BLACK):
            ksq = b.king(c)
            if ksq is not None and chess.square_file(ksq) in (3, 4) and chess.square_rank(ksq) in ((0, 1) if c else (6, 7)) \
                    and q_now > 0:
                out.append(f"{SIDE[c]}'s king is still in the centre.")
    return out[:2]


def time_text(g, ply, board):
    """Seconds per move left for the player to move, when it is short."""
    wc, bc = g.clocks_before(ply)
    clk = wc if board.turn == chess.WHITE else bc
    if clk is None:
        return None
    left = max(15, 60 - board.fullmove_number)  # rough: classical games last about 60 moves
    per = clk / left + g.inc
    if per < 50:
        return (f"Time: {SIDE[board.turn]} has {L.clock_text(clk)} for maybe {left} more moves, about "
                f"{int(per)} s per move with the increment: short of time.")
    return None


# ---- the whole block ------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _richer_effects():
    """moment() describes the better move with llm.move_effect_text; use the richer description here."""
    old = L.move_effect_text
    L.move_effect_text = move_effect_plus
    try:
        yield
    finally:
        L.move_effect_text = old


MISSING = object()


def icon_hint(g, ply, a, head, threat_info, tt, board):
    """The icon the code suggests for a coach text (or None), from facts the code is sure of."""
    sf, t = a.get("sf") or {}, a["toby"]
    if sf.get("mate") is not None and abs(sf["mate"]) <= 5:
        return "🏁"
    if threat_info and threat_info["size"] in ("decisive", "large"):
        return "⚠️"
    if head.startswith("Big swing"):
        return "🔄"
    if tt:
        return "⏰"
    if any(m.get("cls") == "mistake" and m["p"] >= 0.20 for m in t.get("moves") or []):
        return "🪤"
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and t.get("wdl"):
        es = lambda w: w[0] + w[1] / 2 if (ply - 1) % 2 == 0 else w[2] + w[1] / 2  # the side that just moved
        if es(prev["wdl"]) < 0.30 and es(t["wdl"]) - es(prev["wdl"]) >= 0.10:
            return "🛟"
    return None


def facts_plus(g, ply, a, threat=MISSING, coach=True):
    """The structured facts: STORY, LAST MOVE, POSITION, THREAT, OPTIONS, PRACTICAL, then (coach=True) the
    headline, length and icon. threat: the threat search of this position (pipeline: a["threat"]; None where a
    pass means nothing); left out, a["threat"] is used, and without one the THREAT section is left out. In a
    quiet (REGULAR) moment, lines tell their outcome only when it is big and near (line_text)."""
    sf, t = a.get("sf"), a["toby"]
    if threat is MISSING:
        threat = a.get("threat", MISSING)
    board = chess.Board(g.fens[ply])
    wc, bc = g.clocks_before(ply)
    with _richer_effects():
        key, head = L.moment(g, ply, a)
    quiet = not key
    out = ["STORY",
           f"White: rated {g.white.get('elo') or 'unrated'}, clock {L.clock_text(wc)}. "
           f"Black: rated {g.black.get('elo') or 'unrated'}, clock {L.clock_text(bc)}. "
           + ("Time control 90 min + 30 s per move." if (g.base, g.inc) == (5400, 30) else f"Time control {g.base // 60}+{g.inc}."),
           f"{SIDE[board.turn]} to move, move {board.fullmove_number}."]
    tt = time_text(g, ply, board)
    if tt:
        out.append(tt)
    tp = turning_point(g, ply) if ply > 1 else None
    if tp:
        out.append(tp)
    if ply > 0:
        k = max(0, ply - RECENT_SHOWN)
        out.append("Last moves: " + L.numbered(chess.Board(g.fens[k]), g.sans[k:ply]) + ".")
        for x in recent_play(g, ply):
            out.append("Recent play (computed): " + x)

    if ply > 0:
        out += ["", "LAST MOVE"]
        prev = g.analysis.get(ply - 1, {})
        pt, ps = prev.get("toby"), prev.get("sf")
        uci = g.moves[ply - 1]
        if pt:
            m = next((x for x in pt["moves"] if x["uci"] == uci), None)
            pl = pt.get("played") if (pt.get("played") or {}).get("uci") == uci else None
            verdict = f"{L.pct(m['p'])} of players at this level would have played it" if m else \
                "it was not among the moves players at this level usually choose"
            v = pl or m
            if v and v.get("cls"):
                verdict += f"; verdict {v['mark'] or v['cls']}" if v.get("mark") else f"; verdict {v['cls']}"
            out.append(f"{g.sans[ply - 1]}: {verdict}.")
        out.append("What it did (computed): " + move_effect_plus(chess.Board(g.fens[ply - 1]), chess.Move.from_uci(uci)))
        if ps and sf:
            out.append(f"With best play: before it {L.board_word(ps)}, now {L.board_word(sf)}.")
            if ps.get("best") and ps["best"] != uci:
                bb = chess.Board(g.fens[ply - 1])
                out.append("Better was (computed): " + move_effect_plus(bb, chess.Move.from_uci(ps["best"])) + " "
                           + line_text(bb, ps["pv"], ps["pvUci"], ps.get("cp"), ps.get("mate"), quiet))

    out += ["", "POSITION (computed)", f"FEN: {g.fens[ply]}", L.position_text(board)]
    out += [x for x in L.tactical_text(board).split("\n")
            if not x.startswith(("Checks available", "Captures available", "Legal moves"))]
    if sf:
        out.append(f"With best play: {L.board_word(sf)} ({L.eval_text(sf)}).")

    tinfo = None
    if threat is not MISSING:
        out += ["", "THREAT"]
        tl, tinfo = threat_lines(board, sf, threat, quiet)
        out += tl or ["Threat: not computed (few pieces left, where passing a move says little)."]

    out += ["", "OPTIONS"]
    out += options_lines(board, sf, t, tinfo, quiet)

    out += ["", "PRACTICAL",
            "Practical chances for these two players with these clocks: "
            f"White wins {L.pct(t['wdl'][0])}, draw {L.pct(t['wdl'][1])}, Black wins {L.pct(t['wdl'][2])}."]
    if ply > 0:
        prev = (g.analysis.get(ply - 1) or {}).get("toby")
        if prev and prev.get("wdl") and max(abs(x - y) for x, y in zip(prev["wdl"], t["wdl"])) >= 0.10:
            w0 = prev["wdl"]
            out.append(f"They changed with the last move: before it White {L.pct(w0[0])} / draw {L.pct(w0[1])} / "
                       f"Black {L.pct(w0[2])}.")
        else:
            out.append("They hardly changed with the last move.")
    lv = t.get("level")
    if lv and lv.get("distOwn") and lv.get("distStrong"):
        fmt = lambda d: ", ".join(f"{m['san']} {L.pct(m['p'])}" for m in d[:3] if m["p"] >= 0.03)
        out.append(f"Players rated about {lv['own']} choose: {fmt(lv['distOwn'])}; players rated about "
                   f"{lv['strong']}: {fmt(lv['distStrong'])}.")
    out.append(f"Probability that {SIDE[board.turn]} goes wrong now: {L.pct(t['mine'])}.")
    if not coach:
        return "\n".join(out)

    out += ["", f"Headline (what the first sentence names): {head}",
            f"Moment: {'KEY' if key else 'REGULAR'}; length: at most {L.KEY_WORDS if key else L.REGULAR_WORDS} words."]
    if L.icon_allowed(g, ply):
        hint = icon_hint(g, ply, a, head, tinfo, tt, board)
        if hint:
            out.append(f"Icon: start the text with {hint} ({L.ICONS[hint]}).")
        else:
            out.append("Icon: start the text with one of these when it fits the headline: "
                       + "; ".join(f"{i} {m}" for i, m in L.ICONS.items()) + ". Otherwise no icon.")
    else:
        out.append("Icon: none (the move's mark is shown next to the text).")
    return "\n".join(out)
