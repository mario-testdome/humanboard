"""AI coach: texts about positions and moves from an OpenAI-compatible model (Chat Completions, Responses API or
Azure OpenAI v1; see llm in config.py).

The model gets only facts computed here (Toby + Stockfish, no player names) and the prompts in prompts/
(common.txt + one task file). No validator (design decision). If the API fails, times out or the daily cost cap is
reached, a template sentence is sent instead. Texts are written on request (POST /api/coach, /api/explain); with
llm.auto, also for every new live position (a job whose position is no longer current is dropped).
"""
import asyncio
import copy
import datetime
import json
import logging
import os
import re
import time
from pathlib import Path

import aiohttp
import chess

log = logging.getLogger("llm")
APP = Path(__file__).resolve().parent.parent
RECENT_PLIES = 20  # moves before the position given to the model (10 by each side)


def read_secret(name):
    if os.environ.get(name):
        return os.environ[name]
    p = APP / "secrets.env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == name and v.strip():
                return v.strip().strip('"').strip("'")
    return None


def pct(x):
    return f"{round(100 * x)}%"


def eval_text(sf):
    if sf["mate"] is not None:
        return f"mate in {abs(sf['mate'])} for {'White' if sf['mate'] > 0 else 'Black'}"
    return f"{sf['cp'] / 100:+.2f} (pawns, White's view)"


def board_word(sf):
    """The best-play verdict in words, for the headline: "White is winning", "about equal", ..."""
    if not sf:
        return None
    if sf.get("mate") is not None:
        return f"{'White' if sf['mate'] > 0 else 'Black'} has a forced mate"
    cp = sf.get("cp")
    if cp is None:
        return None
    side, x = ("White" if cp > 0 else "Black"), abs(cp)
    return "about equal" if x < 60 else f"{side} is better" if x < 150 else \
        f"{side} is clearly better" if x < 300 else f"{side} is winning"


def clock_text(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d} (h:mm:ss)" if s >= 3600 else f"{s // 60}:{s % 60:02d} (mm:ss)"


PIECE_VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}


def numbered(board, sans):
    """SAN moves with move numbers, starting from board (which is not modified)."""
    out, n, white = [], board.fullmove_number, board.turn == chess.WHITE
    for i, s in enumerate(sans):
        if white:
            out.append(f"{n}.{s}")
        else:
            out.append(f"{n}...{s}" if i == 0 else s)
            n += 1
        white = not white
    return " ".join(out)


def position_text(board):
    """Piece list and material, so the model can reason about the position without parsing a FEN."""
    lines = []
    for color, name in ((chess.WHITE, "White"), (chess.BLACK, "Black")):
        parts = []
        for pt in (chess.KING, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT, chess.PAWN):
            sqs = [chess.square_name(s) for s in board.pieces(pt, color)]
            if sqs:
                parts.append(f"{chess.piece_name(pt)}{'s' if len(sqs) > 1 else ''} {', '.join(sqs)}")
        lines.append(f"{name} pieces: " + "; ".join(parts) + ".")
    mat = {c: sum(PIECE_VALUE.get(p.piece_type, 0) for p in board.piece_map().values() if p.color == c) for c in (True, False)}
    diff = mat[True] - mat[False]
    lines.append("Material: " + ("equal" if diff == 0 else f"{'White' if diff > 0 else 'Black'} is up {abs(diff)} (pawn units)") + ".")
    if board.is_check():
        lines.append("The side to move is in check.")
    return "\n".join(lines)


def passed_pawns(board, color):
    out = []
    for sq in board.pieces(chess.PAWN, color):
        f, r = chess.square_file(sq), chess.square_rank(sq)
        ahead = range(r + 1, 8) if color == chess.WHITE else range(0, r)
        blocked = any(board.piece_at(chess.square(ff, rr)) == chess.Piece(chess.PAWN, not color)
                      for ff in (f - 1, f, f + 1) if 0 <= ff < 8 for rr in ahead)
        if not blocked:
            out.append(chess.square_name(sq))
    return out


def move_effect_text(before, move):
    """What a move does, computed by code (Take Take Take style detectors): capture, check, new attacks by the
    moved piece (fork when two or more), discovered attacks by other pieces, and what it stopped defending."""
    mover = before.turn
    san = before.san(move)
    after = before.copy()
    after.push(move)
    name = lambda sq: f"{chess.piece_name(after.piece_at(sq).piece_type)} on {chess.square_name(sq)}"
    out = []
    cap = before.piece_at(move.to_square) if before.is_capture(move) else None
    if cap is not None:
        out.append(f"captures the {chess.piece_name(cap.piece_type)}")
    elif before.is_en_passant(move):
        out.append("captures a pawn en passant")
    if after.is_check():
        out.append("gives check")
    targets = [sq for sq in after.attacks(move.to_square)
               if after.piece_at(sq) and after.piece_at(sq).color != mover and after.piece_at(sq).piece_type != chess.PAWN]
    new = [sq for sq in targets if move.from_square not in before.attackers(mover, sq) or after.piece_at(sq).piece_type == chess.KING]
    if len(new) >= 2:
        out.append("forks the " + " and the ".join(name(s) for s in new))
    elif new:
        out.append("attacks the " + name(new[0]))
    disc = []
    for sq, pc in after.piece_map().items():
        if pc.color == mover or pc.piece_type == chess.PAWN:
            continue
        now = {a for a in after.attackers(mover, sq) if a != move.to_square}
        was = set(before.attackers(mover, sq))
        if now - was:
            disc.append(name(sq))
    if disc:
        out.append("opens a line: now also attacked " + ", ".join(disc))
    loose = [chess.square_name(sq) for sq, pc in after.piece_map().items()
             if pc.color == mover and pc.piece_type != chess.KING and sq != move.to_square
             and move.from_square in before.attackers(mover, sq) and not after.attackers(mover, sq)
             and after.attackers(not mover, sq)]
    if loose:
        out.append("leaves undefended and attacked: " + ", ".join(loose))
    if after.piece_at(move.to_square) and after.attackers(not mover, move.to_square) and not after.attackers(mover, move.to_square):
        out.append("the moved piece itself is attacked and undefended")
    return f"{san}: " + ("; ".join(out) if out else "no direct capture, check or new attack") + "."


def tactical_text(board):
    """Facts computed from the position by code (no engine): loose pieces, pins, passed pawns, checks, captures."""
    lines = []
    for color, name in ((chess.WHITE, "White"), (chess.BLACK, "Black")):
        loose, pinned = [], []
        for sq, pc in board.piece_map().items():
            if pc.color != color or pc.piece_type == chess.KING:
                continue
            attackers = board.attackers(not color, sq)
            if not attackers:
                continue
            defended = bool(board.attackers(color, sq))
            cheapest = min(PIECE_VALUE.get(board.piece_at(a).piece_type, 0) for a in attackers)
            if not defended:
                loose.append(f"{chess.piece_name(pc.piece_type)} {chess.square_name(sq)} (attacked, undefended)")
            elif cheapest < PIECE_VALUE.get(pc.piece_type, 0):
                loose.append(f"{chess.piece_name(pc.piece_type)} {chess.square_name(sq)} (attacked by a cheaper piece)")
        for sq, pc in board.piece_map().items():
            if pc.color == color and pc.piece_type != chess.KING and board.is_pinned(color, sq):
                pinned.append(f"{chess.piece_name(pc.piece_type)} {chess.square_name(sq)}")
        if loose:
            lines.append(f"{name} pieces en prise: " + "; ".join(loose) + ".")
        if pinned:
            lines.append(f"{name} pieces pinned to the king: " + ", ".join(pinned) + ".")
        pp = passed_pawns(board, color)
        if pp:
            lines.append(f"{name} passed pawns: " + ", ".join(pp) + ".")
    checks = [board.san(m) for m in board.legal_moves if board.gives_check(m)]
    caps = [board.san(m) for m in board.legal_moves if board.is_capture(m)]
    if checks:
        lines.append("Checks available to the side to move: " + ", ".join(checks[:8]) + ".")
    if caps:
        lines.append("Captures available to the side to move: " + ", ".join(caps[:10]) + ".")
    lines.append(f"Legal moves: {board.legal_moves.count()}.")
    return "\n".join(lines)


KEY_WORDS, REGULAR_WORDS = 75, 35  # length of a coach text at a key moment and at a regular one
SWING = 0.15  # a change in the mover's practical chances this big is a key moment even without a mark
# The icons a coach text may start with, only after a move without a mark (the mark shown above the text already says
# blunder, mistake or great find): things the chess marks cannot say. Any other emoji is removed (icons()).
ICONS = {"🔄": "the practical chances swung", "⏰": "time trouble", "🏁": "mate", "⚠️": "a threat the viewer should see",
         "🪤": "a trap", "🛟": "a rescue from a bad position"}
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF\uFE0F\u200D]")


def icon_allowed(g, ply):
    return ply > 0 and played_mark(g, ply - 1) is None


def icons(texts, allowed):
    """Keep only the leading icon of the English text, if it is one of ICONS and allowed, and give every language the
    same one; remove every other emoji."""
    en = texts.get("en", "").lstrip()
    lead = next((i for i in ICONS if en.startswith(i) or en.startswith(i.replace("\uFE0F", ""))), None)
    out = {}
    for lang, s in texts.items():
        s = " ".join(EMOJI.sub("", s).split())
        out[lang] = f"{lead} {s}" if lead and allowed else s
    return out


def played_mark(g, p):
    """The mark (blunder, mistake, inaccuracy, very_good, excellent or None) of the move played at ply p, graded by
    features.grade."""
    t = (g.analysis.get(p) or {}).get("toby") or {}
    pl = t.get("played")
    if not pl or p >= len(g.moves) or pl.get("uci") != g.moves[p]:
        return None
    return pl.get("mark")


def moment(g, ply, a):
    """What the coach text leads with, decided by code so that the text and the marks on the moves agree:
    (key, headline). Key moments (mate, a marked move, a missed punishment, a big swing) get a longer text."""
    sf, t = a.get("sf") or {}, a["toby"]
    side = lambda p: "White" if p % 2 == 0 else "Black"
    if sf.get("mate") is not None and abs(sf["mate"]) <= 5:
        winner = "White" if sf["mate"] > 0 else "Black"
        return True, f"{winner} has a forced mate in {abs(sf['mate'])}."
    if ply == 0:
        return False, "The game starts: say what kind of game to expect from the ratings and clocks."
    last = f"{(ply - 1) // 2 + 1}{'.' if (ply - 1) % 2 == 0 else '...'}{g.sans[ply - 1]}"
    mark = played_mark(g, ply - 1)
    prev_a = g.analysis.get(ply - 1) or {}
    b0, b1 = board_word(prev_a.get("sf")), board_word(sf)
    # what the move changed, for a headline with a picture in it rather than "throws away the chances"
    swing = f" On the board: before it {b0}, now {b1}." if b0 and b1 and b0 != b1 else ""
    s0, s1 = prev_a.get("sf") or {}, sf
    lead = lambda s: 0 if not s else (1 if s.get("mate", 0) and s["mate"] > 0 else -1 if s.get("mate") else
                                      (1 if s.get("cp", 0) >= 150 else -1 if s.get("cp", 0) <= -150 else 0))
    if lead(s0) and lead(s1) == -lead(s0):
        swing += " The game turns around: the side that was clearly ahead is now clearly behind."
    elif lead(s0) and not lead(s1):
        swing += f" {'White' if lead(s0) > 0 else 'Black'} lets the win slip."
    best = s0.get("bestSan")
    if best and best != g.sans[ply - 1] and s0.get("best"):
        swing += (f" The better move was {best} ("
                  + move_effect_text(chess.Board(g.fens[ply - 1]), chess.Move.from_uci(s0["best"])) + ").")
    pl = (prev_a.get("toby") or {}).get("played") or {}
    cost = (f" In practice it gave away {round(pl['drop'] * 100)} points of {side(ply - 1)}'s expected score "
            f"compared with the best option.") if pl.get("drop") else ""
    if mark in ("blunder", "mistake") and ply >= 2 and played_mark(g, ply - 2) in ("blunder", "mistake"):
        return True, (f"Miss: {side(ply - 2)} had just gone wrong, and {last} by {side(ply - 1)} did not punish "
                      f"it ({mark}).{swing}{cost}")
    if mark == "blunder":
        return True, f"Blunder: {last} by {side(ply - 1)}.{swing}{cost}"
    if mark == "mistake":
        return True, f"Mistake: {last} by {side(ply - 1)}.{swing}{cost}"
    if mark == "excellent":
        return True, (f"Excellent move: {last} by {side(ply - 1)} keeps the best practical chances and scores far "
                      f"better than players of this rating usually do here.{swing}")
    if mark == "very_good":
        return True, (f"Very good move: {last} by {side(ply - 1)} keeps the best practical chances and scores "
                      f"clearly better than players of this rating usually do here.{swing}")
    prev = (g.analysis.get(ply - 1) or {}).get("toby")
    if prev and prev.get("wdl"):
        es = lambda w: w[0] + w[1] / 2 if (ply - 1) % 2 == 0 else w[2] + w[1] / 2
        d = es(t["wdl"]) - es(prev["wdl"])
        if abs(d) >= SWING:
            return True, (f"Big swing: after {last}, {side(ply - 1)}'s practical chances went "
                          f"{'up' if d > 0 else 'down'} a lot (clocks or a hard position for the opponent).{swing}")
    if mark == "inaccuracy":
        return False, f"Inaccuracy: {last} by {side(ply - 1)} gives away a little."
    board = chess.Board(g.fens[ply - 1])
    mv = chess.Move.from_uci(g.moves[ply - 1])
    cap = board.piece_at(mv.to_square) if board.is_capture(mv) else None
    if board.gives_check(mv):
        return False, f"{last} gives check."
    if cap is not None and cap.piece_type != chess.PAWN:
        return False, f"{last} captures a {chess.piece_name(cap.piece_type)}."
    wc, bc = g.clocks_before(ply)
    clk = wc if ply % 2 == 0 else bc
    if clk is not None and clk < 300:
        return False, f"Time trouble: {side(ply)} has under five minutes left."
    return False, "A quiet moment: say what the position is about (the plan, the danger, who is pressing)."


def facts(g, ply, a, coach=True):
    """Facts for the model, in the order a strong player thinks (coachfacts.facts_plus): what just happened, the
    position, the opponent's threat, the options with their best replies, the practical chances; for the coach
    text (coach=True) also the moment it leads with, its length and the icon."""
    from .coachfacts import facts_plus
    return facts_plus(g, ply, a, coach=coach)


def facts_v1(g, ply, a, coach=True):
    """The earlier plain facts (players, clocks, position, recent moves, engine line, human model), kept for
    comparisons (tools/facts_ab.py); for the coach text (coach=True) also the moment it leads with and its length."""
    sf, t = a.get("sf"), a["toby"]
    white_to_move = ply % 2 == 0
    mover = g.white if white_to_move else g.black
    wc, bc = g.clocks_before(ply)
    board = chess.Board(g.fens[ply])
    lines = [
        # no names (players are often minors and the texts call them White and Black anyway)
        f"White: rated {g.white.get('elo') or 'unrated'}, clock {clock_text(wc)}.",
        f"Black: rated {g.black.get('elo') or 'unrated'}, clock {clock_text(bc)}.",
        "Time control 90 min + 30 s per move." if (g.base, g.inc) == (5400, 30) else f"Time control {g.base // 60}+{g.inc}.",
        f"{'White' if white_to_move else 'Black'} to move, move {board.fullmove_number}.",
        f"FEN: {g.fens[ply]}",
        position_text(board),
        tactical_text(board),
    ]
    if ply > 0:
        k = max(0, ply - RECENT_PLIES)  # enough to see the plans both players have been following
        lines.append(("Moves so far: " if k == 0 else "Recent moves: ") + numbered(chess.Board(g.fens[k]), g.sans[k:ply]) + ".")
        prev = g.analysis.get(ply - 1, {})
        pt, ps = prev.get("toby"), prev.get("sf")
        if pt:
            uci = g.moves[ply - 1]
            m = next((x for x in pt["moves"] if x["uci"] == uci), None)
            pl = pt.get("played") if (pt.get("played") or {}).get("uci") == uci else None
            verdict = f"{pct(m['p'])} of players at this level would have played it" if m else \
                "it was not among the moves players at this level usually choose"
            v = pl or m
            if v and v.get("cls"):
                verdict += f"; model verdict: {v['cls']}" + (f" ({v['mark']})" if v.get("mark") else "")
            lines.append(f"Last move {g.sans[ply - 1]}: {verdict}.")
        lines.append("What the last move did (computed): " + move_effect_text(chess.Board(g.fens[ply - 1]), chess.Move.from_uci(g.moves[ply - 1])))
        if ps and sf:
            lines.append(f"Engine evaluation before the last move: {eval_text(ps)} (engine wanted {ps['bestSan']}); now {eval_text(sf)}.")
    if sf:
        lines.append(f"Stockfish now: {eval_text(sf)}, depth {sf['depth']}. Best line: {numbered(board, sf['pv'][:8])}.")
        if sf.get("best"):
            lines.append("What the best move does (computed): " + move_effect_text(board, chess.Move.from_uci(sf["best"])))
    lines.append("Practical chances for these two players with these clocks (human-like model Toby): "
                 f"White wins {pct(t['wdl'][0])}, draw {pct(t['wdl'][1])}, Black wins {pct(t['wdl'][2])}.")
    cand = []
    for m in t["moves"][:5]:
        if m["p"] < 0.02:
            continue
        s = f"{m['san']}: played by {pct(m['p'])} of players at this level"
        if m.get("wdl"):
            s += f", chances after it White {pct(m['wdl'][0])} / draw {pct(m['wdl'][1])} / Black {pct(m['wdl'][2])}"
        if m["cls"]:
            s += f", verdict {m['cls']}"
        s += move_quality_text(m)
        if sf and m["uci"] == sf["best"]:
            s += ", engine's best move"
        cand.append("- " + s)
    lines.append("Candidate moves for the player to move:\n" + "\n".join(cand))
    r = t.get("refute")
    if r:
        lines.append(f"What {r['san']} does (computed): " + move_effect_text(board, chess.Move.from_uci(r["uci"])))
        lines.append(f"Why {r['san']} is worse: after it Stockfish gives {eval_text(r['sf'])}, line {numbered(chess.Board(r['fen']), r['sf']['pv'][:6])}.")
    lv = t.get("level")
    if lv and lv.get("distOwn") and lv.get("distStrong"):
        fmt = lambda d: ", ".join(f"{m['san']} {pct(m['p'])}" for m in d[:3] if m["p"] >= 0.03)
        lines.append(f"What players rated about {lv['own']} choose here: {fmt(lv['distOwn'])}. "
                     f"What players rated about {lv['strong']} choose: {fmt(lv['distStrong'])}. "
                     "(A move that stronger players choose much more often is a sign of skill; one they avoid is a habit of less experienced players.)")
    lines.append(f"Probability that the player to move makes a mistake now: {pct(t['mine'])}.")
    if coach and ply > 0:
        prev = (g.analysis.get(ply - 1) or {}).get("toby")
        if prev and prev.get("wdl") and max(abs(x - y) for x, y in zip(prev["wdl"], t["wdl"])) >= 0.10:
            w0 = prev["wdl"]
            lines.append(f"The practical chances changed with the last move: before it White {pct(w0[0])} / draw "
                         f"{pct(w0[1])} / Black {pct(w0[2])}.")
        else:
            lines.append("The practical chances hardly changed with the last move.")
    if not coach:
        return "\n".join(lines)
    key, head = moment(g, ply, a)
    lines.append(f"Headline (what the first sentence names): {head}")
    lines.append(f"Moment: {'KEY' if key else 'REGULAR'}; length: at most "
                 f"{KEY_WORDS if key else REGULAR_WORDS} words.")
    if icon_allowed(g, ply):
        lines.append("Icon: you may start the text with one of these, only if it plainly fits the headline: "
                     + "; ".join(f"{i} {m}" for i, m in ICONS.items()) + ". Otherwise no icon.")
    else:
        lines.append("Icon: none (the move's mark is shown next to the text).")
    return "\n".join(lines)


def move_quality_text(m):
    """Objective cost (Stockfish, pawns) next to the practical verdict, and the 'tempting' flag."""
    s = ""
    loss = m.get("cpLoss")
    if loss is not None and m.get("cls"):
        if loss < 40 and m["cls"] != "good":
            s += "; with best play it is nearly as good as the best move, so it is risky in practice rather than objectively bad"
        elif loss >= 100 and m["cls"] == "good":
            s += f"; with best play it gives away about {loss / 100:.1f} pawns, but in practice it hardly changes the result"
        elif loss >= 40:
            s += f"; with best play it gives away about {loss / 100:.1f} pawns"
    if m.get("tempting"):
        s += "; tempting: it is many players' first instinct here, but a closer look shows it does not work"
    return s


def position_extra(g, ply, a):
    """Extra facts for explaining the numbers of a position: rating gap, clocks, how findable the best move is."""
    t, sf = a["toby"], a.get("sf")
    white_to_move = ply % 2 == 0
    lines = ["The viewer tapped the chances bar and asks why the evaluation and the practical chances are what they are."]
    we, be = g.white.get("elo_eff") or g.white.get("elo"), g.black.get("elo_eff") or g.black.get("elo")
    if we and be:
        gap = int(we) - int(be)
        lines.append("Ratings are about equal." if abs(gap) < 50 else
                     f"{'White' if gap > 0 else 'Black'} is rated {abs(gap)} points higher.")
    wc, bc = g.clocks_before(ply)
    if wc is not None and bc is not None and abs(wc - bc) >= 300:
        lines.append(f"{'White' if wc > bc else 'Black'} has {clock_text(abs(wc - bc))} more on the clock.")
    if sf and sf.get("best"):
        m = next((x for x in t["moves"] if x["uci"] == sf["best"]), None)
        p = m["p"] if m else 0.0
        lines.append(f"Chance that {'White' if white_to_move else 'Black'} finds the best move {sf['bestSan']}: {pct(p)}"
                     + (" (hard to find)." if p < 0.25 else "."))
    return "\n".join(lines)


def virtual_game(g, ply, line, a):
    """A copy of game g cut at ply and extended by the viewer's own moves (uci), so facts() can describe a
    position of the viewer's line. Clocks stop at the branch point; only the final position has analysis."""
    if not line:
        return g
    v = copy.copy(g)
    board = chess.Board(g.fens[ply])
    sans, fens = list(g.sans[:ply]), list(g.fens[:ply + 1])
    for u in line:
        mv = chess.Move.from_uci(u)
        sans.append(board.san(mv))
        board.push(mv)
        fens.append(board.fen())
    v.moves, v.sans, v.fens = list(g.moves[:ply]) + list(line), sans, fens
    v.clocks = list(g.clocks[:ply])
    v.analysis = {ply + len(line): a}
    return v


def stage(lang):
    """Where a coach text is kept in a position's analysis: llm (English), llm_<lang> (other languages)."""
    return "llm" if lang == "en" else f"llm_{lang}"


def template(g, ply, a):
    t, sf = a["toby"], a.get("sf")
    mover = "White" if ply % 2 == 0 else "Black"
    top = t["moves"][0] if t["moves"] else None
    s = f"{mover} to move: most players at this level would choose {top['san']} ({pct(top['p'])})." if top else ""
    if sf and top and sf["best"] != top["uci"]:
        s += f" The engine prefers {sf['bestSan']}."
    s += f" Practical chances: White {pct(t['wdl'][0])}, draw {pct(t['wdl'][1])}, Black {pct(t['wdl'][2])}."
    return s.strip()


class Describer:
    def __init__(self, cfg, tournament, publish):
        c = cfg["llm"]
        self.cfg, self.t, self.publish = c, tournament, publish
        self.model = c.get("model", "gpt-6.2-sol")
        self.url = c.get("url", "https://api.openai.com/v1/chat/completions")
        self.workers = c.get("workers", 6)
        self.timeout = c.get("timeout_s", 20)
        self.cap = float(c.get("daily_cap_usd", 20))
        self.price_in = float(c.get("usd_per_m_input", 2.0))
        self.price_out = float(c.get("usd_per_m_output", 10.0))
        # Azure OpenAI (v1 API: https://<resource>.openai.azure.com/openai/v1/chat/completions, model = deployment
        # name, header api-key) or OpenAI directly (Authorization: Bearer).
        self.azure = ".azure.com" in self.url
        self.key = read_secret("AZURE_OPENAI_API_KEY" if self.azure else "OPENAI_API_KEY")
        # every prompt = the shared audience, voice and rules (prompts/common.txt) + its own task
        ev = cfg["event"]
        common = (APP / "prompts" / "common.txt").read_text(encoding="utf-8").rstrip() + "\n"
        for k, v in (("{event_name}", ev["name"]), ("{event_kind}", ev["kind"]), ("{audience}", ev["audience"])):
            common = common.replace(k, v)
        self.system = common + (APP / "prompts" / "system.txt").read_text(encoding="utf-8")
        self.explain_system = common + (APP / "prompts" / "explain.txt").read_text(encoding="utf-8")
        self.position_system = common + (APP / "prompts" / "position.txt").read_text(encoding="utf-8")
        self.langs = cfg.get("_llm_lang") or {}  # interface language code -> language the texts are written in
        self.page_langs = list(cfg.get("_langs") or ["en"])
        self.explain_cap = float(c.get("explain_daily_cap_usd", 5))
        self.spent_explain = {}  # date -> usd, on-request explanations (separate budget)
        self._session = None
        self.q = asyncio.Queue()
        self.spent = {}  # date -> usd
        self.stats = {"llm_done": 0, "llm_template": 0, "llm_dropped": 0, "llm_errors": 0}
        if not self.key:
            log.warning("API key missing (secrets.env): AI descriptions use the template only")

    async def enqueue(self, job, live):
        if live:
            await self.q.put(job)

    def start(self):
        for i in range(self.workers):
            asyncio.create_task(self.worker(i))

    def today_spent(self):
        return self.spent.get(datetime.date.today().isoformat(), 0.0)

    def out_langs(self):
        """Languages each text is written in, in one call: English first, then the page's other languages."""
        return ["en"] + [c for c in self.page_langs if c != "en" and c in self.langs]

    def with_langs(self, system):
        """The prompt plus the answer format: one JSON object with the English text and faithful translations, so
        the languages cannot contradict each other (and the facts are sent once)."""
        others = [c for c in self.out_langs() if c != "en"]
        keys = ", ".join(['"en" (English)'] + [f'"{c}" ({self.langs[c]}, a faithful translation of the English '
                                               'text: same facts, same order, same moves)' for c in others])
        return (system.rstrip() + f"\n\nAnswer with a JSON object only, with these keys: {keys}. Write the English "
                "text first. Keep the moves exactly as given, in standard algebraic notation with English piece "
                "letters (Nf3, Bxe5, O-O). In every language, use the everyday chess words of that language and "
                "write the names of the sides (White, Black) with a capital letter.\n")

    def split(self, text):
        """{lang: text} from the model's JSON answer (a plain-text answer counts as English)."""
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`").removeprefix("json").strip()
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            return {"en": text.strip()}
        if not isinstance(d, dict):
            return {"en": text.strip()}
        return {k: str(v).strip() for k, v in d.items() if k in self.out_langs() and str(v).strip()}

    async def call(self, session, user, system=None):
        """One request; supports the Responses API (url ending in /responses) and Chat Completions."""
        system = self.with_langs(system or self.system)
        user += "\n\nAnswer with the JSON object described in the instructions."  # JSON mode wants "json" in the input
        responses = self.url.rstrip("/").endswith("/responses")
        max_tokens = int(self.cfg.get("max_tokens", 1500))
        effort = self.cfg.get("reasoning_effort")
        if responses:
            body = {"model": self.model, "instructions": system, "input": user, "max_output_tokens": max_tokens,
                    "text": {"format": {"type": "json_object"}}}
            if effort:
                body["reasoning"] = {"effort": effort}
        else:
            body = {"model": self.model, "messages": [{"role": "system", "content": system},
                                                      {"role": "user", "content": user}],
                    "max_completion_tokens": max_tokens, "response_format": {"type": "json_object"}}
            if effort:
                body["reasoning_effort"] = effort
        headers = {"api-key": self.key} if self.azure else {"Authorization": f"Bearer {self.key}"}
        async with session.post(self.url, json=body, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {json.dumps(data)[:300]}")
        u = data.get("usage", {})
        tin = u.get("input_tokens", u.get("prompt_tokens", 0))
        tout = u.get("output_tokens", u.get("completion_tokens", 0))
        cost = tin * self.price_in / 1e6 + tout * self.price_out / 1e6
        day = datetime.date.today().isoformat()
        self.spent[day] = self.spent.get(day, 0.0) + cost
        if responses:
            text = data.get("output_text") or "".join(
                c.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
                for c in item.get("content", []) if c.get("type") == "output_text")
        else:
            text = data["choices"][0]["message"]["content"] or ""
        text = text.strip()
        if not text:
            raise RuntimeError(f"empty answer (status {data.get('status')}, usage {u})")
        log.info("llm %d+%d tokens, $%.5f", tin, tout, cost)
        return text, cost

    async def coach_texts(self, session, g, ply, a):
        """The coach text of position ply of game g in every language: {lang: {source, text, usd?, ms}};
        template sentences without a key, past the daily cap or when the call fails."""
        t0 = time.time()
        out = {}
        if self.key and self.today_spent() < self.cap:
            try:
                text, cost = await self.call(session, facts(g, ply, a))
                for i, (lang, s) in enumerate(icons(self.split(text), icon_allowed(g, ply)).items()):
                    out[lang] = {"source": "llm", "text": s, **({"usd": round(cost, 5)} if i == 0 else {})}
                self.stats["llm_done"] += 1
            except Exception as e:
                self.stats["llm_errors"] += 1
                log.warning("llm call failed: %s", e)
        for lang in self.out_langs():
            if lang not in out:
                out[lang] = {"source": "template", "text": template(g, ply, a)}
                self.stats["llm_template"] += 1
        ms = round((time.time() - t0) * 1000)
        for res in out.values():
            res["ms"] = ms
        return out

    async def worker(self, idx):
        async with aiohttp.ClientSession() as session:
            while True:
                job = await self.q.get()
                g = self.t.games.get(job["key"])
                ply = job["ply"]
                if g is None or not g.is_current(ply, job["fen"]):
                    self.stats["llm_dropped"] += 1
                    continue
                a = g.analysis.get(ply)
                if not a or a.get("fen") != job["fen"] or not a.get("toby") or a.get("llm"):
                    continue
                out = await self.coach_texts(session, g, ply, a)
                if g.fen_at(ply) != job["fen"]:
                    continue
                for lang, res in out.items():
                    a[stage(lang)] = res
                    await self.publish("analysis", {"key": g.key, "ply": ply, "fen": job["fen"], "stage": stage(lang),
                                                    "data": res})

    # ---- on request: the AI coach text of a position (a viewer has the AI coach tab open) --------
    async def describe(self, g, ply, line, a):
        """The coach text for a game position (line empty) or a position of a viewer's line, in every language:
        {lang: {source, text, usd?, ms}}."""
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return await self.coach_texts(self._session, virtual_game(g, ply, line, a), ply + len(line), a)

    # ---- on request: a viewer tapped a candidate move ------------------------------------------
    async def explain(self, g, ply, line, a, uci, sf_after):
        """Two sentences about one candidate move, in every language. g/ply = branch point in the game, line = the
        viewer's own moves after it (uci), a = {sf, toby} of the position, sf_after = Stockfish after the move (or
        None). Returns ({lang: text}, cost) or None when over the explain budget or without a key."""
        if not self.key or self.explain_spent() >= self.explain_cap:
            return None
        v = virtual_game(g, ply, line, a)
        n = ply + len(line)
        if uci is None:  # the viewer asked about the position itself (bar tap)
            return await self._explain_call(facts(v, n, a, coach=False) + "\n\n" + position_extra(v, n, a),
                                            self.position_system)
        board = chess.Board(v.fens[n])
        mv = chess.Move.from_uci(uci)
        san = board.san(mv)
        t = a.get("toby") or {"moves": []}
        m = next((x for x in t["moves"] if x["uci"] == uci), None)
        lines = [facts(v, n, a, coach=False), "", f"The viewer tapped: {san}.", "What it does (computed): " + move_effect_text(board, mv)]
        if m:
            s = f"Players at this level choose it {pct(m['p'])} of the time"
            if m.get("wdl"):
                s += f"; practical chances after it White {pct(m['wdl'][0])} / draw {pct(m['wdl'][1])} / Black {pct(m['wdl'][2])}"
            if m.get("cls"):
                s += f"; model verdict: {m['cls']}" + (f" ({m['mark']})" if m.get("mark") else "")
            lines.append(s + move_quality_text(m) + ".")
        else:
            lines.append("Players at this level rarely choose it (under 2%).")
        sf = a.get("sf")
        if sf and sf.get("best") == uci:
            lines.append("It is Stockfish's best move.")
        if sf_after:
            board.push(mv)
            lines.append(f"After {san}, Stockfish gives {eval_text(sf_after)}, best line {numbered(board, sf_after['pv'][:8])}.")
        return await self._explain_call("\n".join(lines), self.explain_system)

    async def _explain_call(self, user, system):
        if self._session is None:
            self._session = aiohttp.ClientSession()
        text, cost = await self.call(self._session, user, system)
        # explanations have their own budget: move the cost call() booked from the live budget to it
        day = datetime.date.today().isoformat()
        self.spent[day] = self.spent.get(day, 0.0) - cost
        self.spent_explain[day] = self.spent_explain.get(day, 0.0) + cost
        self.stats["explain_done"] = self.stats.get("explain_done", 0) + 1
        return icons(self.split(text), False), cost

    def explain_spent(self):
        return self.spent_explain.get(datetime.date.today().isoformat(), 0.0)

    def status(self):
        return {**self.stats, "explain_spent_today_usd": round(self.explain_spent(), 3), "explain_cap_usd": self.explain_cap, "queue": self.q.qsize(), "spent_today_usd": round(self.today_spent(), 3),
                "cap_usd": self.cap, "key": bool(self.key)}
