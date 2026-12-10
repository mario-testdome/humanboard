"""The AI coach's facts (humanboard/facts.py): lines in words, the threat, the trap, the off-list wording."""
import chess

from humanboard.facts import line_outcome, line_text, off_list_text, threat_board, threat_lines, trap_move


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
    assert line_text(b, {"pv": ["Rxd5"], "pvUci": ["d2d5"], "cp": 500, "mate": None}) == "1.Rxd5; White wins a pawn"
    # a line is given 4 to 8 half-moves
    pv = ["Kd8", "Ke2", "Ke8", "Ke1", "Kd8", "Ke2", "Ke8", "Ke1", "Kd8", "Ke2"]
    uci = ["e8d8", "e1e2", "d8e8", "e2e1", "e8d8", "e1e2", "d8e8", "e2e1", "e8d8", "e1e2"]
    txt = line_text(chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 b - - 0 1"), {"pv": pv, "pvUci": uci, "cp": 0, "mate": None})
    assert txt.count("K") == 8 and "no material changes hands" in txt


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
    assert size == "decisive" and "1...Rxd1+ 2.Kg2; Black wins a rook" in lines[0]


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
