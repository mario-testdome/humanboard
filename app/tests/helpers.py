"""Shared test data: a Toby answer, PGN and settings builders, a stand-in for Toby."""
import chess
from humanboard import config as config_mod
from humanboard.engines import parse_block
from humanboard.state import Tournament

BLOCK = """info string toby begin stage 3 final 1 moves 3 model network
info string toby move e2e4 san e4 prob 0.55 maia 0.50 wdl 400 350 250 es 0.575
info depth 18 seldepth 25 multipv 1 score cp 30 wdl 400 350 250 nodes 1 pv e2e4
info string toby move d2d4 san d4 prob 0.35 maia 0.30 wdl 390 360 250 es 0.570
info depth 18 seldepth 25 multipv 2 score cp 25 nodes 1 pv d2d4
info string toby move f2f3 san f3 prob 0.05 maia 0.15 wdl 200 300 500 es 0.350
info depth 18 seldepth 25 multipv 3 score mate -3 nodes 1 pv f2f3
info string toby position wdl 395 352 253
info string toby others 0.05 17
""".strip().splitlines()


def pgn(moves, board="1.3", result="*", gid="abcd1234", white_elo="2000", black_elo="1900"):
    b = chess.Board()
    sans = []
    for u in moves:
        mv = chess.Move.from_uci(u)
        sans.append(b.san(mv))
        b.push(mv)
    body = " ".join((f"{i // 2 + 1}. " if i % 2 == 0 else "") + s + " { [%clk 1:29:00] }" for i, s in enumerate(sans))
    return (f'[Event "Test"]\n[Round "{board}"]\n[White "W, A"]\n[Black "B, B"]\n[WhiteElo "{white_elo}"]\n'
            f'[BlackElo "{black_elo}"]\n[TimeControl "5400+30"]\n[Result "{result}"]\n'
            f'[GameURL "https://lichess.org/broadcast/t/r/x/{gid}"]\n\n{body} {result}\n')


def config(**over):
    cfg = config_mod._merge(config_mod.DEFAULTS, over)
    cfg.update(_langs={"en": "EN", "hr": "HR"}, _ai_language={"en": "English", "hr": "Croatian"},
               toby={"path": "/x/toby", "stockfish": "/x/stockfish"},
               _derived={"cores": 4, "device": "cpu", "gpu": None, "toby_processes": 1, "toby_threads": 3,
                         "stockfish_pool": 2})
    return cfg


def tournament(**over):
    return Tournament(config(**over))


class FakeToby:
    """Stands in for engines.Toby in the analyser: answers BLOCK, its first block through on_first."""
    calls = []

    def __init__(self, cfg, idx):
        pass

    async def start(self):
        pass

    async def kill(self):
        pass

    async def analyse(self, key, moves, white, black, base, inc, wt, bt, on_first=None):
        FakeToby.calls.append((len(moves), round(wt), round(bt)))
        raw = parse_block(BLOCK)
        if on_first:
            await on_first(raw)
        return dict(raw, deep=True)
