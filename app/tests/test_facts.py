"""The AI coach's facts (humanboard/facts.py): lines in words, the threat, the trap, the off-list wording, the
arrows, the summary of a position without news."""
import chess

from humanboard.facts import (confirmed_trap, line_outcome, line_text, off_list_text, rating_text, shown_arrows, sided,
                              threat_board, threat_lines, trap_move)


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
