"""The facts an AI coach text is written from (the language layer: the code reads the chess, the model only tells it).

Everything comes from Toby's analysis (marks, how often players choose a move, practical chances) and from at most
four Stockfish lines searched for this text (pipeline.coach_searches): the line from the position, the opponent's
threat (the side to move passing), the line after the better option the last move missed, and the line after a trap.
python-chess only translates those lines into their outcome (mate, material won, a promotion) and lists the pieces;
the code gives no one-move facts of its own (no "attacks X", no lists of checks or captures), and no engine numbers:
the objective state is given in words, and only where it differs from the practical one.

The facts follow the order a strong player thinks in: what just happened, the position, the threat, the options, the
practical side; then the headline the code chose, the length and the icon.
"""
import re

import chess

from .features import NEGATIVE, best_option

PV = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
SIDE = {chess.WHITE: "White", chess.BLACK: "Black"}
LINE_MIN, LINE_MAX = 4, 8  # plies of a line given to the model
RECENT_SHOWN = 6           # plies of the move list given as moves
KEY_WORDS, REGULAR_WORDS = 75, 35  # length of a text at a key moment and at a regular one
SWING = 0.15               # a change in the mover's practical chances this big is a key moment even without a mark
TRAP_P = 0.08              # a ? or ?? move chosen by at least this many players is a trap
# The icons a text may start with, only after a move without a mark (the mark shown above the text already says
# blunder, mistake or great find): things the marks cannot say. Any other emoji is removed (icons()).
ICONS = {"🔄": "the practical chances swung", "⏰": "time trouble", "🏁": "mate", "⚠️": "a threat the viewer should see",
         "🪤": "a trap", "🛟": "a rescue from a bad position"}
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⌀-⏿⬀-⯿️‍]")


def pct(x):
    return f"{round(100 * x)}%"


def clock_text(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d} (h:mm:ss)" if s >= 3600 else f"{s // 60}:{s % 60:02d} (mm:ss)"


def numbered(board, sans):
    """SAN moves with move numbers, starting from board."""
    out, n, white = [], board.fullmove_number, board.turn == chess.WHITE
    for i, s in enumerate(sans):
        if white:
            out.append(f"{n}.{s}")
        else:
            out.append(f"{n}...{s}" if i == 0 else s)
            n += 1
        white = not white
    return " ".join(out)


def material(board):
    return {c: sum(PV[p.piece_type] for p in board.piece_map().values() if p.color == c) for c in (True, False)}


def position_text(board):
    """Piece list and material, so the model never has to read a FEN."""
    lines = []
    for color in (chess.WHITE, chess.BLACK):
        parts = []
        for pt in (chess.KING, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT, chess.PAWN):
            sqs = [chess.square_name(s) for s in board.pieces(pt, color)]
            if sqs:
                parts.append(f"{chess.piece_name(pt)}{'s' if len(sqs) > 1 else ''} {', '.join(sqs)}")
        lines.append(f"{SIDE[color]} pieces: " + "; ".join(parts) + ".")
    m = material(board)
    diff = m[True] - m[False]
    lines.append("Material: " + ("equal" if diff == 0 else f"{'White' if diff > 0 else 'Black'} is up {abs(diff)} "
                                                           "(pawn units)") + ".")
    if board.is_check():
        lines.append(f"{SIDE[board.turn]} is in check.")
    return "\n".join(lines)


# ---- a line and its outcome ---------------------------------------------------------------------------------------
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


def line_outcome(board, pv_uci, cp_white=None, mate=None, plies=LINE_MAX):
    """(text, plies used, big): the end of a line in words: mate, material won (only when the line's value agrees
    with the material count), a promotion, how forcing it is. A line is never cut in the middle of a trade: a last
    capture that can be taken back at once is left out."""
    b = board.copy()
    log = []  # (move, (side that lost a piece, piece) or None, gave check, side that promoted or None)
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
    lost = {chess.WHITE: [], chess.BLACK: []}
    for _, victim, _, _ in log:
        if victim:
            lost[victim[0]].append(victim[1])
    n = len(log)
    checks = sum(1 for x in log if x[2])
    promo = next((x[3] for x in log if x[3]), None)
    if b.is_checkmate():
        return f"ends in mate for {SIDE[not b.turn]}", n, True
    if mate is not None:
        return (f"leads to a forced mate for {'White' if mate > 0 else 'Black'}"
                + (f" ({checks} checks on the way)" if checks >= 2 else "")), n, True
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


def line_text(board, ln, first=None):
    """'<moves>; <outcome>' for a searched line (engines.Stockfish.analyse) from board: LINE_MIN to LINE_MAX plies,
    exactly the moves the outcome covers. first: a move (uci, san) played before the line starts."""
    pv, uci = list(ln["pv"]), list(ln["pvUci"])
    if first:
        uci, pv = [first[0]] + uci, [first[1]] + pv
    o, n, _ = line_outcome(board, uci, ln.get("cp"), ln.get("mate"))
    shown = pv[:max(n, min(LINE_MIN, len(pv)))]
    return numbered(board, shown) + (f"; {o}" if o else "")


def mover_wp(ln, white):
    """The line's value (0..1) for the side to move in it, or None."""
    wp = (ln or {}).get("wp")
    return None if wp is None else (wp if white else 1 - wp)


# ---- what to search (pipeline.coach_searches) and the threat ------------------------------------------------------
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


def trap_move(t):
    """A trap: the ? or ?? move (Toby's marks) most players choose, if at least TRAP_P of them do; or None."""
    if not t or not t.get("final"):
        return None
    traps = [m for m in t["moves"] if m.get("cls") == "mistake" and m["p"] >= TRAP_P]
    return max(traps, key=lambda m: m["p"]) if traps else None


def threat_lines(board, now, threat):
    """The opponent's threat, when it is concrete: the threat line ends in mate or wins material (2 pawn units or
    more), and passing would really help the opponent. Returns (lines, size or None)."""
    if board.is_check():
        return [f"{SIDE[board.turn]} is in check: the threat is the check itself."], None
    if not threat or not now or now.get("wp") is None:
        return [], None
    white = board.turn == chess.WHITE
    opp = SIDE[not board.turn]
    if threat.get("wp") is None or not threat.get("fen"):
        return [], None
    gain = mover_wp(now, white) - mover_wp(threat, white)  # what passing would cost the side to move
    b = chess.Board(threat["fen"])
    _, n, _ = line_outcome(b, threat["pvUci"], threat.get("cp"), threat.get("mate"))
    bb = b.copy()
    for u in threat["pvUci"][:n]:
        bb.push_uci(u)
    m0, m1 = material(b), material(bb)
    net_opp = ((m1[True] - m1[False]) - (m0[True] - m0[False])) * (-1 if white else 1)
    mate = bb.is_checkmate() or (threat.get("mate") is not None and (threat["mate"] > 0) != white)
    if not (mate or net_opp >= 2) or gain < 0.07:
        return [f"Threat (computed): {opp} has no serious threat at the moment."], None
    size = "decisive" if mate or net_opp >= 5 or gain >= 0.30 else "large" if net_opp >= 3 or gain >= 0.15 else "small"
    return [f"Threat (computed, size {size}): if {SIDE[board.turn]} did nothing, {opp} would play "
            f"{line_text(b, threat)}."], size


# ---- the moment: what the text leads with ---------------------------------------------------------------------------
def played_mark(g, p):
    """The mark (blunder, mistake, inaccuracy, very_good, excellent or None) of the move played at ply p."""
    t = (g.analysis.get(p) or {}).get("toby") or {}
    pl = t.get("played")
    if not pl or p >= len(g.moves) or pl.get("uci") != g.moves[p]:
        return None
    return pl.get("mark")


def icon_allowed(g, ply):
    return ply > 0 and played_mark(g, ply - 1) is None


def icons(texts, allowed):
    """Keep only the leading icon of the English text, if it is one of ICONS and allowed, and give every language the
    same one; remove every other emoji."""
    en = texts.get("en", "").lstrip()
    lead = next((i for i in ICONS if en.startswith(i) or en.startswith(i.replace("️", ""))), None)
    out = {}
    for lang, s in texts.items():
        s = " ".join(EMOJI.sub("", s).split())
        out[lang] = f"{lead} {s}" if lead and allowed else s
    return out


def es_of(wdl, white):
    return (wdl[0] if white else wdl[2]) + wdl[1] / 2


def moment(g, ply, a, ai):
    """(key, headline): what the text leads with, decided by the code so that the text and the marks agree. Key
    moments (a forced mate, a marked move, a big swing) get a longer text."""
    now = ai.get("now") or {}
    side = lambda p: "White" if p % 2 == 0 else "Black"
    if now.get("mate") is not None and abs(now["mate"]) <= 5:
        return True, f"{'White' if now['mate'] > 0 else 'Black'} has a forced mate."
    if ply == 0:
        return False, "The game starts: say what kind of game to expect from the ratings and clocks."
    last = f"{(ply - 1) // 2 + 1}{'.' if (ply - 1) % 2 == 0 else '...'}{g.sans[ply - 1]}"
    mark = played_mark(g, ply - 1)
    who = side(ply - 1)
    if mark in ("blunder", "mistake") and ply >= 2 and played_mark(g, ply - 2) in ("blunder", "mistake"):
        return True, f"Miss: {side(ply - 2)} had just gone wrong, and {last} by {who} does not punish it."
    if mark == "blunder":
        return True, f"Blunder: {last} by {who}."
    if mark == "mistake":
        return True, f"Mistake: {last} by {who}."
    if mark == "excellent":
        return True, f"Excellent move: {last} by {who}, far better than players of this rating usually manage here."
    if mark == "very_good":
        return True, f"Very good move: {last} by {who}, clearly better than players of this rating usually manage here."
    t, prev = a["toby"], (g.analysis.get(ply - 1) or {}).get("toby")
    if prev and prev.get("wdl"):
        d = es_of(t["wdl"], (ply - 1) % 2 == 0) - es_of(prev["wdl"], (ply - 1) % 2 == 0)
        if abs(d) >= SWING:
            return True, (f"Big swing: after {last}, {who}'s practical chances went {'up' if d > 0 else 'down'} a lot "
                          "(the clocks, or a position that is hard for the opponent).")
    if mark == "inaccuracy":
        return False, f"Inaccuracy: {last} by {who} gives away a little."
    wc, bc = g.clocks_before(ply)
    clk = wc if ply % 2 == 0 else bc
    if clk is not None and clk < 300:
        return False, f"Time trouble: {side(ply)} has under five minutes left."
    return False, "A quiet moment: say what the position is about (the danger, who is pressing)."


def objective_text(ai, t, white_to_move):
    """The objective state in words, only when it differs from the practical one (a won position that is hard to
    win, a lost one whose punishment is hard to find); None otherwise."""
    now = ai.get("now")
    if not now or now.get("wp") is None or not t.get("wdl"):
        return None
    for white in (True, False):
        obj = now["wp"] if white else 1 - now["wp"]
        prac = es_of(t["wdl"], white)
        if obj >= 0.85 and prac <= 0.65:
            return (f"With perfect play {SIDE[white]} is winning, but in practice the win is hard to find for these "
                    f"players with these clocks.")
    if 0.35 <= now["wp"] <= 0.65 and max(t["wdl"][0], t["wdl"][2]) >= 0.65:
        fav = "White" if t["wdl"][0] > t["wdl"][2] else "Black"
        return f"With perfect play the position is about level, but in practice {fav} is clearly favoured."
    return None


def off_list_text(t):
    listed = [m["p"] for m in (t or {}).get("moves") or [] if m.get("p")]
    if listed and (t.get("nMoves") or 0) > len(t["moves"]):
        return f"a rare move: not among the {len(t['moves'])} moves players at this level choose most often here"
    return "a move players at this level almost never choose here"


# ---- the whole block --------------------------------------------------------------------------------------------------
def facts(g, ply, a, ai):
    """The facts for the coach text of position ply: STORY, LAST MOVE, POSITION, THREAT, OPTIONS, PRACTICAL, then the
    headline, the length and the icon. a: the position's analysis (Toby's final answer); ai: its Stockfish lines
    (pipeline.coach_searches)."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    wtm = board.turn == chess.WHITE
    wc, bc = g.clocks_before(ply)
    key, head = moment(g, ply, a, ai)
    out = ["STORY",
           f"White: rated {g.white.get('elo') or 'unrated'}, clock {clock_text(wc)}. "
           f"Black: rated {g.black.get('elo') or 'unrated'}, clock {clock_text(bc)}. "
           f"Time control {g.base // 60} min + {g.inc} s per move.",
           f"{SIDE[board.turn]} to move, move {board.fullmove_number}."]
    clk = wc if wtm else bc
    left = max(15, 60 - board.fullmove_number)  # rough: classical games last about 60 moves
    if clk is not None and clk / left + g.inc < 50:
        out.append(f"Time: {SIDE[board.turn]} is short of time ({clock_text(clk)} for maybe {left} more moves).")
    if ply > 0:
        k = max(0, ply - RECENT_SHOWN)
        out.append("Last moves: " + numbered(chess.Board(g.fens[k]), g.sans[k:ply]) + ".")

    if ply > 0:
        out += ["", "LAST MOVE"]
        pt = (g.analysis.get(ply - 1) or {}).get("toby")
        uci, san = g.moves[ply - 1], g.sans[ply - 1]
        before = chess.Board(g.fens[ply - 1])
        mover = SIDE[before.turn]
        if pt and pt.get("final"):
            pl = pt.get("played") if (pt.get("played") or {}).get("uci") == uci else None
            m = next((x for x in pt["moves"] if x["uci"] == uci), None)
            v = pl or m
            s = f"{san}: " + (f"chosen by {pct(m['p'])} of players at this level" if m else off_list_text(pt))
            if v and v.get("mark"):
                s += f"; verdict {v['mark'].replace('_', ' ')}"
            out.append(s + ".")
            b = best_option(pt)
            if b and b["uci"] == uci:
                out.append(f"It was the best practical option {mover} had.")
            elif b and v and v.get("mark") in NEGATIVE:
                s = (f"Better was {b['san']} (chosen by {pct(b['p'])} of players at this level)")
                if ai.get("better"):
                    s += f": {line_text(before, ai['better'])}"
                out.append(s + ".")
        now = ai.get("now")
        if now and played_mark(g, ply - 1) in NEGATIVE:
            out.append(f"How {san} can be punished (computed): {line_text(board, now)}.")

    out += ["", "POSITION", f"FEN: {g.fens[ply]}", position_text(board)]
    obj = objective_text(ai, t, wtm)
    if obj:
        out.append(obj)

    size = None
    if "threat" in ai:
        out += ["", "THREAT"]
        tl, size = threat_lines(board, ai.get("now"), ai["threat"])
        out += tl

    out += ["", f"OPTIONS for {SIDE[board.turn]}"]
    moves = t.get("moves") or []
    if moves:
        top = max(moves, key=lambda m: m["p"])
        trap = trap_move(t)
        s = f"- {top['san']}: the most common move ({pct(top['p'])} of players at this level)"
        if top.get("mark"):
            s += f"; verdict {top['mark'].replace('_', ' ')}"
        out.append(s + ".")
        if trap:
            role = "the most common move is a trap" if trap is top else "a trap"
            s = f"- {trap['san']}: {role} ({pct(trap['p'])} of players choose it; verdict {trap.get('mark', 'mistake')})"
            if ai.get("trap"):
                s += f". What follows: {line_text(board, ai['trap'])}"
            out.append(s + ".")
        good = [m for m in moves if m.get("es") is not None]
        if len(good) >= 2:
            good.sort(key=lambda m: -m["es"])
            if good[0]["es"] - good[1]["es"] >= 0.20:
                out.append(f"- {good[0]['san']}: the only move that keeps {SIDE[board.turn]}'s chances; "
                           "every other move is clearly worse.")
    now = ai.get("now")
    if now and not (ply > 0 and played_mark(g, ply - 1) in NEGATIVE):
        out.append(f"Strongest line with perfect play (computed): {line_text(board, now)}.")

    out += ["", "PRACTICAL",
            f"Practical chances for these two players with these clocks: White wins {pct(t['wdl'][0])}, "
            f"draw {pct(t['wdl'][1])}, Black wins {pct(t['wdl'][2])}."]
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and max(abs(x - y) for x, y in zip(prev["wdl"], t["wdl"])) >= 0.10:
        out.append("They changed a lot with the last move.")
    out.append(f"Probability that {SIDE[board.turn]} goes wrong now: {pct(t.get('mine') or 0)}.")

    out += ["", f"Headline (what the first sentence names): {head}",
            f"Moment: {'KEY' if key else 'REGULAR'}; length: at most {KEY_WORDS if key else REGULAR_WORDS} words."]
    if icon_allowed(g, ply):
        hint = icon_hint(g, ply, a, ai, head, size)
        if hint:
            out.append(f"Icon: start the text with {hint} ({ICONS[hint]}).")
        else:
            out.append("Icon: start the text with one of these when it fits the headline: "
                       + "; ".join(f"{i} {m}" for i, m in ICONS.items()) + ". Otherwise no icon.")
    else:
        out.append("Icon: none (the move's mark is shown next to the text).")
    return "\n".join(out)


def icon_hint(g, ply, a, ai, head, threat_size):
    """The icon the code suggests (or None), from facts it is sure of."""
    now, t = ai.get("now") or {}, a["toby"]
    if now.get("mate") is not None and abs(now["mate"]) <= 5:
        return "🏁"
    if threat_size in ("decisive", "large"):
        return "⚠️"
    if head.startswith("Big swing"):
        return "🔄"
    if head.startswith("Time trouble"):
        return "⏰"
    trap = trap_move(t)
    if trap and trap["p"] >= 0.20:
        return "🪤"
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and t.get("wdl"):
        w = (ply - 1) % 2 == 0
        if es_of(prev["wdl"], w) < 0.30 and es_of(t["wdl"], w) - es_of(prev["wdl"], w) >= 0.10:
            return "🛟"
    return None
