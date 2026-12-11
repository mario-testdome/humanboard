"""The facts an AI coach text is written from (the language layer: the code reads the chess, the model only tells it).

Everything comes from Toby's analysis (marks, how often players choose a move, practical chances) and from at most
four Stockfish lines searched for this text (pipeline.coach_searches): the line from the position, the opponent's
threat (the side to move passing), the line after the better option the last move missed, and the line after a trap.
python-chess only translates those lines into their outcome (mate, material won, a promotion) and lists the pieces;
the code gives no one-move facts of its own (no "attacks X", no lists of checks or captures), and no engine numbers:
the objective state is given in words, and only where it differs from the practical one.

The facts follow the order a strong player thinks in: what just happened, the position, the threat, the options, the
practical side; then the headline the code chose, the length and the icon.

Rules from the review of the demo texts (11. 12. 2026):
- Every move carries its side ("White 23.Rc3, Black 23...Bb7"), so the model never takes the opponent's reply for an
  option of the player to move.
- Stockfish only explains Toby: the line shown for the side to move starts with a move the arrows do not mark ?!, ? or
  ?? (pipeline searches Toby's best option when Stockfish's own move is not one), a trap is called a trap only when its
  line confirms it, and a line that contradicts the mark it should explain is left out.
- The arrows the reader sees are listed with their marks and, where it tells something, how often players of other
  ratings choose them.
- A position with no news gets a computed summary (who is better and why, the main idea or "several plans"), not an
  invitation to say "who is pressing". Lines that end with material level say nothing about it.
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
TRAP_CONFIRM = 0.10        # ... and only if Stockfish's line after it is this much worse (0..1) for the mover
DANGER = 0.30              # chance the mover goes wrong (Toby's minefield) worth a headline
RARE = 0.15                # a ! or !! move fewer players than this choose is a hidden chance
RATING_GAP = 0.20          # a move this much more (or less) common at 2600 than at the players' rating is news
RATING_MIN_PLY = 16        # ... but not in the opening, where it only tells repertoires apart
FAVOURED = 0.65            # practical chances (expected score) at which one side is "clearly favoured"
MAIN_IDEA = 0.50           # a move this many players choose is the position's main idea
MARK_SIGN = {"blunder": "??", "mistake": "?", "inaccuracy": "?!", "very_good": "!", "excellent": "!!"}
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


def sided(board, sans):
    """SAN moves with their side and move numbers: 'White 23.Rc3, Black 23...Bb7, White 24.Rf3'."""
    out, n, white = [], board.fullmove_number, board.turn == chess.WHITE
    for s in sans:
        out.append(f"White {n}.{s}" if white else f"Black {n}...{s}")
        if not white:
            n += 1
        white = not white
    return ", ".join(out)


def move_name(board, san):
    """'White's 23.Rc3' for a move of the side to move in board."""
    return f"{SIDE[board.turn]}'s {board.fullmove_number}{'.' if board.turn == chess.WHITE else '...'}{san}"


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


def walk(board, pv_uci, plies=LINE_MAX):
    """(log, board at the end) of a line, never cut in the middle of a trade: a last capture that can be taken back at
    once is left out. log: (move, (side that lost a piece, piece) or None, gave check, side that promoted or None)."""
    b = board.copy()
    log = []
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
    return log, b


def line_gain(board, ln, plies=LINE_MAX):
    """(White's material gain over the line, side mated or None, plies used) of a searched line from board."""
    if not ln:
        return 0, None, 0
    log, b = walk(board, ln["pvUci"], plies)
    m0, m1 = material(board), material(b)
    mated = b.turn if b.is_checkmate() else None
    if mated is None and ln.get("mate") is not None:
        mated = chess.BLACK if ln["mate"] > 0 else chess.WHITE
    return (m1[True] - m1[False]) - (m0[True] - m0[False]), mated, len(log)


def line_outcome(board, pv_uci, cp_white=None, mate=None, plies=LINE_MAX):
    """(text, plies used, big): the end of a line in words: mate, material won (only when the line's value agrees
    with the material count), a promotion, how forcing it is; None when none of these (a line that keeps material
    level says nothing about it: the model turned that into empty sentences)."""
    log, b = walk(board, pv_uci, plies)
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
    if promo:
        out.append(f"{promo} promotes a pawn")
    if checks >= 2:
        out.append(f"{checks} checks: a forcing line")
    big = bool(out) and out[0].startswith(("White wins", "Black wins")) and abs(net) >= 3
    return ("; ".join(out) if out else None), n, big


def line_text(board, ln, first=None, plies=LINE_MAX):
    """'<moves with their sides>; <outcome>' for a searched line (engines.Stockfish.analyse) from board: LINE_MIN to
    LINE_MAX plies, exactly the moves the outcome covers. first: a move (uci, san) played before the line starts."""
    pv, uci = list(ln["pv"]), list(ln["pvUci"])
    if first:
        uci, pv = [first[0]] + uci, [first[1]] + pv
    o, n, _ = line_outcome(board, uci, ln.get("cp"), ln.get("mate"), plies)
    shown = pv[:max(n, min(LINE_MIN, len(pv), plies))]
    return sided(board, shown) + (f"; {o}" if o else "")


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
    more), and passing would really help the opponent. The line is shown up to the point where the gain is made (a
    long line of trades named the wrong piece). Returns (lines, size or None)."""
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
    sign = -1 if white else 1  # the opponent's (side passing is `white`) material gain = sign * White's gain
    cut, net_opp, mate = None, 0, False
    for n in range(1, min(LINE_MAX, len(threat["pvUci"])) + 1):
        net, mated, used = line_gain(b, threat, n)
        if mated is not None and mated == board.turn:
            cut, net_opp, mate = n, net * sign, True
            break
        if used == n and net * sign >= 2:
            cut, net_opp = n, net * sign
            break
    if cut is None:
        net, mated, _ = line_gain(b, threat)
        net_opp, mate = net * sign, mated is not None and mated == board.turn
    if not (mate or net_opp >= 2) or gain < 0.07:
        return [f"Threat (computed): {opp} has no serious threat at the moment."], None
    size = "decisive" if mate or net_opp >= 5 or gain >= 0.30 else "large" if net_opp >= 3 or gain >= 0.15 else "small"
    return [f"Threat (computed, size {size}): if {SIDE[board.turn]} did nothing, {opp} would play "
            f"{line_text(b, threat, plies=max(cut or LINE_MAX, 1))}."], size


def confirmed_trap(board, t, ai):
    """The trap (trap_move) only when Stockfish's line after it confirms the mark: it is at least TRAP_CONFIRM worse
    for the mover than the line after the recommended move, or it loses material (2 pawn units or more) or mates
    the mover. Toby marked some moves ? that Stockfish finds fine (49 of 132 demo traps); those are not called traps."""
    trap = trap_move(t)
    ln = ai.get("trap")
    if not trap or not ln:
        return None
    white = board.turn == chess.WHITE
    ref = ai.get("best") or ai.get("now")
    worse = (mover_wp(ref, white) or 0) - (mover_wp(ln, white) or 0) if ref and ref.get("wp") is not None else 0
    net, mated, _ = line_gain(board, ln)
    lost = -net if white else net
    if worse >= TRAP_CONFIRM or lost >= 2 or mated == board.turn:
        return trap
    return None


def shown_arrows(t):
    """The arrows the page draws (web/app.js boardShapes): the likeliest moves with p >= ARROW_MIN_P, at most ARROWS,
    plus every ! or !! move."""
    from . import constants as C
    moves = (t or {}).get("moves") or []
    shown = [m for m in moves if m["p"] >= C.ARROW_MIN_P][:C.ARROWS]
    shown += [m for m in moves if m.get("mark") in ("very_good", "excellent") and m not in shown]
    return shown


def width_word(p):
    return "thick" if p >= 0.5 else "medium" if p >= 0.1 else "thin"


def rating_share(curve, uci, rating):
    """(share at the grid rating nearest to rating, share at 2600) of a move in a "moves by rating" graph, or None."""
    if not curve or not rating:
        return None
    m = next((x for x in curve.get("moves") or [] if x["uci"] == uci), None)
    if not m:
        return None
    grid = curve["grid"]
    i = min(range(len(grid)), key=lambda k: abs(grid[k] - rating))
    j = grid.index(2600) if 2600 in grid else len(grid) - 1
    return grid[i], m["ps"][i], m["ps"][j]


def rating_text(curve, uci, rating):
    """'4% of players rated about 1800 choose it, 13% of 2600 players' when the difference is news, else None."""
    r = rating_share(curve, uci, rating)
    if not r or r[0] >= 2600 or abs(r[2] - r[1]) < RATING_GAP / 2:
        return None
    return f"{pct(r[1])} of players rated about {r[0]} choose it, {pct(r[2])} of players rated 2600"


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


def moment(g, ply, a, ai, threat_size=None):
    """(key, headline): what the text leads with, decided by the code so that the text and the marks agree. Key
    moments (a forced mate, a marked move, a big swing) get a longer text. Without one, the first news found by
    news(); without news, "No big change" and the text gives the computed SUMMARY."""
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
        b = best_option(prev) if prev else None
        if b and b["uci"] != g.moves[ply - 1]:
            return False, (f"Inaccuracy: {last} by {who}; {b['san']} was a little better. Say in a few words what "
                           f"{b['san']} would have done (from its line); do not say that {last} 'gives a little'.")
    found = news(g, ply, a, ai, threat_size)
    if found:
        return found
    wc, bc = g.clocks_before(ply)
    clk = wc if ply % 2 == 0 else bc
    if clk is not None and clk < 300:
        return False, f"Time trouble: {side(ply)} has under five minutes left."
    return False, (f"No big change: say first, in a few words, that {last} changed little (the reader may not have "
                   "seen earlier texts), then give the SUMMARY: who is better and why, and the main idea if there "
                   "is one, otherwise that several plans are possible.")


def news(g, ply, a, ai, threat_size=None):
    """(key, headline) of the first thing worth a headline in a position whose last move had no mark, or None: a
    threat, the only move, a minefield, a confirmed trap, a hidden strong move, a move strong players choose."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    stm, opp = SIDE[board.turn], SIDE[not board.turn]
    if threat_size in ("decisive", "large"):
        return threat_size == "decisive", (f"Threat: {opp} threatens something (see THREAT); say what and how {stm} "
                                           "can deal with it.")
    only = only_move(t)
    if only:
        return only["p"] < 0.5, (f"Only move: {stm} must find {only['san']}; every other move is clearly worse."
                                 + (" Few players at this level would find it." if only["p"] < 0.5 else ""))
    if (t.get("mine") or 0) >= DANGER:
        return False, (f"Danger: about {pct(t['mine'])} of players at this level would go wrong here. Name the natural "
                       "move that fails and the move that holds.")
    trap = confirmed_trap(board, t, ai)
    if trap and trap["p"] >= 0.20:
        return False, (f"Trap: the natural {trap['san']} ({pct(trap['p'])} of players choose it) is a mistake; say "
                       "what it allows.")
    for m in shown_arrows(t):
        if m.get("mark") in ("very_good", "excellent") and m["p"] < RARE:
            return False, (f"Hidden chance: {m['san']} is clearly stronger than what most players choose here; "
                           "say what it does.")
    rating = player_rating(g, t, board.turn) if ply >= RATING_MIN_PLY else None
    for m in shown_arrows(t):
        r = rating_share(ai.get("curve"), m["uci"], rating)
        if r and r[0] < 2600 and r[2] - r[1] >= RATING_GAP and m.get("mark") not in NEGATIVE:
            return False, (f"Strong players' move: {m['san']} is chosen by {pct(r[1])} of players rated about {r[0]} "
                           f"but {pct(r[2])} of players rated 2600; say what it does.")
    return None


def only_move(t):
    good = [m for m in (t or {}).get("moves") or [] if m.get("es") is not None]
    if len(good) < 2:
        return None
    good.sort(key=lambda m: -m["es"])
    return good[0] if good[0]["es"] - good[1]["es"] >= 0.20 else None


def player_rating(g, t, white):
    r = (t or {}).get("ratings")
    if r and len(r) == 2:
        return r[0] if white else r[1]
    return (g.white if white else g.black).get("elo")


def summary_lines(g, ply, a, ai):
    """Who is better and why, and the main idea or "several plans" (computed), for a position without news."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    out = []
    w_es = es_of(t["wdl"], True)
    if 1 - FAVOURED < w_es < FAVOURED:
        out.append("Standing: the practical chances are about even.")
    else:
        fav = chess.WHITE if w_es >= FAVOURED else chess.BLACK
        why = []
        m = material(board)
        diff = (m[True] - m[False]) * (1 if fav else -1)
        if diff >= 2:
            why.append(f"{SIDE[fav]} has more material (+{diff})")
        rw, rb = player_rating(g, t, True), player_rating(g, t, False)
        if rw and rb and ((rw - rb) if fav else (rb - rw)) >= 100:
            why.append(f"{SIDE[fav]} is rated {abs(rw - rb)} points higher")
        wc, bc = g.clocks_before(ply)
        mine, theirs = (wc, bc) if fav else (bc, wc)
        if theirs is not None and mine is not None and theirs < 1200 and theirs * 2 < mine:
            why.append(f"{SIDE[not fav]} has much less time ({clock_text(theirs)})")
        now = ai.get("now")
        if now and now.get("wp") is not None and 0.35 <= now["wp"] <= 0.65:
            why.append(f"with perfect play it is about level, but {SIDE[not fav]}'s position is harder to play")
        out.append(f"Standing: {SIDE[fav]} is clearly favoured in practice"
                   + (": " + "; ".join(why) + "." if why else " (no single reason in the facts; do not invent one)."))
    moves = sorted(t.get("moves") or [], key=lambda m: -m["p"])
    if moves and moves[0]["p"] >= MAIN_IDEA:
        out.append(f"Main idea: most players here play {move_name(board, moves[0]['san'])} "
                   f"({pct(moves[0]['p'])}); say what it does if the line shows it, in a few words.")
    elif moves:
        top = ", ".join(f"{m['san']} {pct(m['p'])}" for m in moves[:3])
        out.append(f"No single plan: the players split between several moves ({top}); say that several plans are "
                   "possible, without naming a favourite.")
    return out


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
    """The facts for the coach text of position ply: STORY, LAST MOVE, POSITION, THREAT, ARROWS ON THE BOARD, the
    line, PRACTICAL (with a SUMMARY when the position has no news), then the headline, the length and the icon.
    a: the position's analysis (Toby's final answer); ai: its Stockfish lines and graph (pipeline.coach_searches)."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    wtm = board.turn == chess.WHITE
    stm = SIDE[board.turn]
    wc, bc = g.clocks_before(ply)
    tl, size = threat_lines(board, ai.get("now"), ai["threat"]) if "threat" in ai else ([], None)
    key, head = moment(g, ply, a, ai, size)
    out = ["STORY",
           f"White: rated {g.white.get('elo') or 'unrated'}, clock {clock_text(wc)}. "
           f"Black: rated {g.black.get('elo') or 'unrated'}, clock {clock_text(bc)}. "
           f"Time control {g.base // 60} min + {g.inc} s per move.",
           f"{stm} to move, move {board.fullmove_number}."]
    clk = wc if wtm else bc
    left = max(15, 60 - board.fullmove_number)  # rough: classical games last about 60 moves
    if clk is not None and clk / left + g.inc < 50:
        out.append(f"Time: {stm} is short of time ({clock_text(clk)} for maybe {left} more moves).")
    if ply > 0:
        k = max(0, ply - RECENT_SHOWN)
        out.append("Last moves: " + sided(chess.Board(g.fens[k]), g.sans[k:ply]) + ".")

    line = ai.get("best") or ai.get("now")  # the line for the side to move: it starts with a move the arrows back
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
            s = f"{move_name(before, san)}: " + (f"chosen by {pct(m['p'])} of players at this level" if m
                                                 else off_list_text(pt))
            if v and v.get("mark"):
                s += f"; verdict {v['mark'].replace('_', ' ')} ({MARK_SIGN[v['mark']]})"
            out.append(s + ".")
            b = best_option(pt)
            if b and b["uci"] == uci:
                out.append(f"It was the best practical option {mover} had.")
            elif b and v and v.get("mark") in NEGATIVE:
                s = f"Better was {move_name(before, b['san'])} (chosen by {pct(b['p'])} of players at this level)"
                bl = ai.get("better")
                if bl:
                    net, mated, _ = line_gain(before, bl)
                    gain = net if before.turn == chess.WHITE else -net
                    if mated != before.turn and gain >= -1:  # a line that does not contradict the mark
                        s += f": {line_text(before, bl)}"
                out.append(s + ".")
        if line and played_mark(g, ply - 1) in NEGATIVE:
            net, mated, _ = line_gain(board, line)
            gain = net if wtm else -net
            if mated != board.turn and (gain >= 1 or mated is not None or (mover_wp(line, wtm) or 0) >= 0.5):
                out.append(f"How {san} can be punished (computed): {line_text(board, line)}.")
            else:
                out.append(f"How {san} can be punished: {move_name(board, line['san'])} (the line shows nothing "
                           "concrete; do not explain it).")

    out += ["", "POSITION", f"FEN: {g.fens[ply]}", position_text(board)]
    obj = objective_text(ai, t, wtm)
    if obj:
        out.append(obj)

    if tl:
        out += ["", "THREAT"] + tl

    out += ["", f"ARROWS ON THE BOARD (the moves for {stm} the reader sees; the mark is shown on the arrow, the width "
                "says how many players of this rating choose the move)"]
    rating = player_rating(g, t, board.turn) if ply >= RATING_MIN_PLY else None
    trap = confirmed_trap(board, t, ai)
    only = only_move(t)
    moves = t.get("moves") or []
    top = max(moves, key=lambda m: m["p"]) if moves else None
    for m in sorted(shown_arrows(t), key=lambda m: -m["p"]):
        mk = m.get("mark")
        s = (f"- {move_name(board, m['san'])}: " + (f"marked {MARK_SIGN[mk]} ({mk.replace('_', ' ')})" if mk
                                                    else "no mark") + f", {width_word(m['p'])} arrow; "
             f"chosen by {pct(m['p'])} of players at this level")
        rt = rating_text(ai.get("curve"), m["uci"], rating)
        if rt:
            s += f" ({rt})"
        roles = []
        if m is top:
            roles.append("the most common move")
        if only is not None and m["uci"] == only["uci"]:
            roles.append(f"the only move that keeps {stm}'s chances: every other move is clearly worse")
        if mk in ("very_good", "excellent"):
            roles.append("a strong move few players find" if m["p"] < RARE else "a strong move")
        if trap is not None and m["uci"] == trap["uci"]:
            roles.append("a trap" + (f". What follows: {line_text(board, ai['trap'])}" if ai.get("trap") else ""))
        elif mk in NEGATIVE:
            roles.append("do not recommend it" + ("" if mk == "inaccuracy" else
                                                   "; the lines do not show why it fails, so do not explain why"))
        out.append(s + (": " + "; ".join(roles) if roles else "") + ".")
    if only is not None and not any(m["uci"] == only["uci"] for m in shown_arrows(t)):
        out.append(f"- {move_name(board, only['san'])} (no arrow): the only move that keeps {stm}'s chances.")
    if line and not (ply > 0 and played_mark(g, ply - 1) in NEGATIVE):
        out.append(f"Line after {move_name(board, line['san'])} with perfect play (computed): {line_text(board, line)}.")

    out += ["", "PRACTICAL",
            f"Practical chances for these two players with these clocks: White wins {pct(t['wdl'][0])}, "
            f"draw {pct(t['wdl'][1])}, Black wins {pct(t['wdl'][2])}."]
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and max(abs(x - y) for x, y in zip(prev["wdl"], t["wdl"])) >= 0.10:
        out.append("They changed a lot with the last move.")
    if head.startswith(("No big change", "Time trouble")):
        out += ["", "SUMMARY (computed)"] + summary_lines(g, ply, a, ai)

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
    trap = confirmed_trap(chess.Board(g.fens[ply]), t, ai)
    if trap and trap["p"] >= 0.20:
        return "🪤"
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and t.get("wdl"):
        w = (ply - 1) % 2 == 0
        if es_of(prev["wdl"], w) < 0.30 and es_of(t["wdl"], w) - es_of(prev["wdl"], w) >= 0.10:
            return "🛟"
    return None
