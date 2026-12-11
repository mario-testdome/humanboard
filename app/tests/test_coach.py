"""The AI coach: its Stockfish searches, the brief it writes from (humanboard/coach_brief.py: lines in words, the
threat, the trap, the form and memory of a text, openings) and the call to the model (coach.py)."""
import asyncio

import chess

from humanboard import constants as C
from humanboard.coach_brief import confirmed_trap, line_outcome, line_text, off_list_text, rating_text, sided, threat_lines
from humanboard.engines import parse_block
from humanboard.grading import grade, shown_arrows, threat_board, toby_summary, trap_move
from humanboard.server import Hub
from helpers import BLOCK, pgn, tournament


def test_line_is_not_cut_in_the_middle_of_a_trade():
    b = chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    # Rxd5 is not answered (nothing takes back): White wins a pawn only if the value agrees
    txt, n, _ = line_outcome(b, ["d2d5"], cp_white=500)
    assert n == 1 and "White wins a pawn" in txt
    txt, n, _ = line_outcome(b, ["d2d5"], cp_white=0)
    assert txt is None
    # a line that stops right after a capture that can be taken back at once is cut before it
    b2 = chess.Board("3rk3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    txt, n, _ = line_outcome(b2, ["d2d5"], cp_white=50)
    assert n == 0


def test_line_text_numbers_the_moves_and_tells_the_outcome():
    b = chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    assert line_text(b, {"pv": ["Rxd5"], "pvUci": ["d2d5"], "cp": 500, "mate": None}) == "White 1.Rxd5; White wins a pawn"
    # a line is given 4 to 8 half-moves
    pv = ["Kd8", "Ke2", "Ke8", "Ke1", "Kd8", "Ke2", "Ke8", "Ke1", "Kd8", "Ke2"]
    uci = ["e8d8", "e1e2", "d8e8", "e2e1", "e8d8", "e1e2", "d8e8", "e2e1", "e8d8", "e1e2"]
    txt = line_text(chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 b - - 0 1"), {"pv": pv, "pvUci": uci, "cp": 0, "mate": None})
    # every move with its side; a line that keeps material level says nothing about it
    assert txt.count("K") == 8 and txt.startswith("Black 1...Kd8, White 2.Ke2") and ";" not in txt


def test_no_null_move_in_check():
    assert threat_board(chess.Board("4k3/8/8/8/8/8/4q3/4K3 w - - 0 1")) is None


def test_threat_counts_only_when_it_wins_something():
    now = {"wp": 0.9}
    board = chess.Board("3rk3/8/8/8/8/8/2Q5/3R2K1 w - - 0 1")
    threat = {"fen": threat_board(board).fen(), "pv": ["Rxd1+", "Qxd1"], "pvUci": ["d8d1", "c2d1"], "cp": 0,
              "mate": None, "wp": 0.5}
    lines, size = threat_lines(board, now, threat)
    assert size is None and "no serious threat" in lines[0]  # a rook for a rook: nothing won
    board = chess.Board("3rk3/8/8/8/8/8/8/3R2K1 w - - 0 1")    # the rook on d1 undefended
    threat = dict(threat, fen=threat_board(board).fen(), pv=["Rxd1+", "Kg2"], pvUci=["d8d1", "g1g2"], cp=-500, wp=0.1)
    lines, size = threat_lines(board, now, threat)
    assert size == "decisive" and "Black 1...Rxd1+; Black wins a rook" in lines[0]  # shown up to the gain


def test_trap_is_a_marked_move_many_players_choose():
    t = {"final": True, "moves": [{"uci": "a", "p": 0.5, "cls": "good"}, {"uci": "b", "p": 0.3, "cls": "mistake"},
                                  {"uci": "c", "p": 0.05, "cls": "mistake"}]}
    assert trap_move(t)["uci"] == "b"
    t["moves"][1]["p"] = 0.05
    assert trap_move(t) is None
    assert trap_move(dict(t, final=False)) is None


def test_off_list_move_wording_states_what_is_known():
    t = {"moves": [{"uci": "e7e5", "p": 0.5}, {"uci": "c7c5", "p": 0.12}], "nMoves": 20}
    assert "not among the 2 moves" in off_list_text(t)
    assert "almost never" in off_list_text(dict(t, nMoves=2))


def test_sided_names_the_side_of_every_move():
    assert sided(chess.Board(), ["e4", "e5", "Nf3"]) == "White 1.e4, Black 1...e5, White 2.Nf3"


def test_a_trap_needs_the_line_to_confirm_it():
    board = chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    t = {"final": True, "moves": [{"uci": "d2d5", "san": "Rxd5", "p": 0.5, "cls": "good", "es": 0.7},
                                  {"uci": "d2d3", "san": "Rd3", "p": 0.3, "cls": "mistake", "mark": "mistake",
                                   "es": 0.5}]}
    now = {"uci": "d2d5", "pv": ["Rxd5"], "pvUci": ["d2d5"], "cp": 500, "mate": None, "wp": 0.9}
    fine = {"uci": "d2d3", "pv": ["Rd3"], "pvUci": ["d2d3"], "cp": 480, "mate": None, "wp": 0.88}
    assert confirmed_trap(board, t, {"now": now, "trap": fine}) is None  # Stockfish finds it fine: no trap
    bad = dict(fine, cp=50, wp=0.55)
    assert confirmed_trap(board, t, {"now": now, "trap": bad})["san"] == "Rd3"


def test_arrows_are_the_ones_the_page_draws_and_say_what_strength_changes():
    t = {"moves": [{"uci": "a", "san": "A", "p": 0.6}, {"uci": "b", "san": "B", "p": 0.2},
                   {"uci": "c", "san": "C", "p": 0.1}, {"uci": "d", "san": "D", "p": 0.05},
                   {"uci": "e", "san": "E", "p": 0.01, "mark": "excellent"}]}
    assert [m["san"] for m in shown_arrows(t)] == ["A", "B", "C", "E"]
    curve = {"grid": [1400, 1800, 2200, 2600], "moves": [{"uci": "e", "san": "E", "ps": [0.0, 0.02, 0.07, 0.13]}]}
    assert rating_text(curve, "e", 1750) == "2% of players rated about 1800 choose it, 13% of players rated 2600"
    assert rating_text(curve, "e", 2550) is None  # the players are about 2600 themselves


# ---- the AI coach -----------------------------------------------------------------------------------------------------
class FakeSF:
    def __init__(self):
        self.asked = []

    async def analyse(self, fen, root=None, nodes=None):
        self.asked.append((fen.split()[1], root, nodes))
        b = chess.Board(fen)
        mv = chess.Move.from_uci(root) if root else next(iter(b.legal_moves))
        return {"uci": mv.uci(), "san": b.san(mv), "cp": 20, "mate": None, "wp": 0.52, "pv": [b.san(mv)],
                "pvUci": [mv.uci()], "depth": 20, "ms": 5}


def coach_game(played="f2f3"):
    """Game after 1.<played> e5 with Toby's final answers, the first move marked by them."""
    t = tournament()
    g, _, _ = t.upsert(0, {"group": "A"}, pgn([played, "e7e5"]))
    res = toby_summary(parse_block(BLOCK), white_to_move=True, ply=0)
    res.update(final=True, played={"uci": played})
    grade(res, True, 0)
    g.analysis[0] = {"fen": g.fens[0], "toby": res}
    for ply in (1, 2):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20,
                                                          "moves": [{"uci": "e7e5", "san": "e5", "p": 0.5, "es": 0.6,
                                                                     "cls": "good"}]}}
    return t, g


def test_coach_searches_only_what_the_text_needs():
    from humanboard.analysis import Analyser

    async def go(played, ply):
        t, g = coach_game(played)
        p = Analyser(t.cfg, t, None)
        p.curves[g.fens[ply]] = {"grid": [1000], "moves": []}  # the "moves by rating" graph is there
        sf = FakeSF()
        p.sf_free.put_nowait(sf)
        ai = await p.coach_searches(g, ply)
        assert await p.coach_searches(g, ply) is ai  # kept for every viewer
        return ai, sf.asked
    # 1.e4 is not marked and the position has no trap: the line from here and the threat; Stockfish's move is not
    # one Toby lists, so also the line after Toby's best option (1...e5)
    ai, asked = asyncio.run(go("e2e4", 1))
    assert sorted(ai) == ["best", "curve", "now", "threat"] and ("w", None, C.THREAT_NODES) in asked
    assert ("b", "e7e5", None) in asked and len(asked) == 3 and ai["curve"] == {"grid": [1000], "moves": []}
    # 1.f3?? : also the line after the best option (1.e4) in the position before it
    ai, asked = asyncio.run(go("f2f3", 1))
    assert sorted(ai) == ["best", "better", "curve", "now", "threat"] and ("w", "e2e4", None) in asked
    assert ai["threat"]["fen"].split()[1] == "w"  # Black passing: White moves again


def test_coach_facts_have_no_engine_numbers_or_names():
    from humanboard.coach_brief import brief_text, objective_text
    t, g = coach_game("f2f3")
    ai = {"now": {"uci": "d2d4", "san": "d4", "cp": 900, "mate": None, "wp": 0.95, "pv": ["d4", "d5"],
                  "pvUci": ["d2d4", "d7d5"]}}
    text = brief_text(g, 1, g.analysis[1], ai)
    for word in ("Stockfish", "Toby", "W, A", "cp", "+9"):
        assert word not in text
    assert "Blunder: 1.f3 by White." in text and "Better was White's 1.e4" in text and "How f3 can be punished" in text
    # objective state only where it differs from the practical one
    assert objective_text(ai, {"wdl": [0.3, 0.4, 0.3]}, True).startswith("With perfect play White is winning")
    assert objective_text(dict(ai, now=dict(ai["now"], wp=0.5)), {"wdl": [0.3, 0.4, 0.3]}, True) is None


def white_moves(g, ply, ps):
    """Toby's moves for White at ply: [(uci, san, p, mark or None)]."""
    g.analysis[ply]["toby"]["moves"] = [{"uci": u, "san": s, "p": p, "es": 0.6, "cls": "good", **({"mark": mk} if mk
                                                                                              else {})}
                                        for u, s, p, mk in ps]


def test_a_position_without_news_gets_a_summary_not_an_invitation_to_fill(monkeypatch):
    from humanboard import coach_brief as F
    from humanboard.coach_brief import brief_text
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)  # past the opening: the plan is the topic
    t, g = coach_game("e2e4")
    white_moves(g, 2, [("g1f3", "Nf3", 0.6, None), ("d2d4", "d4", 0.2, None)])
    text = brief_text(g, 2, g.analysis[2], {})
    assert "No big change" in text and "SUMMARY (computed)" in text and "who is pressing" not in text
    assert "Standing: the practical chances are about even." in text and "Topic: Plan." in text
    assert "Main idea: White's 2.Nf3 (likely move)" in text
    white_moves(g, 2, [("g1f3", "Nf3", 0.3, None), ("d2d4", "d4", 0.3, None), ("c2c3", "c3", 0.2, None)])
    text = brief_text(g, 2, g.analysis[2], {})
    assert "that White has a free choice of plans, without naming any move" in text
    assert "differently from the EARLIER TEXTS" in text


def test_quiet_plan_main_idea_is_relative_two_plans_are_equals_and_unseen_moves_are_not_named(monkeypatch):
    from humanboard import coach_brief as F
    from humanboard.coach_brief import brief
    from humanboard.grading import main_move
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)
    t, g = coach_game("e2e4")
    # 0.45 vs 0.30 is exactly 1.5 x: a main idea; 0.40 vs 0.30 is not
    white_moves(g, 2, [("g1f3", "Nf3", 0.45, None), ("d2d4", "d4", 0.30, None)])
    assert main_move(g.analysis[2]["toby"])["san"] == "Nf3"
    white_moves(g, 2, [("g1f3", "Nf3", 0.40, None), ("d2d4", "d4", 0.30, None), ("c2c3", "c3", 0.05, None)])
    assert main_move(g.analysis[2]["toby"]) is None
    text = brief(g, 2, g.analysis[2], {})["text"]
    assert "Two plans: White's 2.Nf3 and White's 2.d4 (both likely moves)" in text  # c3 (5%) is no plan
    # the most common move marked ?: no main idea from it
    white_moves(g, 2, [("g1f3", "Nf3", 0.70, "mistake"), ("d2d4", "d4", 0.20, None)])
    assert main_move(g.analysis[2]["toby"]) is None
    # the main idea's own line (searched as "main"); a quiet text gets no other line, and Stockfish's own move
    # (not a likely move) is not named in it
    white_moves(g, 2, [("g1f3", "Nf3", 0.6, None), ("d2d4", "d4", 0.2, None)])
    ai = {"now": {"uci": "b1c3", "san": "Nc3", "pv": ["Nc3", "Nc6"], "pvUci": ["b1c3", "b8c6"], "cp": 30, "mate": None,
                  "wp": 0.55},
          "main": {"uci": "g1f3", "san": "Nf3", "pv": ["Nf3", "Nc6", "Bb5", "a6"], "pvUci": ["g1f3", "b8c6", "f1b5", "a7a6"],
                   "cp": 30, "mate": None, "wp": 0.55}}
    b = brief(g, 2, g.analysis[2], ai)
    assert "Main idea: White's 2.Nf3 (likely move); its line with perfect play (computed): White 2.Nf3, Black 2...Nc6" \
        in b["text"]
    assert "Nc3" not in b["text"] and b["said"] == {"plan:g1f3": "White's plan Nf3"}
    assert "No percentages, and never call a move popular" in b["text"] and "arrow" not in b["text"].lower()
    assert "Form: QUIET. One sentence, at most 25 words" in b["text"]


def test_decided_needs_a_reason_on_the_board_never_the_rating_alone():
    from humanboard.coach_brief import brief, decided
    t, g = coach_game("e2e4")
    g.white["elo"], g.black["elo"] = 2400, 1500
    for p in (1, 2):
        g.analysis[p]["toby"]["wdl"] = [0.92, 0.06, 0.02]
    # practical chances 0.95 from the rating gap at move 2: not decided
    assert decided(g, 2, g.analysis[2]["toby"], {}) is None
    b = brief(g, 2, g.analysis[2], {})
    assert "Decided" not in b["text"]
    # winning with perfect play is a board reason
    ai = {"now": {"uci": "g1f3", "san": "Nf3", "pv": ["Nf3"], "pvUci": ["g1f3"], "cp": 900, "mate": None, "wp": 0.95}}
    assert decided(g, 2, g.analysis[2]["toby"], ai) == ("White", "with perfect play White is winning")
    b = brief(g, 2, g.analysis[2], ai)
    assert "Topic: Decided." in b["text"] and "no lines and no moves" in b["text"]
    assert b["said"] == {"decided:White": "that White is winning"}
    # material: three pawn units more
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "d7d5", "e4d5", "g8f6", "d5d6", "f6e4", "d6c7", "e4c5", "c7d8q",
                                                "e8d8"]))
    for p in range(11):
        g.analysis[p] = {"fen": g.fens[p], "toby": {"final": True, "wdl": [0.92, 0.05, 0.03], "nMoves": 20, "moves": []}}
    assert decided(g, 10, g.analysis[10]["toby"])[1].startswith("10 pawn units more material")


def test_punishing_line_without_an_outcome_is_not_given_and_a_recapture_is_named():
    from humanboard.coach_brief import brief_text
    t, g = coach_game("f2f3")
    flat = {"uci": "e7e5", "san": "e5", "pv": ["e5", "e4"], "pvUci": ["e7e5", "e2e4"], "cp": -30, "mate": None,
            "wp": 0.45}
    text = brief_text(g, 1, g.analysis[1], {"now": flat})
    assert "How f3 can be punished: Black's 1...e5 (likely move; the line shows nothing concrete" in text
    rare = dict(flat, uci="a7a6", san="a6", pv=["a6", "e4"], pvUci=["a7a6", "e2e4"])
    assert "How f3 can be punished: Black's 1...a6 (a move few players at this level see; the line shows nothing" in \
        brief_text(g, 1, g.analysis[1], {"now": rare})
    # taking back what the last move captured punishes nothing: 1...exd4 Qxd4 is no "punishing" line
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "e7e5", "d2d4", "e5d4"]))
    for ply in range(5):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": [
            {"uci": "d1d4", "san": "Qxd4", "p": 0.8, "es": 0.5, "cls": "good"}]}}
    g.analysis[3]["toby"]["played"] = {"uci": "e5d4", "san": "exd4", "mark": "mistake"}
    back = {"uci": "d1d4", "san": "Qxd4", "pv": ["Qxd4", "Nc6"], "pvUci": ["d1d4", "b8c6"], "cp": 60, "mate": None,
            "wp": 0.6}
    text = brief_text(g, 4, g.analysis[4], {"now": back})
    assert "How exd4 can be punished: White's 3.Qxd4 (likely move; the line shows nothing concrete" in text
    tr = tournament()
    g, _, _ = tr.upsert(0, {"group": "A"}, pgn(["e2e4", "d7d5", "e4d5"]))
    for ply in range(4):
        g.analysis[ply] = {"fen": g.fens[ply], "toby": {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": [
            {"uci": "d8d5", "san": "Qxd5", "p": 0.8, "es": 0.5, "cls": "good"}]}}
    assert "White captured on d5; the usual answer is to take back with Black's 2...Qxd5." in \
        brief_text(g, 3, g.analysis[3], {})


def test_one_ai_call_answers_in_every_language():
    from humanboard.coach import Coach
    d = Coach.__new__(Coach)
    d.langs, d.page_langs = {"en": "English", "hr": "Croatian"}, ["en", "hr"]
    assert d.out_langs() == ["en", "hr"] and '"hr" (Croatian' in d.with_langs("Task.")
    assert 'never "Bijelijev"' in d.with_langs("Task.")  # the Croatian note, only when Croatian is written
    d.page_langs = ["en"]
    assert "Bijelijev" not in d.with_langs("Task.")
    d.page_langs = ["en", "hr"]
    assert d.split('```json\n{"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!", "de": "x"}\n```') == \
        {"en": "Blunder! Qxb7 drops the rook.", "hr": "Gruba pogreška!"}
    assert d.split("Plain text.") == {"en": "Plain text."}


def test_coach_icon_comes_from_the_code_and_the_model_writes_none():
    from humanboard.coach_brief import finish
    t = {"en": "⏰ Black’s clock runs low. 🔥 Wow.", "hr": "⏰ Crni ima manje od pet minuta. 🔥"}
    assert finish(t, "⏰") == {"en": "⏰ Black's clock runs low. Wow.", "hr": "⏰ Crni ima manje od pet minuta."}
    assert finish(t)["en"] == "Black's clock runs low. Wow."


def toby_pos(best, played=None, mark=None, p_best=0.3):
    """A final Toby answer whose best option is best (uci, san); played: (uci, san) of the move played from here."""
    moves = [{"uci": best[0], "san": best[1], "p": p_best, "es": 0.60, "cls": "good"}]
    t = {"final": True, "wdl": [0.3, 0.4, 0.3], "nMoves": 20, "moves": moves}
    if played and played[0] != best[0]:
        moves.append({"uci": played[0], "san": played[1], "p": 0.5, "es": 0.55, "cls": "good"})
        t["played"] = {"uci": played[0], "san": played[1], **({"mark": mark} if mark else {})}
    return t


def skip_game(mark=None):
    """1.e4 e5 2.Nf3 Nc6 3.Bc4 Nf6 4.Nc3: White's best option was d4 at moves 2, 3 and 4 and was never played."""
    t = tournament()
    uci = ["e2e4", "e7e5", "g1f3", "b8c6", "f1c4", "g8f6", "b1c3"]
    g, _, _ = t.upsert(0, {"group": "A"}, pgn(uci))
    for ply in range(len(uci) + 1):
        if ply in (2, 4, 6):
            g.analysis[ply] = {"fen": g.fens[ply], "toby": toby_pos(("d2d4", "d4"), (uci[ply], g.sans[ply]),
                                                                    mark if ply == 6 else None)}
        else:
            nxt = (uci[ply], g.sans[ply]) if ply < len(uci) else ("a7a6", "a6")
            g.analysis[ply] = {"fen": g.fens[ply], "toby": toby_pos(nxt, nxt, p_best=0.6)}
    return g


def test_coach_form_follows_the_importance_of_the_moment(monkeypatch):
    from humanboard import coach_brief as F
    from humanboard.coach_brief import brief, moment
    t, g = coach_game("f2f3")
    assert moment(g, 1, g.analysis[1], {}) == ("key", "Blunder: 1.f3 by White.")
    assert brief(g, 1, g.analysis[1], {})["icon"] is None  # the mark is shown: no icon
    t, g = coach_game("e2e4")
    b = brief(g, 2, g.analysis[2], {})
    assert b["form"] == "quiet" and b["icon"] is None and "changed little" in b["text"]  # only as "do not say"
    assert "Form: QUIET. One or two sentences, at most 40 words" in b["text"]  # 1.e4 e5 is a named opening
    monkeypatch.setattr(F, "OPENING_MAX_PLY", -1)
    b = brief(g, 2, g.analysis[2], {})
    assert "Form: QUIET. One sentence, at most 25 words" in b["text"] and "SUMMARY (computed)" in b["text"]
    assert moment(g, 0, g.analysis[0], {})[0] == "event"
    # a ?! move: a note about the better move, no headline
    g = skip_game("inaccuracy")
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "note" and "again passes on White's 4.d4" in head
    # a Miss by a ? move is an event without an exclamation mark; by a ?? move it stays key
    g.analysis[5]["toby"] = toby_pos(("a7a6", "a6"), ("g8f6", "Nf6"), "mistake")
    g.analysis[6]["toby"]["played"]["mark"] = "mistake"
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "event" and head.startswith("Miss") and "No exclamation mark" in head
    g.analysis[6]["toby"]["played"]["mark"] = "blunder"
    assert moment(g, 7, g.analysis[7], {})[0] == "key"
    # the second Miss in a row (three costly moves in a row) is told as a run, in at most two sentences
    g.analysis[6]["toby"]["played"]["mark"] = "mistake"
    g.analysis[4]["toby"]["played"]["mark"] = "mistake"
    form, head = moment(g, 7, g.analysis[7], {})
    assert form == "event" and head.startswith("Another miss: 4.Nc3 by White") and "third costly move" in head
    assert "off the hook" in head and "No exclamation mark" in head  # only as "do not say"
    assert "Form: EVENT. The headline and at most one more short sentence" in brief(g, 7, g.analysis[7], {})["text"]


def test_time_trouble_only_when_a_threshold_is_crossed():
    from humanboard.coach_brief import moment, time_crossed
    g = skip_game()
    g.clocks = [5000, 5000, 250, 5000, 5000, 5000, 5000]
    assert time_crossed(g, 4) == 300  # White: 5000 before its previous move, 250 now
    g.clocks[2] = 100
    assert time_crossed(g, 4) == 120  # the smallest threshold crossed
    g.clocks[0] = 110
    assert time_crossed(g, 4) is None  # was already under two minutes and stays above one
    t, g = coach_game("e2e4")
    assert moment(g, 2, g.analysis[2], {})[0] == "quiet"
    g.clocks[0] = 250  # White crossed five minutes with 1.e4
    assert moment(g, 2, g.analysis[2], {}) == ("event", "Time trouble: White has under five minutes left.")
    # once per threshold: the increment lifts Black above five minutes, the next move takes it below again: no news
    g = skip_game()
    g.clocks = [5000, 250, 5000, 320, 5000, 290, 5000]
    assert time_crossed(g, 3) == 300  # Black to move, its clock after 1...e5 was 250
    assert time_crossed(g, 7) is None and time_crossed(g, 5) is None
    g.clocks[5] = 100
    assert time_crossed(g, 7) == 120  # a new, lower threshold still counts


def test_standing_is_told_again_only_when_it_changed():
    from humanboard.coach_brief import brief
    t, g = coach_game("e2e4")
    b = brief(g, 2, g.analysis[2], {})
    assert b["standing"] == "even" and "Standing: the practical chances are about even." in b["text"]
    g.analysis[1]["coach"] = {"text": "Black has several plans.", "standing": "even"}
    b = brief(g, 2, g.analysis[2], {})
    assert b["standing"] is None and "Standing: unchanged; do not say who is better." in b["text"]
    g.analysis[1]["coach"]["standing"] = "White:material"
    assert brief(g, 2, g.analysis[2], {})["standing"] == "even"


def test_rating_is_no_reason_in_the_opening():
    from humanboard.coach_brief import standing
    t, g = coach_game("e2e4")
    g.white["elo"], g.black["elo"] = 2400, 1800
    a = {"toby": dict(g.analysis[2]["toby"], wdl=[0.7, 0.2, 0.1], ratings=[2400, 1800])}
    key, line = standing(g, 2, a, {})
    assert key == "White:" and "rated" not in line


def test_a_move_passed_on_again_and_again_is_a_pattern():
    from humanboard.coach_brief import brief_text, skip_pattern
    g = skip_game()
    pat = skip_pattern(g, 7)
    assert pat == {"uci": "d2d4", "san": "d4", "side": "White", "n": 3, "since": 2}
    assert "Pattern: White has passed on d4 for 3 moves in a row (since move 2)" in brief_text(g, 7, g.analysis[7], {})
    g.analysis[2]["toby"] = toby_pos(("c2c3", "c3"), ("g1f3", "Nf3"))  # only twice in a row
    assert skip_pattern(g, 7) is None


def test_openings_are_named_from_the_table():
    from humanboard import openings
    from humanboard.coach_brief import brief_text, opening_lines
    b = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6", "Bb5"):
        b.push_san(san)
    assert openings.name(b) == ("C60", "Ruy Lopez")
    assert openings.san_moves("1. e4 e5 2. Nf3") == ["e4", "e5", "Nf3"]
    g = skip_game()
    lines = opening_lines(g, 6, g.analysis[6]["toby"])
    # the full name, no ECO code
    assert lines[0] == "OPENING (from the opening table; name no other opening or variation): Italian Game: Two Knights Defense."
    # Nc3 is a named continuation among the likely moves (Italian Game: Two Knights Defense, ... or a four knights line)
    assert lines[1].startswith("Named continuations: White's 4.Nc3 (likely move) -> ") and "C5" not in lines[1]
    text = brief_text(g, 7, g.analysis[7], {})
    assert "Topic: Opening." in text and "Form: QUIET. One or two sentences, at most 40" in text
    # out of the named lines for more than OPENING_AFTER plies, or after OPENING_MAX_PLY: nothing
    assert opening_lines(g, 31, {}) == []


def test_opening_name_is_told_once_then_its_family_then_the_plan():
    from humanboard.coach_brief import brief, opening_info
    g = skip_game()
    t6 = g.analysis[6]["toby"]
    full = "Italian Game: Two Knights Defense"
    assert opening_info(g, 6, t6)["key"] == f"opening:{full}"
    # the full name told already: the family; both told: no opening topic
    assert opening_info(g, 6, t6, {f"opening:{full}": "x"})["key"] == "opening:Italian Game"
    assert "(the opening family)" in opening_info(g, 6, t6, {f"opening:{full}": "x"})["lines"][0]
    assert opening_info(g, 6, t6, {f"opening:{full}": "x", "opening:Italian Game": "x"}) is None
    # an opening text among the newest earlier texts: the quiet text moves on to the plan
    g.analysis[5]["coach"] = {"text": "The Italian Game.", "said": {"opening:Italian Game": "the opening name"}}
    b = brief(g, 6, g.analysis[6], {})
    assert "Topic: Plan." in b["text"] and "Topic: Opening." not in b["text"]


def test_what_the_newest_texts_said_is_not_said_again():
    from humanboard import coach_brief as F
    from humanboard.coach_brief import brief, recent_said
    g = skip_game()
    F_max = F.OPENING_MAX_PLY
    try:
        F.OPENING_MAX_PLY = -1
        b = brief(g, 6, g.analysis[6], {})
        assert b["form"] == "quiet" and "plan:" in next(iter(b["said"]))
        key = next(iter(b["said"]))
        # the same plan two plies later, said in one of the 2 newest texts within 4 plies: "still"
        g.analysis[4]["coach"] = {"text": "White can play d4.", "said": {key: "White's plan"}}
        g.analysis[5]["coach"] = {"text": "Black develops."}
        assert key in recent_said(g, 6)
        b = brief(g, 6, g.analysis[6], {})
        assert "Already said recently: White's plan Nc3; say \"still\" in a few words." in b["text"]
        # three newer texts in between: forgotten
        for p in (3, 4, 5):
            g.analysis[p]["coach"] = {"text": "x"}
        g.analysis[2]["coach"] = {"text": "White can play d4.", "said": {key: "White's plan"}}
        assert recent_said(g, 6) == {}
    finally:
        F.OPENING_MAX_PLY = F_max
    # a note about the same better move: kept short with "still"
    g = skip_game("inaccuracy")
    g.analysis[6]["toby"]["played"]["mark"] = "inaccuracy"
    g.analysis[5]["coach"] = {"text": "d4 would have been better.", "said": {"skip:d2d4": "that White did not play d4"}}
    b = brief(g, 7, g.analysis[7], {})
    assert b["form"] == "note" and "Already said recently: that White did not play d4; say it in a few words with " \
                                    "\"still\"." in b["text"]
    # the pattern line is not given again either
    assert "Pattern: White again did not play d4; already said recently" in b["text"]


def test_key_and_event_texts_keep_the_headline_and_shorten_a_repeat():
    from humanboard.coach_brief import brief, threat_said
    t, g = coach_game("e2e4")
    board = chess.Board("3rk3/8/8/8/8/8/8/3R2K1 w - - 0 1")
    nb = board.copy()
    nb.push(chess.Move.null())
    threat = {"fen": nb.fen(), "pv": ["Rxd1+", "Kg2"], "pvUci": ["d8d1", "g1g2"], "cp": -500, "mate": None, "wp": 0.1}
    assert threat_said(threat) == {"threat:d8d1:d1": "the threat Rxd1+ (aimed at d1)"}
    # in a game: the same threat as one of the newest texts -> one sentence
    g.fens[2] = board.fen()
    g.analysis[2]["fen"] = board.fen()
    ai = {"now": {"uci": "d1d8", "san": "Rxd8+", "pv": ["Rxd8+"], "pvUci": ["d1d8"], "cp": 0, "mate": None, "wp": 0.9},
          "threat": threat}
    b = brief(g, 2, g.analysis[2], ai)
    assert b["form"] in ("key", "event") and b["said"] == {"threat:d8d1:d1": "the threat Rxd1+ (aimed at d1)"}
    assert "Already said recently" not in b["text"]
    g.analysis[1]["coach"] = {"text": "Black threatens the rook.", "said": dict(b["said"])}
    b = brief(g, 2, g.analysis[2], ai)
    assert "Already said recently: the threat Rxd1+ (aimed at d1); keep the headline, but explain it in one sentence" \
        in b["text"]


def test_texts_name_moves_without_numbers_and_never_an_unplayed_move_in_the_past():
    from pathlib import Path
    from humanboard.coach import MOVE_NUMBER
    for bad in ("Black's 14...Bd7 is good.", "15.Rc3 wins", "After 3. e4 the", "O-O after 12.O-O"):
        assert MOVE_NUMBER.search(bad), bad
    for good in ("Black's Bd7 is good.", "White has 2 pawns more.", "under 1:30 left", "Rc3, then h5.",
                 "supported from c6. Black's a6", "1. The first sentence"):
        assert not MOVE_NUMBER.search(good), good
    prompts = Path(__file__).resolve().parent.parent / "prompts"
    common = (prompts / "common.txt").read_text(encoding="utf-8")
    system = (prompts / "system.txt").read_text(encoding="utf-8")
    assert "Write every move WITHOUT its number" in common and "then h5 and later" in common  # G1
    assert "Never describe any other move in the past tense" in common  # G2
    assert "(likely move)" in common  # G3
    assert "because of the ratings or the clocks alone" in common  # G4
    assert "always write a move with its number" not in system and "write moves without numbers" in system
    # the prompts' own examples have no numbered moves
    for line in (common + system).splitlines():
        if "never \"14...Bd7\"" in line or "23...Bb7" in line:
            continue
        assert not MOVE_NUMBER.search(line), line


def test_earlier_texts_are_given_newest_two_of_the_last_four_plies():
    from humanboard.coach_brief import brief_text
    g = skip_game()
    for p, s in ((1, "one"), (3, "⚠️ three"), (5, "five"), (6, "six")):
        g.analysis[p]["coach"] = {"text": s}
    text = brief_text(g, 7, g.analysis[7], {})
    assert 'EARLIER TEXTS' in text and '- after 3.Bc4: "five"' in text and '- after 3...Nf6: "six"' in text
    assert '"three"' not in text and '"one"' not in text


def test_coach_text_keeps_its_form_and_standing():
    from humanboard.coach import Coach
    t, g = coach_game("e2e4")
    c = Coach.__new__(Coach)
    c.langs, c.page_langs, c.key, c.fake, c.cap = {"en": "English", "hr": "Croatian"}, ["en", "hr"], "k", None, 10
    c.spent, c.stats = {}, {"done": 0, "errors": 0, "over_cap": 0}

    async def call(user, system=None):
        return '{"en": "White’s plans: several.", "hr": "Bijeli ima više planova."}', 0.001
    c.call = call
    out = asyncio.run(c.write(g, 2, g.analysis[2], {}))
    assert out["en"] == {"text": "White's plans: several.", "form": "quiet", "ms": out["en"]["ms"], "usd": 0.001,
                         "standing": "even", "said": {"opening:King's Pawn Game": "the opening name (King's Pawn Game)"}}
    assert out["hr"]["form"] == "quiet" and "standing" not in out["hr"]


def test_coach_endpoint_says_when_the_ai_is_not_available():
    from aiohttp.test_utils import TestClient, TestServer
    from humanboard.analysis import Analyser
    from humanboard.server import make_app

    class FakeCoach:
        calls = 0

        def available(self):
            return True

        async def write(self, g, ply, a, ai):
            FakeCoach.calls += 1
            await asyncio.sleep(0.02)
            return {"en": {"text": "White wins.", "ms": 1}, "hr": {"text": "Bijeli dobiva.", "ms": 1}}

    async def go():
        t, g = coach_game("e2e4")
        hub = Hub(t)
        p = Analyser(t.cfg, t, hub.publish)
        p.sf_free.put_nowait(FakeSF())
        async with TestClient(TestServer(make_app(t.cfg, t, p, hub))) as c:
            r = await c.post("/api/coach", json={"key": g.key, "ply": 1})
            assert r.status == 503 and (await r.json()) == {"off": True}  # no AI coach
            t.cfg["ai_coach"]["enabled"] = True
            p.coach = FakeCoach()
            rs = await asyncio.gather(*(c.post("/api/coach", json={"key": g.key, "ply": 1, "lang": lg})
                                        for lg in ("en", "hr", "en")))
            assert [(await r.json())["text"] for r in rs] == ["White wins.", "Bijeli dobiva.", "White wins."]
            assert FakeCoach.calls == 1 and g.analysis[1]["coach_hr"]["text"] == "Bijeli dobiva."
            r = await c.post("/api/coach", json={"key": g.key, "ply": 99})
            assert r.status == 400
    asyncio.run(go())
