"""Fixed values of the program: what the organizer never changes (their settings are in config.py / settings.toml).
Numbers that come from a measurement say where they come from."""

# ---- Toby (the human model) -------------------------------------------------------------------------------------
# where each Toby package is looked for: Full ships the CUDA libraries (used with an NVIDIA GPU), Light is CPU only
TOBY_PATHS = {"full": ("/opt/toby-full/Toby/toby", "~/toby-full/Toby/toby"), "light": ("/opt/toby/Toby/toby",)}
TOBY_TIMEOUT_S = 30     # one analysis (first block + deepened block); a hang restarts the process
DEEP_MAX_S = 15.0       # the deepened block is always awaited; only a hang waits longer (then the first block is used)
# Sizing (hardware.plan), measured 9.-10. 12. 2026 on a Ryzen 9 5950X + RTX 4060. A Toby position costs ~3.4 cpu-s
# on the GPU (2.4 of it Toby's own Stockfish children) and 12-14 cpu-s on a CPU only; ~900 MB of video memory per
# process. The worst minute of 40 boards (round start, AI for every game) is ~70 Toby positions and ~50 coach
# packages: 4 GPU processes (~1.4 s each) do ~170/min. Hyperthreading adds only ~17 %, so plan by physical cores.
TOBY_GPU_MAX = 4        # Toby processes on a GPU (more only add memory and contention for the same cores)
TOBY_CPU_PER = 4        # Toby Light: one process per this many vCPUs (each bursts to ~6; positions overlap little)
TOBY_CPU_RANGE = (2, 6)
TOBY_THREADS = {"gpu": 2, "cpu": 3}
TOBY_VRAM_MB = 900
VRAM_SPARE_MB = 1024    # left free on the card
RESERVE_CORES = 1       # vCPUs for the web server, the broadcast stream and the AI calls
SF_POOL = 8             # the coach's Stockfish pool (4 below 8 vCPUs); runs at SF_NICE below Toby

# recalculation on the clock: every RECLOCK_CHECK_S seconds, the current position of an ongoing game is given to
# Toby again when the player to move has used at least RECLOCK_MIN_S seconds and RECLOCK_SHARE of the clock they
# had at the last calculation (practical chances depend on the clock)
RECLOCK_CHECK_S = 30
RECLOCK_MIN_S = 120
RECLOCK_SHARE = 0.10
# a recalculation that moves the chances (W, D or L) by at least this much drops the position's AI coach texts; they
# are written again (Mario 10. 12.: the same 5 points as the smallest mark, ?!)
TEXT_STALE = 0.05

# ---- marks and arrows (grading.py) -----------------------------------------------------------------------------
# ?! ? ?? for a move giving away at least these shares of the expected score against the best likely move; ! and !! for
# a move within MARKS[0] of the best option that scores PRAISE[0] / PRAISE[1] more than the position's average, from
# half-move PRAISE_MIN_PLY on (early on a good move is usually just preparation)
MARKS = (0.05, 0.10, 0.15)
PRAISE = (0.05, 0.10)
PRAISE_MIN_PLY = 12
ARROWS = 3              # arrows: the likeliest moves with p >= ARROW_MIN_P, at most this many (plus ! and !! moves)
ARROW_MIN_P = 0.02
BEST_MIN_P = ARROW_MIN_P  # the best move a mark is measured against is one at least this many players choose (or the likeliest)
MINEFIELD_GLOW = 0.25   # a red glow round the board when this much probability is on ? and ?? moves
MAX_MOVES_SENT = 8      # Toby's moves sent per position

# "moves by rating" graph: the ratings asked from Toby. Every position gets one (Mario 11. 12. 2026), kept with the
# position's analysis: the current position of a game right after its analysis, the others after all analyses
CURVE_GRID = list(range(1000, 2801, 200))
CURVES_KEPT = 2000      # graphs also kept in memory by position (the same opening position in many games)
VIEWER_MAX = 12         # graphs being computed at once; beyond that a request is answered "busy"

# ---- Stockfish: only for the AI coach tab -----------------------------------------------------------------------
# One line per search, a fixed number of nodes on one thread from an empty hash, so a position always gets the same
# line (1M nodes: about depth 22, 1.35 s; measured 10. 12. 2026). The threat search (the side to move passing) is
# immediate, so fewer nodes find it.
SF_NODES = 1_000_000
THREAT_NODES = 300_000
COACH_CURVE_WAIT_S = 4  # s: the AI coach waits this long for the position's "moves by rating" graph
SF_PV_MIN = 6           # plies: a shorter line from a search cut by the node limit is replaced by the last whole one
SF_HASH_MB = 64
SF_NICE = 5             # the coach's Stockfish pool runs below Toby (nice +5)
SF_SAFETY_S = 10        # a cap per search on an overloaded machine (nodes decide normally)

# ---- AI coach -----------------------------------------------------------------------------------------------------
LLM_TIMEOUT_S = 30
LLM_MAX_TOKENS = 1500
LLM_EFFORT = "low"
# USD per million tokens (input, output) by model name; an unknown model is counted at the first one's price
LLM_PRICES = {"gpt-6.2-sol": (2.0, 10.0), "gpt-6-sol": (2.0, 10.0), "gpt-6-luna": (0.10, 0.50)}
COACH_PER_HOUR = 120    # AI texts one viewer's address may have written per hour
COACH_WAIT_S = 25       # how long a request for a text waits for Toby's analysis of the position
# Every position gets its text without being asked (Mario 11. 12. 2026), as soon as Toby's answers for it and the
# position before are there: the current positions of ongoing games first, then the rest, each game in move order
# (a text reads the earlier ones). Up to AUTO_PARALLEL texts of current positions at a time; the rest (earlier
# positions, earlier rounds) has its own few slots, fewer while games are live, so it never holds up a current
# position's text or fills the Stockfish pool (a text takes up to 4 of its searches). A failed one is tried again
# after RETRY_S.
COACH_AUTO_S = 1
COACH_AUTO_PARALLEL = 4
COACH_BACKFILL_PARALLEL = 2   # nothing live (between rounds, after a restart)
COACH_BACKFILL_LIVE = 1       # while games are live
COACH_RETRY_S = 600

# ---- saved games (store.py) -------------------------------------------------------------------------------------
SAVE_S = 10             # changed games are written this often (and when the program stops)

# ---- Lichess --------------------------------------------------------------------------------------------------------
LICHESS = "https://lichess.org"
USER_AGENT = "humanboard/0.2"

# ---- demo -----------------------------------------------------------------------------------------------------------
# a move every (time really taken x speed) seconds, between MIN_S and MAX_S; a finished game restarts after FINAL_S;
# a new position's arrows appear FIRST_DELAY seconds after the move, their colours and marks DEEP_DELAY later, an AI
# text AI_DELAY after it is asked for (random within the ranges, like a live server)
DEMO_MIN_S, DEMO_MAX_S, DEMO_FINAL_S = 3, 40, 300
DEMO_FIRST_DELAY = (0.3, 1.0)
DEMO_DEEP_DELAY = (1.0, 3.0)
DEMO_AI_DELAY = (2.0, 4.0)
