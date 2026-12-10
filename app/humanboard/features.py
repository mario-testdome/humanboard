"""What Toby's answer means for the viewer: move values, marks, arrow classes, practical chances, minefield.

Values of a move m, all from the mover's point of view (expected score = wins + half the draws, 0..1):
  es   Toby's value of m: its chances after m as Toby gives them in the position before it. Toby's Deepening option
       has already looked one move further for its likeliest moves and its best one (engines.Toby).
A played move Toby did not list has no such value; it gets Toby's chances in the position after it (after=True).
Marks come from Toby's values only, never from Stockfish (Mario, 8. 12. 2026).
"""
from . import constants as C

PRAISE_MARKS = ("very_good", "excellent")    # "!" and "!!"
NEGATIVE = ("inaccuracy", "mistake", "blunder")  # "?!", "?" and "??"
GRADE_KEYS = ("cls", "mark", "drop")
# what the move list and the AI coach need of the move played (copied from its entry in res["moves"])
PLAYED_KEYS = ("uci", "san", "p", "wdl", "es", "after", "cls", "mark", "drop")


def mover_es(wdl_white, white_to_move):
    return (wdl_white[0] if white_to_move else wdl_white[2]) + wdl_white[1] / 2


def toby_summary(raw, white_to_move, ply=None):
    """raw: engines.parse_block output (W/D/L per mille, mover's point of view). The likeliest moves
    (MAX_MOVES_SENT) with their probability and practical chances after them (wdl, white's view; es = expected
    score, mover's view), graded by grade()."""
    moves = sorted(raw["moves"], key=lambda m: -m["p"])
    w, d, l = raw["pos_wdl"]
    tot = (w + d + l) or 1
    mover = [w / tot, d / tot, l / tot]
    white = mover if white_to_move else mover[::-1]
    out_moves = []
    for m in moves[: C.MAX_MOVES_SENT]:
        o = {"uci": m["uci"], "san": m["san"], "p": round(m["p"], 4)}
        if m["wdl"] and m["es"] is not None:
            t = sum(m["wdl"]) or 1
            mw = [x / t for x in m["wdl"]]
            o["wdl"] = [round(x, 3) for x in (mw if white_to_move else mw[::-1])]  # white's view
            o["es"] = round(m["es"], 4)
        out_moves.append(o)
    res = {"moves": out_moves, "wdl": [round(x, 3) for x in white], "nMoves": len(moves)}
    grade(res, white_to_move, ply)
    return res


def first_view(raw):
    """Toby's first block as shown while the deepened one is computed: the arrows and their probabilities only (they
    do not change with the deepening; measured on 20 positions, 10. 12. 2026), no values, marks or chances."""
    moves = sorted(raw["moves"], key=lambda m: -m["p"])[: C.MAX_MOVES_SENT]
    return {"moves": [{"uci": m["uci"], "san": m["san"], "p": round(m["p"], 4)} for m in moves], "final": False}


def _items(res):
    """The listed moves and the played move (if it is not listed)."""
    pl = res.get("played")
    items = list(res["moves"])
    if pl and not any(m["uci"] == pl["uci"] for m in items):
        items.append(pl)
    return items


def best_option(res):
    """B: the best option the mover had, the listed move with the highest value (es). The marks of all moves are
    measured against it."""
    return max((m for m in res["moves"] if m.get("es") is not None), key=lambda m: m["es"], default=None)


def average(res):
    """What players of this rating score here on average: the values of Toby's listed moves weighted by p."""
    vals = [(m["p"], m["es"]) for m in res["moves"] if m.get("es") is not None]
    sp = sum(p for p, _ in vals)
    return sum(p * e for p, e in vals) / sp if sp else None


def grade(res, white_to_move, ply=None):
    """Marks, arrow classes and minefield of a position's moves, on the scale of practical chances (what players
    of these ratings, with these clocks, score after the move).

    As the player's coach would in a post-game analysis, a move is compared with the best option B (best_option):
    drop = es(B) - es(m) gives ?! / ? / ?? at MARKS, so a move most players of this rating choose is still marked when
    it throws chances away. A move with drop < MARKS[0] that scores PRAISE[0] / PRAISE[1] more than the position's
    average (what players of this rating score here) gets ! / !!, from half-move PRAISE_MIN_PLY on.
    Arrow class: mistake (? or ??), dubious (?!) or good. Minefield (mine) = probability on ? and ?? moves, i.e. the
    chance the mover goes wrong."""
    b = best_option(res)
    avg = average(res)
    pl = res.get("played")
    mine = 0.0
    for m in _items(res):
        for k in GRADE_KEYS:
            m.pop(k, None)
        m["cls"] = None
        if m.get("es") is None or b is None:
            continue
        drop = b["es"] - m["es"] if m is not b else 0.0
        m["drop"] = round(drop, 4)
        mark = None
        if drop >= C.MARKS[2]:
            mark = "blunder"
        elif drop >= C.MARKS[1]:
            mark = "mistake"
        elif drop >= C.MARKS[0]:
            mark = "inaccuracy"
        elif avg is not None and ply is not None and ply >= C.PRAISE_MIN_PLY:
            g = m["es"] - avg
            mark = "excellent" if g >= C.PRAISE[1] else "very_good" if g >= C.PRAISE[0] else None
        m["cls"] = "mistake" if mark in ("mistake", "blunder") else "dubious" if mark == "inaccuracy" else "good"
        if mark:
            m["mark"] = mark
        if m["cls"] == "mistake" and m is not pl:
            mine += m["p"]
    res["mine"] = round(mine, 3)
    if pl:
        m = next((x for x in res["moves"] if x["uci"] == pl["uci"]), None)
        if m is not None:
            res["played"] = dict({k: m[k] for k in PLAYED_KEYS if k in m}, played=True)


def set_after(m, wdl_white, white_to_move):
    """A played move Toby did not list: its value is Toby's chances in the position after it (wdl_white)."""
    m.update(wdl=[round(x, 3) for x in wdl_white], es=round(mover_es(wdl_white, white_to_move), 4), after=True)
