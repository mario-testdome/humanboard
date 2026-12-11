"""Opening names for the AI coach, from the Lichess chess-openings dataset (data/openings/{a..e}.tsv, CC0,
https://github.com/lichess-org/chess-openings): a position (EPD: pieces, side to move, castling, en passant) ->
(ECO code, name). The table is built from the pgn column at first use (~3,900 lines, about a second).

A position reached by a transposition gets the name of the first line that reaches it (files in ECO order).
"""
import csv
from pathlib import Path

import chess

DIR = Path(__file__).resolve().parent.parent / "data" / "openings"
_table = None


def san_moves(pgn):
    """'1. e4 e5 2. Nf3' -> ['e4', 'e5', 'Nf3']."""
    return [x for x in pgn.split() if not x.rstrip(".").isdigit() and not x.endswith(".")]


def table(folder=None):
    """{epd: (eco, name)} of every named position."""
    global _table
    if _table is not None and folder is None:
        return _table
    out = {}
    for f in sorted(Path(folder or DIR).glob("*.tsv")):
        with f.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                b = chess.Board()
                try:
                    for san in san_moves(row["pgn"]):
                        b.push_san(san)
                except (ValueError, KeyError):
                    continue
                out.setdefault(b.epd(), (row["eco"], row["name"]))
    if folder is None:
        _table = out
    return out


def name(board):
    """(eco, name) of the position, or None."""
    return table().get(board.epd())
