"""Derived features from Toby output: move values, marks, arrow classes, practical chances, minefield.

Values of a move m, all from the mover's point of view (expected score = wins + half the draws, 0..1):
  es   Toby's value of m: its chances after m as Toby gives them in the position before it. Toby's Deepening option
       (on by default, engines.Toby) has already looked one move further for its likeliest moves and the move with
       the best value: their values blend in Toby's own evaluation of the position after the move.
  es0  the same value (kept for the AI coach and older packs).
A played move Toby did not list has no such value; it gets Toby's chances in the position after it (after=True).
Marks come from Toby's values only; our Stockfish never gives or removes one. It checks the moves shown (check_set)
for the engine lines and the AI coach's facts.
"""
CP_CAP = 1000  # a mate counts as this many centipawns (Lichess caps its Win% curve the same way)
PRAISE = ("very_good", "excellent")  # "!" and "!!"
NEGATIVE = ("inaccuracy", "mistake", "blunder")  # "?!", "?" and "??"
GRADE_KEYS = ("cls", "mark", "drop", "gain", "tempting")
# what the move list and the AI coach need of the move played (copied from its entry in res["moves"])
PLAYED_KEYS = ("uci", "san", "p", "wdl", "es", "es0", "after", "cpLoss", "cls", "mark", "drop", "gain", "tempting")


def cap_cp(cp):
    return None if cp is None else max(-CP_CAP, min(CP_CAP, cp))


def line_cp(line, white_to_move):
    """Our Stockfish's value of a line or position ({cp, mate}, white's view) from the mover's view, capped."""
    if not line:
        return None
    if line.get("mate") is not None:
        cp = CP_CAP if line["mate"] > 0 else -CP_CAP
    elif line.get("cp") is not None:
        cp = cap_cp(line["cp"])
    else:
        return None
    return cp if white_to_move else -cp


def mover_es(wdl_white, white_to_move):
    return (wdl_white[0] if white_to_move else wdl_white[2]) + wdl_white[1] / 2


def toby_summary(raw, white_to_move, fcfg, ply=None):
    """raw: engines.parse_block output (W/D/L per mille, mover's point of view). The likeliest moves
    (features.max_moves_sent) with their probability and practical chances after them (wdl, white's view; es =
    expected score, mover's view), graded by grade(). final: Toby's final answer (raw["deep"] set by engines.Toby:
    the deepened answer, or the first one when the deepened one did not come in time or was not waited for)."""
    moves = sorted(raw["moves"], key=lambda m: -m["p"])
    w, d, l = raw["pos_wdl"]
    tot = (w + d + l) or 1
    mover = [w / tot, d / tot, l / tot]
    white = mover if white_to_move else mover[::-1]
    out_moves = []
    for m in moves[: fcfg["max_moves_sent"]]:
        o = {"uci": m["uci"], "san": m["san"], "p": round(m["p"], 4)}
        if m["wdl"] and m["es"] is not None:
            t = sum(m["wdl"]) or 1
            mw = [x / t for x in m["wdl"]]
            o["wdl"] = [round(x, 3) for x in (mw if white_to_move else mw[::-1])]  # white's view
            o["es"] = o["es0"] = round(m["es"], 4)
        if m.get("maia") is not None:  # first instinct (Toby's network before its calculation check)
            o["maia"] = round(m["maia"], 4)
        out_moves.append(o)
    res = {
        "moves": out_moves,
        "wdl": [round(x, 3) for x in white],  # practical chances, white's view
        "covered": round(sum(m["p"] for m in moves if m["es"] is not None), 3),
        "nMoves": len(moves),
        "ms": raw.get("ms"),
        "deep": bool(raw.get("deep")),
    }
    grade(res, white_to_move, fcfg, ply)
    return res


def first_view(res):
    """What is sent of Toby's first answer while the final one is computed: the arrows and the chances, no marks
    (the marks come with the final answer). Arrows are drawn as plain good moves meanwhile."""
    out = dict(res, moves=[{k: v for k, v in m.items() if k not in GRADE_KEYS} | {"cls": "good"}
                           for m in res["moves"]], final=False)
    for k in ("mine", "avg", "played"):
        out.pop(k, None)
    return out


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


def grade(res, white_to_move, fcfg, ply=None):
    """Marks, arrow classes and minefield of a position's moves, on the scale of practical chances (what players
    of these ratings, with these clocks, score after the move), never on Stockfish's.

    As the player's coach would in a post-game analysis, a move is compared with the best option B (best_option):
    drop = es(B) - es(m) gives ?! / ? / ?? (inaccuracy / mistake / blunder) at features.marks, so a move most
    players of this rating choose is still marked when it throws chances away. gain = es(m) - the position's
    average (what players of this rating score here) gives ! / !! (very_good / excellent) at features.praise to a
    move with drop < marks[0], from half-move features.praise_min_ply on (ply: the position's half-move number;
    early on a good move is usually just preparation).
    Arrow class: mistake (? or ??), dubious (?!) or good. "tempting": a marked move that the first instinct liked
    clearly more (tempting_gap) than the full calculation. Minefield (mine) = probability mass on ? and ?? moves,
    i.e. the chance the mover goes wrong."""
    cuts, praise = fcfg["marks"], fcfg["praise"]
    b = best_option(res)
    avg = average(res)
    res["avg"] = None if avg is None else round(avg, 4)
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
        if avg is not None:
            m["gain"] = round(m["es"] - avg, 4)
        mark = None
        if drop >= cuts[2]:
            mark = "blunder"
        elif drop >= cuts[1]:
            mark = "mistake"
        elif drop >= cuts[0]:
            mark = "inaccuracy"
        elif avg is not None and ply is not None and ply >= fcfg["praise_min_ply"]:
            g = m["es"] - avg
            mark = "excellent" if g >= praise[1] else "very_good" if g >= praise[0] else None
        m["cls"] = "mistake" if mark in ("mistake", "blunder") else "dubious" if mark == "inaccuracy" else "good"
        if mark:
            m["mark"] = mark
        if mark in NEGATIVE and m.get("maia") is not None and m.get("p") is not None \
                and m["maia"] - m["p"] >= fcfg.get("tempting_gap", 0.05):
            m["tempting"] = True  # an instinctive move that fails
        if m["cls"] == "mistake" and m is not pl:
            mine += m["p"]
    res["mine"] = round(mine, 3)
    if pl:
        m = next((x for x in res["moves"] if x["uci"] == pl["uci"]), None)
        if m is not None:
            res["played"] = dict({k: m[k] for k in PLAYED_KEYS if k in m}, played=True)


def set_after(m, wdl_white, white_to_move):
    """A played move Toby did not list: its value is Toby's chances in the position after it (wdl_white)."""
    es = round(mover_es(wdl_white, white_to_move), 4)
    m.update(wdl=[round(x, 3) for x in wdl_white], es=es, es0=es, after=True)


def check_set(res, fcfg):
    """The moves our Stockfish checks for the engine lines and the AI coach: what the viewer sees on the board, the
    likeliest features.arrows moves with p >= arrow_min_p (the arrows), moves with ! or !! (extra arrows), and the
    best option B the marks are measured against."""
    out = [m["uci"] for m in res["moves"] if m["p"] >= fcfg["arrow_min_p"] and m.get("es") is not None]
    out = out[: fcfg["arrows"]]
    out += [m["uci"] for m in res["moves"] if m.get("mark") in PRAISE and m["uci"] not in out]
    b = best_option(res)
    if b and b["uci"] not in out:
        out.append(b["uci"])
    return out


def sf_move_line(sf, checks, uci):
    """Our Stockfish's line for a move: its own search of that move if there is one, else the position's lines."""
    return (checks or {}).get(uci) or next((l for l in (sf or {}).get("lines") or [] if l["uci"] == uci), None)


def update_cp_loss(res, sf, checks, white_to_move):
    """cpLoss (centipawns given away with best play, for the AI coach's facts) from our Stockfish where it knows the
    move."""
    best = ((sf or {}).get("lines") or [None])[0]
    if not best or best.get("cp") is None:
        return
    for m in res["moves"]:
        ln = sf_move_line(sf, checks, m["uci"])
        if ln and ln.get("cp") is not None:
            m["cpLoss"] = max(0, (best["cp"] - ln["cp"]) if white_to_move else (ln["cp"] - best["cp"]))
    if res.get("played"):
        grade_copy = next((m for m in res["moves"] if m["uci"] == res["played"]["uci"]), None)
        if grade_copy is not None and "cpLoss" in grade_copy:
            res["played"]["cpLoss"] = grade_copy["cpLoss"]
