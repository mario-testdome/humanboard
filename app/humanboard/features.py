"""Derived features from Toby output: move classes (arrow colours), practical chances, minefield."""


def toby_summary(raw, white_to_move, fcfg):
    """raw: engines.parse_block output (W/D/L per mille, mover's point of view). The likeliest moves
    (features.max_moves_sent) with their probability, practical chances after them (wdl, white's view; es =
    expected score, mover's view) and objective cost (cpLoss), graded by grade()."""
    moves = sorted(raw["moves"], key=lambda m: -m["p"])
    best_cp = max((m["cp_stm"] for m in moves if m.get("cp_stm") is not None), default=0)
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
            o["es"] = round(m["es"], 4)
        if m.get("cp_stm") is not None:  # objective value of the move (Toby's Stockfish), mover's view, pawns lost vs best
            o["cpLoss"] = max(0, best_cp - m["cp_stm"])
        if m.get("maia") is not None:  # first instinct (Toby's network before its calculation check)
            o["maia"] = round(m["maia"], 4)
        out_moves.append(o)
    res = {
        "moves": out_moves,
        "wdl": [round(x, 3) for x in white],  # practical chances, white's view
        "covered": round(sum(m["p"] for m in moves if m["es"] is not None), 3),
        "nMoves": len(moves),
        "ms": raw.get("ms"),
    }
    grade(res, white_to_move, fcfg)
    return res


def grade(res, white_to_move, fcfg, ply=None):
    """Marks, arrow classes and minefield of a position's moves, on the scale of practical chances (what players
    of these ratings, with these clocks, score after the move), never on Stockfish's.

    A move is compared with the best practical option the mover had, as the player's coach would in a post-game
    analysis: drop = expected score of the best reliable move - expected score of this one; mark ?! / ? / ??
    (inaccuracy / mistake / blunder) from the thresholds features.marks, arrow class good / dubious (?!) /
    mistake (? or ??). So a move most players of this rating choose is still marked when it throws chances
    away. The best option counts only moves whose value is sure: likely ones (p >= sf_check_min_p, checked by
    our Stockfish and computed again from the position after them where the two disagree), moves within
    near_best_cp of the engine's best, and the move actually played (valued from the position after it, see
    set_played). A move within near_best_cp of the engine's best gets no mark (a coach does not mark one of the
    best moves as an error). Before a played move keeps a ? or ??, the pipeline values the best option from the
    position after it as well (Pipeline.confirm_played), so both sides of the comparison are valued alike.
    "find" (!): no mark, clearly better (find_gain) than what players of this rating score here on average
    (the position's value), chosen by under find_max_prob of them, and not in the opening (ply, the position's
    half-move number, at least find_min_ply: early on a rare good move is usually just preparation). "tempting": a marked move that the
    first instinct liked clearly more (tempting_gap) than the full calculation.
    Minefield (mine) = probability mass on ? and ?? moves, i.e. the chance the mover goes wrong."""
    pos_es = mover_es(res["wdl"], white_to_move)
    cuts, near = fcfg["marks"], fcfg["near_best_cp"]
    pl = res.get("played")
    items = _items(res)
    ref = best_option(res, fcfg)
    best = ref["es"] if ref else pos_es
    mine = 0.0
    for m in items:
        for k in ("cls", "mark", "drop", "find", "tempting"):
            m.pop(k, None)
        m["cls"] = None
        if m.get("es") is None:
            continue
        drop = best - m["es"]
        m["drop"] = round(drop, 4)
        mark = "blunder" if drop >= cuts[2] else "mistake" if drop >= cuts[1] else "inaccuracy" if drop >= cuts[0] else None
        if m.get("cpLoss") is not None and m["cpLoss"] <= near:
            mark = None
        m["cls"] = "mistake" if mark in ("mistake", "blunder") else "dubious" if mark else "good"
        if mark:
            m["mark"] = mark
            if m.get("maia") is not None and m.get("p") is not None and m["maia"] - m["p"] >= fcfg.get("tempting_gap", 0.05):
                m["tempting"] = True  # an instinctive move that fails
        elif m["es"] - pos_es >= fcfg["find_gain"] and (m.get("p") or 0) < fcfg["find_max_prob"] \
                and (ply is None or ply >= fcfg.get("find_min_ply", 0)):
            m["find"] = True  # clearly better than players of this rating usually manage, and rarely chosen
        if m["cls"] == "mistake" and m is not pl:
            mine += m["p"]
    res["mine"] = round(mine, 3)
    if pl:
        m = next((x for x in res["moves"] if x["uci"] == pl["uci"]), None)
        if m is not None:
            for k in ("cls", "mark", "drop", "find", "tempting"):
                pl.pop(k, None)
                if k in m:
                    pl[k] = m[k]


def _items(res):
    """The listed moves and the played move (if it is not listed)."""
    pl = res.get("played")
    items = list(res["moves"])
    if pl and not any(m["uci"] == pl["uci"] for m in items):
        items.append(pl)
    return items


def best_option(res, fcfg):
    """The best option the mover had among the moves whose value is sure (see grade), or None."""
    min_p, near = fcfg["sf_check_min_p"], fcfg["near_best_cp"]

    def sure(m):
        return m.get("es") is not None and ((m.get("p") or 0) >= min_p or m.get("reeval") or m.get("played")
                                            or (m.get("cpLoss") is not None and m["cpLoss"] <= near))
    return max((m for m in _items(res) if sure(m)), key=lambda m: m["es"], default=None)


def set_played(res, uci, san, wdl_after, white_to_move, cp_loss=None):
    """The move played from this position, valued with Toby's chances in the position after it (wdl_after,
    white's view: the chances the viewers see there), which looks one move deeper than its value from here.
    Kept as res["played"] (also when it is not among the moves sent) and on its entry in res["moves"], so its
    arrow and its mark in the move list agree. Call grade() afterwards."""
    es = mover_es(wdl_after, white_to_move)
    wdl = [round(x, 3) for x in wdl_after]
    m = next((x for x in res["moves"] if x["uci"] == uci), None)
    pl = {"uci": uci, "san": san, "wdl": wdl, "es": round(es, 4), "played": True}
    if m is not None:
        m.update(wdl=wdl, es=round(es, 4), played=True)
        pl["p"] = m["p"]
        if m.get("cpLoss") is not None:
            pl["cpLoss"] = m["cpLoss"]
    elif cp_loss is not None:
        pl["cpLoss"] = cp_loss
    res["played"] = pl


def sf_move_line(sf, checks, uci):
    """Our Stockfish's line for a move: its own search of that move if there is one, else the position's lines."""
    return (checks or {}).get(uci) or next((l for l in (sf or {}).get("lines") or [] if l["uci"] == uci), None)


def update_cp_loss(res, sf, checks, white_to_move):
    """cpLoss (pawns given away with best play, for the AI coach's facts) from our Stockfish where it knows the
    move (Toby's own figure otherwise)."""
    best = ((sf or {}).get("lines") or [None])[0]
    if not best or best.get("cp") is None:
        return
    for m in res["moves"]:
        ln = sf_move_line(sf, checks, m["uci"])
        if ln and ln.get("cp") is not None:
            m["cpLoss"] = max(0, (best["cp"] - ln["cp"]) if white_to_move else (ln["cp"] - best["cp"]))


def reeval_candidates(res, sf, checks, white_to_move, fcfg):
    """Moves whose practical value Toby should compute again from the position after them: likely moves where
    our Stockfish (what the move costs with best play) and Toby (what it costs in practice) disagree by at least
    features.reeval_gap. Toby values each candidate with a quick Stockfish check of its own, which can miss a
    refutation a few moves deep (or a hidden resource); one move later it sees it. At most features.reeval_max."""
    best = ((sf or {}).get("lines") or [None])[0]
    if not best:
        return []
    out = []
    for m in res["moves"]:
        ln = sf_move_line(sf, checks, m["uci"])
        if m["p"] < fcfg["sf_check_min_p"] or ln is None or m.get("drop") is None:
            continue
        sf_drop = max(0.0, (best["wp"] - ln["wp"]) if white_to_move else (ln["wp"] - best["wp"]))
        if abs(sf_drop - max(0.0, m["drop"])) >= fcfg["reeval_gap"]:
            out.append(m)
    return [m["uci"] for m in sorted(out, key=lambda m: -m["p"])[: fcfg["reeval_max"]]]


def mover_es(wdl_white, white_to_move):
    return (wdl_white[0] if white_to_move else wdl_white[2]) + wdl_white[1] / 2


def apply_reeval(res, reeval, white_to_move):
    """Use Toby's chances in the position after a move (reeval: {uci: W/D/L, white's view}) as that move's
    chances. Toby's values of the moves from the position before and its chances in the position after a move
    agree on average (demo games: median difference 0.003 of the expected score over 597 played moves), so they
    are used as they are. Call grade() afterwards."""
    for m in res["moves"]:
        wdl = (reeval or {}).get(m["uci"])
        if wdl:
            m.update(wdl=[round(x, 3) for x in wdl], es=round(mover_es(wdl, white_to_move), 4), reeval=True)

def mark_stronger(res, gain):
    """Flag the move that stronger players choose clearly more often than players of the mover's rating
    (res["level"] from Toby's rating-only distributions), if it does not give chances away."""
    lv = res.get("level")
    if not lv:
        return
    p = lambda dist, u: next((x["p"] for x in dist if x["uci"] == u), 0.0)
    best, best_gain = None, gain
    for m in res["moves"]:
        own, strong = p(lv["distOwn"], m["uci"]), p(lv["distStrong"], m["uci"])
        if strong - own >= best_gain and strong >= 1.5 * own and m.get("cls") == "good":
            best, best_gain = m, strong - own
    for m in res["moves"]:
        m.pop("stronger", None)
    if best:
        best["stronger"] = True
