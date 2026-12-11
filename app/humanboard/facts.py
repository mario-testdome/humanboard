"""The facts an AI coach text is written from (the language layer: the code reads the chess, the model only tells it).

Everything comes from Toby's analysis (marks, how often players choose a move, practical chances) and from at most
four Stockfish lines searched for this text (pipeline.coach_searches): the line from the position, the opponent's
threat (the side to move passing), the line after the better option the last move missed, and the line after a trap.
python-chess only translates those lines into their outcome (mate, material won, a promotion) and lists the pieces;
the code gives no one-move facts of its own (no "attacks X", no lists of checks or captures, except that the last
move's capture can be taken back), and no engine numbers: the objective state is given in words, and only where it
differs from the practical one.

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

Version 4 (11. 12. 2026): the shape of a text follows the importance of the moment (form: key, event, note, quiet;
moment()), and the texts remember: who is better is said again only when it changed (STANDING memory, kept in the
text's entry), a move the player keeps passing on is told as a pattern (skip_pattern), the reader's earlier texts are
given so that they are not repeated, and the opening is named from the Lichess opening table (openings.py). The icon
comes from the code only (icon_hint), never from the model.

Version 4.1 (11. 12. 2026): a clock threshold is news only the first time that player's clock drops below it (the
increment lifts it back above); a quiet text gets the main idea as what the move does (from its line), never how
popular it is, and a decided game gets "what the winning side needs to finish"; a run of misses is told as a run
("Another miss"); the facts never talk about arrows (the moves are LIKELY MOVES, a move outside them is "a move few
players at this level see"); a punishing line without an outcome is not given as one.

Version 4.2 (11. 12. 2026), general rules for every form:
- G1: the texts name moves without numbers (the facts keep them, so the model knows the order); a run of one side's
  moves is joined with "then" (llm.MOVE_NUMBER is checked after the call, a warning in the log only).
- G3: a move of the side to move in a line or a plan is tagged "(likely move)" or "(a move few players at this level
  see)"; deeper moves of a line need no tag.
- G4: "decided" only with a reason on the board (DECIDED_MATERIAL, DECIDED_WP or a mate), never from the rating or
  the clock alone.
- G5: openings only from the table, without ECO codes: the full name, else the last named one, else its family.
- G6: every text keeps content keys ("said": {key: what}); what one of the newest EARLIER texts already said is
  marked "Already said recently" (a quiet text moves on to its next topic, a key or event text keeps its headline
  and explains it in one sentence).
Quiet texts get one topic chosen by the code (quiet_topics): Decided, Opening, Plan; the plan is a main idea only
when the most common move is MAIN_RATIO times as common as the next one, else two plans or "several plans".
"""
import re

import chess

from . import openings
from .features import NEGATIVE, best_option

PV = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
SIDE = {chess.WHITE: "White", chess.BLACK: "Black"}
LINE_MIN, LINE_MAX = 4, 8  # plies of a line given to the model
RECENT_SHOWN = 6           # plies of the move list given as moves
FORMS = ("key", "event", "note", "quiet")  # the shape of a text, from the most to the least important moment
WORDS = {"key": 75, "event": 35, "note": 20, "quiet": 25}  # at most this many words
QUIET_OPENING_WORDS = 40   # a quiet text in the opening may take two sentences
TIME_STEPS = (30, 60, 120, 300)  # s: crossing one of these on the clock is a "Time trouble" event
TIME_WORDS = {30: "30 seconds", 60: "one minute", 120: "two minutes", 300: "five minutes"}
STANDING_MEMORY = 10       # plies: who is better is not said again while it is unchanged within this many plies
SKIP_PATTERN = 3           # passing on the same best option this many turns in a row is a pattern
EARLIER = 2                # earlier texts given (the newest ones of the last EARLIER_PLIES plies)
EARLIER_PLIES = 4
OPENING_MAX_PLY = 30       # the opening is named up to this ply ...
OPENING_AFTER = 4          # ... and this many plies after the game left the named lines
OPENING_NEXT = 4           # named continuations given at most
SWING = 0.15               # a change in the mover's practical chances this big is a key moment even without a mark
TRAP_P = 0.08              # a ? or ?? move chosen by at least this many players is a trap
TRAP_CONFIRM = 0.10        # ... and only if Stockfish's line after it is this much worse (0..1) for the mover
DANGER = 0.30              # chance the mover goes wrong (Toby's minefield) worth a headline
RARE = 0.15                # a ! or !! move fewer players than this choose is a hidden chance
RATING_GAP = 0.20          # a move this much more (or less) common at 2600 than at the players' rating is news
RATING_MIN_PLY = 16        # ... but not in the opening, where it only tells repertoires apart
FAVOURED = 0.65            # practical chances (expected score) at which one side is "clearly favoured"
MAIN_RATIO = 1.5           # the most common move is the main idea when this many times as common as the next one
PLAN_MIN_P = 0.10          # without a main idea, moves at least this common are the plans (two named, 3+ "several")
DECIDED = 0.90             # practical chances at which the game is decided ...
DECIDED_MATERIAL = 3       # ... but only with a reason on the board: this much more material,
DECIDED_WP = 0.90          # ... or winning with perfect play (Stockfish), or a forced mate
UNSEEN = "a move few players at this level see"  # a move outside LIKELY MOVES (never "not shown by the arrows")
LIKELY = "likely move"     # the tag of a move of the side to move that is among LIKELY MOVES (G3)
ORDINAL = {3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth"}
MARK_SIGN = {"blunder": "??", "mistake": "?", "inaccuracy": "?!", "very_good": "!", "excellent": "!!"}
# The icons a text may start with, only after a move without a mark (the mark shown above the text already says
# blunder, mistake or great find) and only in key and event texts: things the marks cannot say. The code chooses it
# (icon_hint); every emoji the model writes is removed (finish()).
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


def unseen_note(t, uci):
    """' (a move few players at this level see)' for a move outside the likely moves (the arrows), else ''."""
    return "" if any(m["uci"] == uci for m in shown_arrows(t)) else f" ({UNSEEN})"


def move_tag(t, uci):
    """G3: ' (likely move)' or ' (a move few players at this level see)' for a move of the side to move."""
    return unseen_note(t, uci) or f" ({LIKELY})"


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


def finish(texts, icon=None):
    """The model's texts as shown: every emoji removed, curly apostrophes made straight, and the code's icon (or
    none) put first in every language."""
    out = {}
    for lang, s in texts.items():
        s = " ".join(EMOJI.sub("", s).split()).replace("’", "'").replace("‘", "'")
        out[lang] = f"{icon} {s}" if icon else s
    return out


def es_of(wdl, white):
    return (wdl[0] if white else wdl[2]) + wdl[1] / 2


def move_label(g, p):
    """'14...Bd7': move p with its number."""
    return f"{p // 2 + 1}{'.' if p % 2 == 0 else '...'}{g.sans[p]}"


def moment(g, ply, a, ai, threat_size=None):
    """(form, headline): what the text leads with and how long it is, decided by the code so that the text and the
    marks agree. form (FORMS): key (a forced mate, a ?, ?? or ! move, a big swing, a decisive threat, a hard only
    move), event (other news: news(), a clock crossing a threshold, the start, a Miss by a ? move), note (a ?!
    move: what the better move would have done; no headline) or quiet (nothing new: no headline, the computed
    SUMMARY). For a quiet text the headline is "No big change"."""
    return moment_said(g, ply, a, ai, threat_size)[:2]


def moment_said(g, ply, a, ai, threat_size=None):
    """(form, headline, said): moment() and the content of its headline as {key: what} (G6), or None when the
    headline cannot repeat (a mark, a swing, the start, a clock threshold)."""
    form, head = _moment(g, ply, a, ai, threat_size)
    board = chess.Board(g.fens[ply])
    stm = SIDE[board.turn]
    said = None
    if head.endswith("has a forced mate."):
        said = {f"mate:{head.split()[0]}": f"{head.split()[0]}'s forced mate"}
    elif head.startswith("Inaccuracy:"):
        b = best_option((g.analysis.get(ply - 1) or {}).get("toby") or {"moves": []})
        said = {f"skip:{b['uci']}": f"that {SIDE[not board.turn]} did not play {b['san']}"} if b else None
    elif head.startswith("Threat:") and ai.get("threat"):
        said = threat_said(ai["threat"])
    elif head.startswith(("Only move:", "Trap:", "Hidden chance:", "Strong players' move:")):
        t = a["toby"]
        kind = head.split(":")[0]
        m = (only_move(t) if kind == "Only move" else
             confirmed_trap(board, t, ai) if kind == "Trap" else
             next((x for x in shown_arrows(t) if move_name(board, x["san"]) in head), None))
        if m:
            said = {f"{kind.lower()}:{m['uci']}": f"the {kind.lower()} {m['san']}"}
    elif head.startswith("Danger:"):
        said = {f"danger:{stm}": f"the danger that {stm} goes wrong here"}
    return form, head, said


def threat_said(threat):
    """{key: what} of a threat line (G6): its first move and the square of its first capture (or mate)."""
    uci = threat.get("pvUci") or []
    if not uci or not threat.get("fen"):
        return None
    b = chess.Board(threat["fen"])
    target = "none"
    for u in uci[:LINE_MAX]:
        mv = chess.Move.from_uci(u)
        if mv not in b.legal_moves:
            break
        if b.is_capture(mv):
            target = chess.square_name(mv.to_square)
            break
        b.push(mv)
        if b.is_checkmate():
            target = "mate"
            break
    san = (threat.get("pv") or ["?"])[0]
    return {f"threat:{uci[0]}:{target}": f"the threat {san}" + (f" (aimed at {target})" if len(target) == 2 else "")}


def _moment(g, ply, a, ai, threat_size=None):
    now = ai.get("now") or {}
    side = lambda p: "White" if p % 2 == 0 else "Black"
    if now.get("mate") is not None and abs(now["mate"]) <= 5:
        return "key", f"{'White' if now['mate'] > 0 else 'Black'} has a forced mate."
    if ply == 0:
        return "event", "The game starts: say what kind of game to expect from the ratings and clocks."
    last = move_label(g, ply - 1)
    mark = played_mark(g, ply - 1)
    who = side(ply - 1)
    if mark in ("blunder", "mistake") and ply >= 2 and played_mark(g, ply - 2) in ("blunder", "mistake"):
        run = miss_run(g, ply)
        if run <= 2:
            miss = f"Miss: {side(ply - 2)} had just gone wrong, and {last} by {who} does not punish it."
        else:  # a chain of misses: told as a chain, briefly, without repeating "off the hook"
            miss = (f"Another miss: {last} by {who} does not punish it either; that is the {ORDINAL.get(run, f'{run}th')} "
                    "costly move in a row. At most two sentences in all; do not say \"off the hook\".")
        return ("key", miss) if mark == "blunder" else ("event", miss + " No exclamation mark.")
    if mark == "blunder":
        return "key", f"Blunder: {last} by {who}."
    if mark == "mistake":
        return "key", f"Mistake: {last} by {who}."
    if mark == "excellent":
        return "key", f"Excellent move: {last} by {who}, far better than players of this rating usually manage here."
    if mark == "very_good":
        return "key", f"Very good move: {last} by {who}, clearly better than players of this rating usually manage here."
    t, prev = a["toby"], (g.analysis.get(ply - 1) or {}).get("toby")
    if prev and prev.get("wdl"):
        d = es_of(t["wdl"], (ply - 1) % 2 == 0) - es_of(prev["wdl"], (ply - 1) % 2 == 0)
        if abs(d) >= SWING:
            return "key", (f"Big swing: after {last}, {who}'s practical chances went {'up' if d > 0 else 'down'} a lot "
                           "(the clocks, or a position that is hard for the opponent).")
    if mark == "inaccuracy":
        b = best_option(prev) if prev else None
        if b and b["uci"] != g.moves[ply - 1]:
            pat = skip_pattern(g, ply)
            bn = move_name(chess.Board(g.fens[ply - 1]), b["san"])
            if pat and pat["uci"] == b["uci"]:
                return "note", (f"Inaccuracy: {last} by {who} again passes on {bn}. Say in one sentence that {who} "
                                f"once more did not play {b['san']} and what it would have done (from its line).")
            return "note", (f"Inaccuracy: {last} by {who}; {bn} was a little better. Say in one sentence what "
                            f"{b['san']} would have done (from its line); do not say that {last} 'gives a little'.")
    found = news(g, ply, a, ai, threat_size)
    if found:
        return found
    crossed = time_crossed(g, ply)
    if crossed:
        return "event", f"Time trouble: {side(ply)} has under {TIME_WORDS[crossed]} left."
    return "quiet", "No big change"


def miss_run(g, ply):
    """How many moves in a row, ending with the last one (ply-1), were marked ? or ??."""
    n, p = 0, ply - 1
    while p >= 0 and played_mark(g, p) in ("blunder", "mistake"):
        n, p = n + 1, p - 1
    return n


def time_crossed(g, ply):
    """The smallest of TIME_STEPS the clock of the side to move has just dropped below for the first time in the game
    (every earlier clock of that side >= T > clock now), or None. Stateless: the increment lifting the clock back above
    T and the next move taking it below again is no news."""
    if ply < 1:
        return None
    i = ply % 2
    own = [c for p, c in enumerate(g.clocks[:ply]) if p % 2 == i and c is not None]
    if not own:
        return None
    now, low = own[-1], min([float(g.base)] + own[:-1])
    return next((s for s in TIME_STEPS if low >= s > now), None)


def news(g, ply, a, ai, threat_size=None):
    """(form, headline) of the first thing worth a headline in a position whose last move had no mark, or None: a
    threat, the only move, a minefield, a confirmed trap, a hidden strong move, a move strong players choose. A
    decisive threat and an only move few players find are key moments, the rest events."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    stm, opp = SIDE[board.turn], SIDE[not board.turn]
    if threat_size in ("decisive", "large"):
        return ("key" if threat_size == "decisive" else "event"), (
            f"Threat: {opp} threatens something (see THREAT); say what and how {stm} can deal with it.")
    only = only_move(t)
    if only:
        return ("key" if only["p"] < 0.5 else "event"), (
            f"Only move: {stm} must find {move_name(board, only['san'])}; every other move is clearly worse."
            + (" Few players at this level would find it." if only["p"] < 0.5 else ""))
    if (t.get("mine") or 0) >= DANGER:
        return "event", (f"Danger: about {pct(t['mine'])} of players at this level would go wrong here. Name the "
                         "natural move that fails and the move that holds.")
    trap = confirmed_trap(board, t, ai)
    if trap and trap["p"] >= 0.20:
        return "event", (f"Trap: the natural {move_name(board, trap['san'])} ({pct(trap['p'])} of players choose it) "
                         "is a mistake; say what it allows.")
    for m in shown_arrows(t):
        if m.get("mark") in ("very_good", "excellent") and m["p"] < RARE:
            return "event", (f"Hidden chance: {move_name(board, m['san'])} is clearly stronger than what most players "
                             "choose here; say what it does.")
    rating = player_rating(g, t, board.turn) if ply >= RATING_MIN_PLY else None
    for m in shown_arrows(t):
        r = rating_share(ai.get("curve"), m["uci"], rating)
        if r and r[0] < 2600 and r[2] - r[1] >= RATING_GAP and m.get("mark") not in NEGATIVE:
            return "event", (f"Strong players' move: {move_name(board, m['san'])} is chosen by {pct(r[1])} of players "
                             f"rated about {r[0]} but {pct(r[2])} of players rated 2600; say what it does.")
    return None


def skip_pattern(g, ply):
    """A move the side that just moved keeps passing on: its best option (the same move, uci) in each of its last
    turns (ply-1, ply-3, ...) that it did not play, at least SKIP_PATTERN turns in a row, and still legal for it.
    {uci, san, side, n, since} (since: the move number of the first of these turns) or None."""
    if ply < 1:
        return None
    t = (g.analysis.get(ply - 1) or {}).get("toby")
    b = best_option(t) if t and t.get("final") else None
    if not b or b["uci"] == g.moves[ply - 1]:
        return None
    n, p, first = 0, ply - 1, None
    while p >= 0:
        tp = (g.analysis.get(p) or {}).get("toby")
        bp = best_option(tp) if tp and tp.get("final") else None
        if not bp or bp["uci"] != b["uci"] or g.moves[p] == b["uci"]:
            break
        n, first, p = n + 1, p, p - 2
    if n < SKIP_PATTERN:
        return None
    now = chess.Board(g.fens[ply])
    if not now.is_check():  # the mover could still play it next turn
        now.push(chess.Move.null())
        if chess.Move.from_uci(b["uci"]) not in now.legal_moves:
            return None
    return {"uci": b["uci"], "san": b["san"], "side": SIDE[(ply - 1) % 2 == 0], "n": n, "since": first // 2 + 1}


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


def standing(g, ply, a, ai):
    """(key, line): who is better in practice and why. key: "even", or the favoured side and the kinds of reasons
    (material, rating, clock, objective), e.g. "White:clock,material", so that an unchanged standing is not told
    again (standing memory)."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    w_es = es_of(t["wdl"], True)
    if 1 - FAVOURED < w_es < FAVOURED:
        return "even", "Standing: the practical chances are about even."
    fav = chess.WHITE if w_es >= FAVOURED else chess.BLACK
    why, kinds = [], []
    m = material(board)
    diff = (m[True] - m[False]) * (1 if fav else -1)
    if diff >= 2:
        why.append(f"{SIDE[fav]} has more material (+{diff})")
        kinds.append("material")
    rw, rb = player_rating(g, t, True), player_rating(g, t, False)
    if ply >= RATING_MIN_PLY and rw and rb and ((rw - rb) if fav else (rb - rw)) >= 100:
        why.append(f"{SIDE[fav]} is rated {abs(rw - rb)} points higher")
        kinds.append("rating")
    wc, bc = g.clocks_before(ply)
    mine, theirs = (wc, bc) if fav else (bc, wc)
    if theirs is not None and mine is not None and theirs < 1200 and theirs * 2 < mine:
        why.append(f"{SIDE[not fav]} has much less time ({clock_text(theirs)})")
        kinds.append("clock")
    now = ai.get("now")
    # in the opening a level position "harder to play" is only the rating gap in other words (v4.2: not given there)
    if ply >= RATING_MIN_PLY and now and now.get("wp") is not None and 0.35 <= now["wp"] <= 0.65:
        why.append(f"with perfect play it is about level, but {SIDE[not fav]}'s position is harder to play")
        kinds.append("objective")
    key = f"{SIDE[fav]}:{','.join(sorted(kinds))}"
    return key, (f"Standing: {SIDE[fav]} is clearly favoured in practice"
                 + (": " + "; ".join(why) + "." if why else " (no single reason in the facts; do not invent one)."))


def earlier_standing(g, ply):
    """The standing key stored with the newest earlier text within STANDING_MEMORY plies, or None."""
    for p in range(ply - 1, max(-1, ply - 1 - STANDING_MEMORY), -1):
        s = ((g.analysis.get(p) or {}).get("llm") or {}).get("standing")
        if s:
            return s
    return None


def recent_said(g, ply):
    """{key: what} of the content the newest EARLIER texts within EARLIER_PLIES plies said (G6)."""
    out, n = {}, 0
    for p in range(ply - 1, max(-1, ply - 1 - EARLIER_PLIES), -1):
        e = (g.analysis.get(p) or {}).get("llm") or {}
        if e.get("text"):
            out.update(e.get("said") or {})
            n += 1
        if n >= EARLIER:
            break
    return out


def game_said(g, ply):
    """{key: what} of everything the texts of this game before ply said (an opening name is told once)."""
    out = {}
    for p in range(ply):
        out.update(((g.analysis.get(p) or {}).get("llm") or {}).get("said") or {})
    return out


def main_move(t):
    """The position's main idea (Q2): the most common likely move, when it has no ?!, ? or ?? mark, at least
    PLAN_MIN_P of players choose it and it is at least MAIN_RATIO times as common as the next one; or None."""
    shown = sorted(shown_arrows(t), key=lambda m: -m["p"])
    if not shown:
        return None
    top = shown[0]
    if top.get("mark") in NEGATIVE or top["p"] < PLAN_MIN_P:
        return None
    if len(shown) > 1 and top["p"] < MAIN_RATIO * shown[1]["p"]:
        return None
    return top


def main_line(ai, uci):
    """The searched line that starts with move uci (main idea, best option or Stockfish's own line), or None."""
    for k in ("main", "best", "now"):
        ln = ai.get(k)
        if ln and (ln.get("uci") or (ln.get("pvUci") or [None])[0]) == uci:
            return ln
    return None


def plan_topic(board, t, ai):
    """The Plan topic of a quiet text: the main idea with its line, two plans as equals, or several plans."""
    stm = SIDE[board.turn]
    m = main_move(t)
    if m:
        ln = main_line(ai, m["uci"])
        s = f"Main idea: {move_name(board, m['san'])} ({LIKELY})"
        if ln:
            s += (f"; its line with perfect play (computed): {line_text(board, ln)}. Say in a few words what it does "
                  f"or aims at, from this line; later moves of {stm} from the line may follow, joined with \"then\" "
                  f"(\"{stm} can play X, then Y\"), never the opponent's replies as {stm}'s plan.")
        else:
            s += ". Say in a few plain words what it aims at; no tactics and no lines of your own."
        return {"key": f"plan:{m['uci']}", "what": f"{stm}'s plan {m['san']}", "lines": [s]}
    plans = [x for x in sorted(shown_arrows(t), key=lambda m: -m["p"])
             if x.get("mark") not in NEGATIVE and x["p"] >= PLAN_MIN_P]
    if len(plans) == 2:
        x, y = plans
        return {"key": "plan:" + ",".join(sorted((x["uci"], y["uci"]))), "what": f"{stm}'s two plans {x['san']} and "
                f"{y['san']}", "lines": [f"Two plans: {move_name(board, x['san'])} and {move_name(board, y['san'])} "
                                         f"(both {LIKELY}s), about equally common. Name both as equal options, a few "
                                         "plain words each, without favouring either."]}
    if not (t or {}).get("moves"):
        return None
    return {"key": f"plan:several:{stm}", "what": f"that {stm} has several plans",
            "lines": [f"Several plans: players at this level split between several moves; say in your own words that "
                      f"{stm} has a free choice of plans, without naming any move. Word it differently from the "
                      "EARLIER TEXTS and from any stock phrase, in one short sentence. Where it fits, add one plain "
                      "reason the position is open (e.g. both sides still developing, a closed center, many pieces "
                      "on the board), only if the facts here support it; nothing else new."]}


def quiet_topics(g, ply, a, ai, recent):
    """The topics a quiet text may take, in order (Q1): Decided, Opening (only while the opening is named, its name
    not told yet in this game and no opening text among the newest earlier ones), Plan. Each {name, key, what,
    lines}."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    out = []
    dec = decided(g, ply, t, ai)
    if dec:
        side, why = dec
        out.append({"name": "decided", "key": f"decided:{side}", "what": f"that {side} is winning",
                    "lines": [f"Decided: {side} is winning in practice ({why}). Say in one sentence why the game is "
                              "as good as decided (the material or the position, plus the clock if it is given); no "
                              "lines and no moves."]})
    if not any(k.startswith("opening:") for k in recent):
        op = opening_info(g, ply, t, game_said(g, ply))
        if op:
            out.append({"name": "opening", **op})
    pl = plan_topic(board, t, ai)
    if pl:
        out.append({"name": "plan", **pl})
    return out


def summary_lines(g, ply, a, ai):
    """(lines, standing key or None, topic or None): who is better and why (only when it changed: standing memory)
    and the one topic of the quiet text (quiet_topics): the first one the newest earlier texts did not say; when
    they said all of them, the first one, to be said with "still". The standing key is returned only when told."""
    board = chess.Board(g.fens[ply])
    key, sline = standing(g, ply, a, ai)
    told = key != earlier_standing(g, ply)
    out = [sline if told else "Standing: unchanged; do not say who is better."]
    recent = recent_said(g, ply)
    topics = quiet_topics(g, ply, a, ai, recent)
    pick = next((x for x in topics if x["key"] not in recent), None)
    if pick is None and topics:
        pick = topics[0]
        out.append(f"Already said recently: {pick['what']}; say \"still\" in a few words.")
    if pick:
        out.append(f"Topic: {pick['name'].capitalize()}.")
        out += pick["lines"]
    if pick and pick["name"] != "opening":
        out.append(f"{SIDE[board.turn]} is to move: the topic is about {SIDE[board.turn]}'s moves only.")
    return out, (key if told else None), pick


def decided(g, ply, t, ai=None):
    """(side, reasons) when one side's practical chances are at least DECIDED and the board gives a reason (G4):
    DECIDED_MATERIAL more material, winning with perfect play (DECIDED_WP) or a forced mate. Never the rating or the
    clock alone; the opponent's short clock is added to a board reason. None otherwise."""
    if not t.get("wdl"):
        return None
    now = (ai or {}).get("now") or {}
    for white in (True, False):
        if es_of(t["wdl"], white) < DECIDED:
            continue
        why = []
        m = material(chess.Board(g.fens[ply]))
        diff = (m[True] - m[False]) * (1 if white else -1)
        if diff >= DECIDED_MATERIAL:
            why.append(f"{diff} pawn units more material")
        if now.get("mate") is not None and (now["mate"] > 0) == white:
            why.append(f"a forced mate for {SIDE[white]}")
        elif now.get("wp") is not None and (now["wp"] if white else 1 - now["wp"]) >= DECIDED_WP:
            why.append(f"with perfect play {SIDE[white]} is winning")
        if not why:
            return None
        wc, bc = g.clocks_before(ply)
        mine, theirs = (wc, bc) if white else (bc, wc)
        if theirs is not None and theirs < 600 and (mine is None or theirs < mine):
            why.append(f"{SIDE[not white]} has only {clock_text(theirs)} left")
        return SIDE[white], "; ".join(why)
    return None


def opening_info(g, ply, t, said=None):
    """The Opening topic (G5) or None: {key, what, lines}. The opening table names the position, or one of the last
    OPENING_AFTER plies (up to OPENING_MAX_PLY): its full name, or the family (the part before ":") when that full
    name was told already in this game (said); None when both were. The named continuations are the likely moves
    of the side to move that lead to a named position. No ECO codes."""
    if ply > OPENING_MAX_PLY:
        return None
    found = None
    for p in range(ply, max(-1, ply - 1 - OPENING_AFTER), -1):
        nm = openings.name(chess.Board(g.fens[p]))
        if nm:
            found = (p, nm[1])
            break
    if not found:
        return None
    p, full = found
    said = said or {}
    family = full.split(":")[0].strip()
    name = next((n for n in (full, family) if f"opening:{n}" not in said), None)
    if name is None:
        return None
    s = f"OPENING (from the opening table; name no other opening or variation): {name}"
    if name != full:
        s += " (the opening family)"
    if p < ply:
        s += f"; the game left the named lines with {move_name(chess.Board(g.fens[p]), g.sans[p])}"
    out = [s + "."]
    board = chess.Board(g.fens[ply])
    nxt = []
    for m in sorted(shown_arrows(t), key=lambda m: -m["p"]):
        if m.get("mark") in NEGATIVE:
            continue
        b = board.copy()
        mv = chess.Move.from_uci(m["uci"])
        if mv not in b.legal_moves:
            continue
        b.push(mv)
        nm = openings.name(b)
        if nm:
            nxt.append(f"{move_name(board, m['san'])} ({LIKELY}) -> {nm[1]}")
        if len(nxt) >= OPENING_NEXT:
            break
    if nxt:
        out.append("Named continuations: " + "; ".join(nxt) + ".")
    out.append("Say the name exactly as given and its general idea in one sentence (general knowledge of that named "
               "opening only, no concrete claims beyond the facts)" + (", then the named continuations" if nxt else "")
               + ".")
    return {"key": f"opening:{name}", "what": f"the opening name ({name})", "lines": out}


def opening_lines(g, ply, t):
    """The OPENING lines (opening_info) as told the first time, [] when the position is not in the opening."""
    op = opening_info(g, ply, t)
    return op["lines"] if op else []


def earlier_texts(g, ply):
    """[(label, English text)] of the newest EARLIER texts in the last EARLIER_PLIES plies, oldest first."""
    out = []
    for p in range(ply - 1, max(-1, ply - 1 - EARLIER_PLIES), -1):
        e = (g.analysis.get(p) or {}).get("llm") or {}
        if e.get("text"):
            label = f"after {move_label(g, p - 1)}" if p > 0 else "at the start"
            out.append((label, e["text"]))
        if len(out) >= EARLIER:
            break
    return out[::-1]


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
    """The facts text for the coach text of position ply (brief()["text"])."""
    return brief(g, ply, a, ai)["text"]


FORM_TASK = {
    "key": "Form: KEY. The headline, then up to two short sentences; at most 75 words.",
    "event": "Form: EVENT. The headline, then one reason; at most 35 words.",
    "note": ("Form: NOTE. One sentence, at most 20 words, no headline, no exclamation mark and no percentage: what the "
             "better move would have done."),
}
CHAIN_TASK = "Form: {}. The headline and at most one more short sentence; at most 35 words."  # Another miss


def brief(g, ply, a, ai):
    """Everything the coach text of position ply is written from: {text, form, icon, standing, said}.
    text: STORY, LAST MOVE, POSITION, OPENING, THREAT, LIKELY MOVES (the arrows), the line, PRACTICAL (with a SUMMARY in a
    quiet text), EARLIER TEXTS, then the headline and the form (moment()). icon: the icon the code puts first (key and
    event texts only), or None. standing: the standing key told in a quiet text (kept with the text), or None.
    said: {content key: what} of what the text says (G6, kept with the text), or None.
    a: the position's analysis (Toby's final answer); ai: its Stockfish lines and graph (pipeline.coach_searches)."""
    t = a["toby"]
    board = chess.Board(g.fens[ply])
    wtm = board.turn == chess.WHITE
    stm = SIDE[board.turn]
    wc, bc = g.clocks_before(ply)
    tl, size = threat_lines(board, ai.get("now"), ai["threat"]) if "threat" in ai else ([], None)
    form, head, hsaid = moment_said(g, ply, a, ai, size)
    recent = recent_said(g, ply)
    said = dict(hsaid or {})  # what this text says (G6), kept with it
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
        mv = chess.Move.from_uci(uci)
        if before.is_capture(mv) and t.get("moves"):
            top = max(t["moves"], key=lambda m: m["p"])
            back = chess.Move.from_uci(top["uci"])
            if back.to_square == mv.to_square and board.is_capture(back):
                out.append(f"{mover} captured on {chess.square_name(mv.to_square)}; the usual answer is to take back "
                           f"with {move_name(board, top['san'])}" + (", which also answers the check"
                                                                     if board.is_check() else "") + ".")
        pat = skip_pattern(g, ply)
        if pat:
            pk = f"skip:{pat['uci']}"
            if pk in recent:
                out.append(f"Pattern: {pat['side']} again did not play {pat['san']}; already said recently, do not "
                           "repeat it.")
            else:
                out.append(f"Pattern: {pat['side']} has passed on {pat['san']} for {pat['n']} moves in a row (since "
                           f"move {pat['since']}); say it once as a pattern, not as fresh advice.")
                said[pk] = f"that {pat['side']} keeps passing on {pat['san']}"
        if line and played_mark(g, ply - 1) in NEGATIVE:
            _, mated, _ = line_gain(board, line)
            # material won counted from before the last move: taking back what it just captured punishes nothing
            _, end = walk(board, line["pvUci"])
            diff = lambda b: material(b)[True] - material(b)[False]
            gain = (diff(end) - diff(before)) * (1 if wtm else -1)
            o, _, _ = line_outcome(board, line["pvUci"], line.get("cp"), line.get("mate"))
            first = line.get("uci") or (line.get("pvUci") or [None])[0]
            unseen = move_tag(t, first) if first else ""
            if mated != board.turn and (gain >= 1 or mated is not None or (o and gain >= 0 and not o.startswith(("White wins", "Black wins")))):
                out.append(f"How {san} can be punished (computed){unseen}: {line_text(board, line)}.")
            else:
                out.append(f"How {san} can be punished: {move_name(board, line['san'])} ("
                           + (f"{unseen[2:-1]}; " if unseen else "") + "the line shows nothing concrete; do not "
                           "explain it).")

    out += ["", "POSITION", f"FEN: {g.fens[ply]}", position_text(board)]
    obj = objective_text(ai, t, wtm)
    if obj:
        out.append(obj)

    if tl:
        out += ["", "THREAT"] + tl

    out += ["", f"LIKELY MOVES (the moves players of this rating most often choose for {stm}, with their marks)"]
    rating = player_rating(g, t, board.turn) if ply >= RATING_MIN_PLY else None
    trap = confirmed_trap(board, t, ai)
    only = only_move(t)
    moves = t.get("moves") or []
    top = max(moves, key=lambda m: m["p"]) if moves else None
    for m in sorted(shown_arrows(t), key=lambda m: -m["p"]):
        mk = m.get("mark")
        s = (f"- {move_name(board, m['san'])}: " + (f"marked {MARK_SIGN[mk]} ({mk.replace('_', ' ')})" if mk
                                                    else "no mark") + f"; chosen by {pct(m['p'])} of players at this level")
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
        out.append(f"- {move_name(board, only['san'])} ({UNSEEN}): the only move that keeps {stm}'s chances.")
    if line and form != "quiet" and not (ply > 0 and played_mark(g, ply - 1) in NEGATIVE):
        first = line.get("uci") or (line.get("pvUci") or [None])[0]
        out.append(f"Line after {move_name(board, line['san'])}{move_tag(t, first) if first else ''} with perfect "
                   f"play (computed): {line_text(board, line)}.")

    out += ["", "PRACTICAL",
            f"Practical chances for these two players with these clocks: White wins {pct(t['wdl'][0])}, "
            f"draw {pct(t['wdl'][1])}, Black wins {pct(t['wdl'][2])}."]
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and max(abs(x - y) for x, y in zip(prev["wdl"], t["wdl"])) >= 0.10:
        out.append("They changed a lot with the last move.")
    told, pick = None, None
    if form == "quiet":
        lines, told, pick = summary_lines(g, ply, a, ai)
        out += ["", "SUMMARY (computed)"] + lines
        if pick:
            said[pick["key"]] = pick["what"]

    earlier = earlier_texts(g, ply)
    if earlier:
        out += ["", "EARLIER TEXTS (the reader may not have seen them)"]
        out += [f"- {label}: \"{' '.join(EMOJI.sub('', s).split())}\"" for label, s in earlier]

    out.append("")
    if form in FORM_TASK:
        out.append(("Task" if form == "note" else "Headline (what the first sentence names)") + f": {head}")
        out.append(CHAIN_TASK.format(form.upper()) if head.startswith("Another miss") else FORM_TASK[form])
        again = [w for k, w in (hsaid or {}).items() if k in recent]
        if again:
            out.append(f"Already said recently: {again[0]}; " + (
                "say it in a few words with \"still\"." if form == "note" else
                "keep the headline, but explain it in one sentence only (\"still\" fits)."))
    else:
        long = bool(pick) and pick["name"] == "opening"
        words = QUIET_OPENING_WORDS if long else WORDS["quiet"]
        out.append("Headline: none (the page shows \"No big change\" above the text); do not say that the last move "
                   "changed little.")
        out.append("Form: QUIET. " + (f"One or two sentences, at most {words} words" if long
                                      else f"One sentence, at most {words} words")
                   + ": the Topic of SUMMARY only (and the pattern, if one is given to say); who is better only when "
                     "SUMMARY gives it. Name no move of the side to move that is not a likely move. No percentages, "
                     "and never call a move popular, common or the usual choice.")
    icon = icon_hint(g, ply, a, ai, head) if form in ("key", "event") and icon_allowed(g, ply) else None
    return {"text": "\n".join(out), "form": form, "icon": icon, "standing": told, "said": said or None}


def icon_hint(g, ply, a, ai, head):
    """The icon of a key or event text (or None), from its headline and facts the code is sure of."""
    t = a["toby"]
    if head.endswith("has a forced mate."):
        return "🏁"
    if head.startswith("Threat"):
        return "⚠️"
    if head.startswith("Big swing"):
        return "🔄"
    if head.startswith("Time trouble"):
        return "⏰"
    if head.startswith("Trap"):
        return "🪤"
    prev = (g.analysis.get(ply - 1) or {}).get("toby") if ply > 0 else None
    if prev and prev.get("wdl") and t.get("wdl"):
        w = (ply - 1) % 2 == 0
        if es_of(prev["wdl"], w) < 0.30 and es_of(t["wdl"], w) - es_of(prev["wdl"], w) >= 0.10:
            return "🛟"
    return None
