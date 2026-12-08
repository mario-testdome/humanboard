"""The structured coach facts (humanboard/coachfacts.py) on the positions of the demo game Bro Jacobsen - Anic whose
coach texts Mario approved."""
import chess

from humanboard.coachfacts import line_outcome, move_effect_plus, recapture_text, threat_board


def test_better_move_attacks_both_rooks():
    # after 20...Rxh4: 21.Nf3 attacks the rook on h4, and the rook on e8 already attacks the rook on h8
    b = chess.Board("4R2r/pppk2pp/2nb4/8/3N3r/4Q3/qPP2PPP/4R1K1 w - - 0 21")
    s = move_effect_plus(b, chess.Move.from_uci("d4f3"))
    assert "rook on h4 (newly attacked, undefended)" in s
    assert "rook on h8 (already attacked, undefended)" in s
    assert "double attack" in s


def test_capture_that_cannot_be_taken_back():
    # after 24...Rxe8: 25.Qxe8+ and the king cannot take because the rook on e2 defends e8
    b = chess.Board("4r3/pppk2pp/2N5/8/2q4r/4Q3/1P2RPPb/5K2 w - - 0 25")
    s = recapture_text(b, b.parse_san("Qxe8+"))
    assert s == "it cannot be taken back: the king cannot take because the rook on e2 defends e8"
    assert "attacked by a cheaper piece" not in move_effect_plus(b, b.parse_san("Qxe8+"))  # a king is no attacker here


def test_check_and_attack_on_rook():
    # after 18...Rf4: 19.Re8+ checks and attacks the rook on h8
    b = chess.Board("2k4r/ppp3pp/2nbR3/8/3NQr1B/8/qPP2PPP/4R1K1 w - - 1 19")
    s = move_effect_plus(b, b.parse_san("Re8+"))
    assert "gives check" in s and "rook on h8" in s and "double attack" in s


def test_line_is_not_cut_in_the_middle_of_a_trade():
    b = chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    # Rxd5 is not answered (nothing takes back): White wins a pawn only if the value agrees
    txt, n, _ = line_outcome(b, ["d2d5"], cp_white=500)
    assert n == 1 and "White wins a pawn" in txt
    # a line that stops right after a capture that can be taken back at once is cut before it
    b2 = chess.Board("3rk3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    txt, n, _ = line_outcome(b2, ["d2d5"], cp_white=50)
    assert n == 0


def test_no_null_move_in_check():
    assert threat_board(chess.Board("4k3/8/8/8/8/8/4q3/4K3 w - - 0 1")) is None


def test_quiet_line_keeps_only_big_near_outcomes():
    from humanboard.coachfacts import line_text
    b = chess.Board("4k3/8/8/3p4/8/8/3R4/3RK3 w - - 0 1")
    assert line_text(b, ["Rxd5"], ["d2d5"], cp_white=500) == "Line: Rxd5; White wins a pawn."
    assert line_text(b, ["Rxd5"], ["d2d5"], cp_white=500, quiet=True) == "Line: Rxd5."  # a pawn is not big


def test_threat_search_with_the_programs_stockfish_wrapper():
    import asyncio
    from humanboard.coachfacts import threat_search

    class FakeSF:  # engines.Stockfish.analyse result shape
        async def analyse(self, moves, root=None, nodes=None, fen=None, multipv=None):
            assert moves is None and fen.split()[1] == "b" and multipv == 1
            return {"best": "d8d1", "bestSan": "Rxd1+", "pv": ["Rxd1+"], "pvUci": ["d8d1"], "cp": -900, "mate": None,
                    "wp": 0.04}
    t = asyncio.run(threat_search(FakeSF(), "3rk3/8/8/8/8/8/8/2QRK2B w - - 0 1"))
    assert t["san"] == "Rxd1+" and t["fen"].split()[1] == "b"
