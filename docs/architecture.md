# Architecture

HumanBoard is one Python program (asyncio, aiohttp) on one server. It follows Lichess broadcasts, analyses every
position with Toby 2, a human-like engine, and serves a static widget plus one Server-Sent Events (SSE) stream per
viewer. Stockfish runs only for the AI coach. All rounds of the broadcasts are kept, and the games with everything
computed for them are saved in one SQLite file (`store.py`), so a restart computes nothing twice. There is no cache
server and no admin interface. The same program in archive mode (`--archive`) serves a copy of that file on a small
server and computes nothing.

```
Lichess broadcast ──PGN stream──▶ ingest ──▶ tournament state ──▶ queue ──▶ Toby processes
                                              ▲      │                            │
viewers ◀──SSE (only what each screen shows)── hub ◀─┼── results ◀───────────────┘
        ──POST (what I look at, coach, moves by rating)──▶ server ──▶ Stockfish pool ──▶ LLM
                                                     └──▶ SQLite file (every 10 s)
```

## Terms

The code, the settings and these documents use these words in one sense each.

| Term | Meaning |
|---|---|
| Broadcast | A tournament's live page on Lichess. Lichess's API calls this object `tour`; HumanBoard says broadcast and *broadcast id* everywhere (the 8-character code at the end of its link). |
| Round | One round of a broadcast, with its own *round id* and its number (from 1, its place in the broadcast). The program streams the round being played and reads the others once. |
| Game | One game of a round. Its key is group, round and board, such as `A-3-7`. |
| Group | A section shown together (Open A). Set per broadcast, or by board ranges within one broadcast. |
| Board | The game's board number in its round. |
| Ply | A half-move: one move by one side. Positions are numbered by ply, 0 being the start position. |
| Position | The board after a given ply of a game; the unit of analysis. |
| Practical chances | Win/draw/loss probabilities for these two players with these clocks (Toby). |
| Expected score | Wins plus half the draws for the player to move. |
| Drop | Expected score a move gives away compared with the best likely move (chosen by at least 2% of players at this level). |
| Job | One position (or one "moves by rating" curve) waiting for a Toby process. |

## Components

| Module | Role |
|---|---|
| `ingest.py` | Follows each configured broadcast: picks the ongoing round, reads its PGN stream, reconnects with backoff, switches rounds, and syncs think times from the round's JSON. |
| `state.py` | Games and their positions (full FEN per ply), clocks, ratings, time controls, results, analysis per ply; board corrections. |
| `analysis.py` | The job queue, the Toby workers, grading of played moves, recalculation on the clock, "moves by rating" curves, and the AI coach's Stockfish searches. |
| `engines.py` | Toby through its own UCI loop; Stockfish through python-chess. |
| `grading.py` | Turns Toby's output into what the page shows: marks (?? ? ?! ! !!), arrows, practical chances, chance of a mistake. |
| `coach_brief.py` | What the AI coach should say: the facts the model gets for a coach text, in words (no engine numbers), and the form of the text. |
| `openings.py` | Opening names by position, from the Lichess opening table in `data/openings`. |
| `coach.py` | The AI coach's call to the model, languages, daily cost cap. |
| `server.py` | The page, JSON endpoints and the SSE hub. |
| `store.py` | The SQLite file of saved games; the saver, export and the archive's read-only use. |
| `config.py` | Reads `settings.toml` (organizer settings only) with their defaults; interface languages. |
| `hardware.py` | Finds Toby (Full or Light) and the GPU, and sizes the processes for the machine. |
| `constants.py` | Every internal value (thresholds, nodes, timeouts, prices), with a comment each. |
| `check.py` | `--check`: settings, engines, broadcast links and AI key, in plain words. |
| `demo.py` | Demo mode: replays games with precomputed analysis; builds the pack. |
| `web/` | The widget: plain ES modules, no build step. Board and move rules by Lichess' chessground and chessops (in `web/vendor`). |

## Ingest

For each broadcast, `BroadcastFollower`:

1. Reads the broadcast (`/api/broadcast/{broadcast id}`) and picks its latest round marked ongoing. If none is,
   it picks the latest round that has started, else the first round. If the settings give the link of a round or a
   game, the program first looks up its broadcast (`/api/broadcast/-/-/{round id}`).
2. Streams `/api/stream/broadcast/round/{id}.pgn`. Lichess first sends every game of the round, then the full PGN of
   a game whenever it changes.
3. Every other round that has started is read once from its PGN export (`/api/broadcast/round/{id}.pgn`), one
   request at a time; after a 429 the rest wait for the next minute. A round that was being followed is read once
   more when the program moves on, so its final moves and results are in.
4. Every minute it reads the broadcast again. When another round becomes current, it keeps the old round's games
   and follows the new one. It also reads the round's JSON for `thinkTime`, so a running clock is known even right
   after a restart.
5. On errors it reconnects with backoff (2 s doubling to 60 s). After a 429 from Lichess it waits 60 s.

Every position of every game is queued for Toby as it arrives. Because only the public broadcast is read, any delay
set on the broadcast applies to HumanBoard too. Two games with one board number in a round (a replaced game left on
Lichess): one without moves never replaces one with moves.

**Rounds on the page.** The rounds of all broadcasts are merged by number (round 3 of Open A and of Open B are one
round 3). A round is live if a broadcast plays it, finished if all have finished it, upcoming if none has started it.
The current round is the highest live one, else the highest one with games. A `rounds` event tells viewers when the
list or the current round changes.

## Saved games

`store.py` keeps one SQLite file (`/app/store/humanboard.sqlite` in Docker, the `store` volume; `HUMANBOARD_STORE`
overrides the path). It has one table `games` (key, round, the whole game as JSON: moves, clocks, players and every
position's analysis, graph and texts) and a small `meta` table (the broadcasts the file belongs to, the round lists).

- **Saving.** Every 10 s (`SAVE_S`) the saver writes the games whose moves or analysis changed (`Game.version()`), in
  a thread, and once more on stopping (SIGTERM). WAL mode; nothing else writes the file.
- **Start.** The games are loaded, then Lichess is read as usual: unchanged games keep their analysis, new moves are
  computed. A file whose broadcasts differ from the settings is renamed with the date and a new one is started.
- **Export.** `python -m humanboard.store export FILE` copies the live file consistently (SQLite backup);
  `info [FILE]` counts games per round. `deploy/export-archive.sh` packs it with the settings for the archive.
- **Archive** (`--archive` or `HUMANBOARD_ARCHIVE=1`, `compose.archive.yaml`). The file is opened read-only
  (`immutable`), no broadcast is followed and no engine, Stockfish or model is started; graphs and texts come only
  from the file (`{none: true}` otherwise).

**Corrections.** When a game's moves change before the last known move (an arbiter fixing a wrongly entered move),
the analysis after the divergence is dropped. Viewers get the moves from the changed index on. When a rating
changes, Toby's results for that game are dropped and computed again.

## Analysis of a position

Every position gets one Toby call, with both ratings, the time control and the clocks at that moment (the clock of
the player to move runs down while they think). The program sends `go infinite` and reads Toby's blocks, which hold
the probability of each move for these players, the practical chances (W/D/L) of the position and each move's W/D/L.

1. **First block** (about 0.3 s on a GPU, 1–2 s on a CPU): published at once (`final: false`) with only the moves and
   their probabilities. The page draws them as neutral grey arrows; there are no chances, marks or colours yet.
2. **Deepened block.** With its Deepening option, Toby then evaluates the positions after its three likeliest moves
   and its best move and sends an updated block. The program always waits for it (at most `DEEP_MAX_S`, 15 s, a hang
   safety; then it keeps the first block, logged). Its moves are graded (Move quality, below), the move played from
   here and the one that led here too, and the result is published (`final: true`): chances, the red glow, marks and
   colours, and any ! or !! move not among the arrows.
3. The game list gets only the chances of current positions.

Stockfish is not part of a position's analysis. It runs only for an AI coach text (see AI coach).

**Recalculation on the clock.** Practical chances depend on the clock. Every 30 seconds (`RECLOCK_CHECK_S`) the
program looks at the current position of each ongoing game and gives it to Toby again once the player to move has
used at least `RECLOCK_MIN_S` (120) seconds and `RECLOCK_SHARE` (10 %) of the clock they had at the last
calculation. If the chances moved by 5 points or more (`TEXT_STALE`, the same step as the smallest mark ?!), an AI text written
for the old chances is dropped and written again.

### Move quality

Marks should say what the player's coach would conclude in a post-game analysis without a computer: did the move
throw away practical chances that a player of this strength had? So a move is judged on the scale of practical
chances for these two players with these clocks (Toby), never by Stockfish's evaluation.

- **A move's value** is the expected score (wins plus half the draws) of the player to move after it, from Toby's
  per-move W/D/L in its deepened block. A played move Toby did not list gets Toby's chances in the position after it
  (`after: true`).
- **The best option** B is the best likely move: the listed move with the highest value among those chosen by at least
  `BEST_MIN_P` (2%) of players at this level, and the likeliest move. The answer names it (`best`, its uci), so the
  page does not repeat the rule. Demo packs made before 13. 12. 2026 get it when they are loaded.
- **Marks** (`constants.MARKS`): ?!, ?, ?? when a move gives away at least 5, 10, 15 points of expected score against
  B (the thresholds Lichess uses on its winning-chances scale). A move most players of this rating choose is marked
  too if it throws chances away; one that hardly changes the practical result is not. From half-move `PRAISE_MIN_PLY`
  (12) on, a move within 5 points of B gets ! or !! when it scores 5 or 10 points more than what players of this
  rating score here on average (`PRAISE`).
- **The played move** is graded from the same values as its arrow, so its arrow and its mark in the move list agree.
- **Chance of a mistake** (the red glow) is the total probability of the ? and ?? moves.
- **On the page** each mark has one colour everywhere (`web/style.css`, `--m-*`): ?? `#d32f2f`, ? `#ef6c00`, ?!
  `#f2b600`, ! `#22ac38`, !! `#14b8a6`; a move without a mark is a grey arrow (`#6b7280`) without a badge; the first
  block's arrows are a lighter grey (`--m-first`). Arrows: the `ARROWS` likeliest moves with p >= `ARROW_MIN_P`,
  plus every ! or !! move not among them; width by p (16 / 12 / 8 of 1/64 square at p >= 50 % / 10-50 % / below);
  the tap area does not depend on the width. A move Toby does not list (picked in the "moves by rating" graph) is a
  dashed grey arrow.
- **Bubbles** show Toby's numbers only, nothing is computed for them. A tapped arrow: the move, how many players at
  this level choose it (`<1%` for a played move Toby did not list) and its mark, then a table of chances in White's
  view (1-0, ½-½, 0-1) with a bar per row: the position before the move, the move, and B (when the move is B, its
  row is labelled "Best" and the third row stays empty, so the card does not change size). No sentences. The piece that just moved (or its badge) opens the same
  card as the arrow of that move in the position before it. The bar: the chances and the chance of a mistake.

Toby's printed "score cp" is its own W/D/L turned into centipawns, not a Stockfish value (Toby's source,
`toby_uci.py` `q_to_cp`), so it is not used. Toby's internal Stockfish only shapes the move probabilities; a move's
W/D/L comes from its network on the position after the move, and Deepening is Toby's own, calibrated way of looking
one move further.

## Queue

One `JobQueue` for the Toby processes. A job's rank is computed when a worker takes it, so it always reflects what
viewers look at now:

| Rank | What |
|---|---|
| 0 | A position on a viewer's board, one the AI coach is waiting for, and a "moves by rating" curve someone asked for |
| 1 | The current position of every ongoing game (and of the current round's games), then its curve |
| 2 | Other positions of games someone has open, the moves after the viewed one first, nearest first |
| 3 | Everything else: first the current round's and ongoing games' positions, then their curves, then positions of earlier rounds (read after a restart), then their curves |

Within a rank, the oldest job goes first.

**Graphs and texts for every position.** After a position's deepened block its "moves by rating" curve is queued
(`want_curve`; a curve already computed for the same position in another game is copied). The AI coach loop
(`coach_loop`, every `COACH_AUTO_S`) writes texts by itself: the current position of every ongoing game in up to
`COACH_AUTO_PARALLEL` calls at once, and in separate slots (`COACH_BACKFILL_LIVE`, 1, while games are live, else
`COACH_BACKFILL_PARALLEL`, 2) so that they never hold up a current position or fill the Stockfish pool, game by game, the first position without a text (current round first,
then by round, group and board), so each game's texts are written in move order and can read the earlier ones. A
position whose analysis or curve went missing is queued again (`COACH_RETRY_S`). A job already queued is not queued twice. Running jobs are never
interrupted. The widget tells the server what it is looking at (`POST /api/sub` with the game and ply); a disconnect
clears the viewer's entry.

## Streaming to viewers

Each viewer opens one SSE stream, `GET /events?rows=<groups or *>&round=<n>&game=<key>`. The first message is
`hello` with a client id, then a `snapshot` with the rounds and the current round's games; another round's list comes
from `GET /api/round/{n}`. The viewer then updates its subscription with
`POST /api/sub` whenever the screen changes. The hub sends each client only what it shows:

| Event | Sent to | Content |
|---|---|---|
| `game` | viewers of that game | Game meta plus moves (and FENs) from the first changed index |
| `analysis` | viewers of that game | One result for one ply (`toby`, first or deepened; `coach`, `coach_hr`) |
| `row` | viewers of the game's group and round in the list (no round: the current one) | Game meta without moves |
| `rowa` | the same | Practical chances of the current position only |
| `broadcast` | everyone | Round name and status (live, finished, reconnecting) |
| `rounds` | everyone | The round list and the current round, when they change |
| `snapshot` | a new connection | The rounds and the current round's games |

A client that cannot keep up (2000 queued messages) is disconnected and reconnects by itself (`retry: 3000`). A
keepalive comment goes out every 15 s.

The full game (`GET /api/game/{key}`, moves plus all analysis) is serialised and gzipped once per change and
shared by all viewers.

## HTTP API

| Method and path | Purpose |
|---|---|
| `GET /` | The widget page, with the event's title, short name, colour and languages filled in |
| `GET /static/...` | Widget files (browsers revalidate them, so updates reach viewers on reload) |
| `GET /events` | SSE stream (above) |
| `GET /api/state` | The rounds, the current round's games, the broadcasts, and the values the widget uses |
| `GET /api/round/{n}` | The games of round n (list rows) |
| `GET /api/game/{key}` | One game with all analysis |
| `GET /api/status` | `machine` (what the program started), clients, queue sizes per rank, viewed positions, counters, latencies of the last 10 minutes (`first`, `marks`, `searches`, `coach`), AI spending, `archive`, rounds |
| `POST /api/sub` | `{id, rows, round, game, view}`: what a client shows |
| `POST /api/byrating` | `{key, ply}`: move distributions for ratings 1000 to 2800 (saved with the position) |
| `POST /api/coach` | `{key, ply, lang}`: the AI coach text; `503 {off: true}` when the AI is not available, `409 {notready: true}` when Toby's analysis did not come in time, `429 {limit: true}` past the per-viewer limit; `{none: true}` in the archive when no text was saved |

Limit per viewer address: 120 coach texts an hour that are not written yet. AI texts are written once per position,
then shared and saved.

## AI coach

The AI coach is off unless `enabled = "on"` under `[ai_coach]` (off since 11. 12. 2026: "moves by rating" is then the
only panel under the board, without tabs, and no coach text, search or model call runs, also not in the demo).

- **When.** For every position of every game, by itself (see Queue), and at once for a position a viewer has the AI
  coach tab open on. Requests for the same position while it is written wait for that one call. The daily cap
  (`daily_limit_usd`) stops both; a text costs about $0.0075, so 40 boards cost about $24 a round.
- **Evidence.** First the position's Toby analysis (the deepened block). Then up to four Stockfish searches side by
  side in the Stockfish pool (`Analyser.coach_searches`), each limited by nodes, so the same position always gets the
  same lines:
  - **now**: the best line from here (`SF_NODES`, 1M);
  - **threat**: the opponent's best move if the side to move passed (`THREAT_NODES`, 300k);
  - **better**: after Toby's best option in the previous position, when the last move got ?!, ? or ?? (1M);
  - **trap**: after a move at least 8 % of players choose here that Toby marks ? or ?? (1M);
  - **best**: then, only when Stockfish's own move has no arrow on the board or one marked ?!, ? or ??: the line after
    Toby's best option (1M). The coach shows the move the arrows recommend; Stockfish only explains it.

  A search stopped by its node limit in the middle of an iteration often reports only the first move or two of its
  line; the line and value of the last report with a whole line (`SF_PV_MIN` half-moves) are used instead. Beside the
  searches, the position's "moves by rating" graph, if it comes within `COACH_CURVE_WAIT_S`.
- **Facts** (`coach_brief.py`): the story of the last moves, the last move and its mark, the position (material and
  pieces in words), the threat (shown up to the point where it wins something), the arrows the reader sees with their
  marks, widths and roles (most common, only move, a strong move few players find, a trap) and, from half-move 16,
  how often players rated 2600 choose them when that differs, the practical chances, and lines of 4 to 8 half-moves
  with their outcome in words. Every move carries its side ("White 23.Rc3, Black 23...Bb7"). A trap is called a trap
  only when its Stockfish line confirms Toby's mark, and a line that contradicts the mark it should explain is left
  out. A line that keeps material level says nothing about it. No engine numbers: what Stockfish thinks with perfect
  play is said in words only when it differs from the practical chances. Player names are never sent.
- **Form** (`coach_brief.moment`). The program chooses what the text leads with and its shape, which follows the
  importance of the moment:
  - *key* (a forced mate, a ? or ?? move, a ! or !! move, a big swing, a decisive threat, an only move fewer than half
    the players find): a headline and up to two sentences, at most 75 words;
  - *event* (a large threat, a common only move, a minefield of 30 % or more, a confirmed trap, a hidden ! or !! move,
    a move far more common among strong players, the clock of the player to move crossing 5 min, 2 min, 1 min or 30 s
    since that player's previous move, the start of the game, a Miss by a ? move): a headline and one reason, at most
    35 words;
  - *note* (a ?! move): one sentence of at most 20 words, no headline, on what the better move would have done;
  - *quiet* (nothing else): no headline, one sentence of at most 25 words (two and 40 words in the opening): the main
    idea (a move half the players choose) or "several plans are possible", a repeated pattern or the opening; who is
    better and why (material, rating from half-move 16, clock, a position harder to play than it is) only when that
    changed.
  The form is stored with the text (`form` in every `coach`/`coach_<lang>` entry) and reaches the page with it.
- **Memory.** A quiet text tells who is better only when the standing (the favoured side or "even" and the kinds of
  reasons) differs from the one stored with the newest earlier text that told it, within 10 half-moves (`standing` in
  the `coach` entry). A best option the side that moved passed on three or more turns in a row (and can still play) is
  given as a pattern, to be said once. The English texts of up to two of the last four half-moves are given as
  EARLIER TEXTS, so that the text does not repeat them but still makes sense alone. Clock: Toby's clocked move
  distribution differs from the clock-free "moves by rating" curve by 15 points or more in only 1 of ~1,460
  move/position pairs of the demo games (even under 2 minutes), so there is no "time changes the move choice" fact.
- **Openings** (`openings.py`). Up to half-move 30, while the position is named or at most 4 half-moves after the last
  named one, the facts give the opening's name and ECO code and the moves of the side to move that lead to other
  named positions, with how often players choose them. The names come from the Lichess opening table
  (`data/openings/{a,b,c,d,e}.tsv` from https://github.com/lichess-org/chess-openings, CC0 / public domain), looked up
  by position (EPD), so transpositions are found. The model may name only that opening and its typical idea.
- **Style.** Like a commentator: a headline (the news), then the supporting points. Moves are written without their
  number ("Black's Bd7"; the facts carry the numbers only to give the order), in American spelling. The widget shows the last move's mark ("?? Blunder") above the text, or a
  small grey "No big change" for a quiet text; the first sentence is bold only in key and event texts. The icon
  (`coach_brief.ICONS`: mate, threat, swing, time, trap, rescue) is chosen by the program (`coach_brief.icon_hint`), only for key
  and event texts after a move without a mark; the program removes every emoji the model writes, makes curly
  apostrophes straight and puts the icon first in every language.
- **Output.** There is no validator and no template: if the API fails, there is no key, or the daily cap is reached,
  the tab says "AI not available right now".
- **Languages.** The prompts are in English. One call returns a JSON object with the English text and a faithful
  translation into each other interface language (moves stay in English notation), so the languages never
  contradict each other and the facts are sent once.
- **Trying it.** `tools/coach_try.py` runs the whole path (searches, facts, call) on demo positions without a server and
  prints texts, times and cost; `--model` compares two models on the same positions, `--positions` takes exact
  positions (game index:half-move).

## Demo mode

`humanboard/demo.py`; on with `[demo] enabled = "on"`. For us, to get a feel for the page without a tournament.

- **Games.** A PGN with clocks, a `Group` tag and a `DemoRound` tag per game (default `demo/nzc2026.pgn`, eight games
  of New Zagreb Classic 2026 from its public Lichess broadcasts, shown as two groups of two rounds with two games
  each). A pack game belongs to the demo game with the same moves, so tags can change without a new pack. `DemoPlayer` replaces the broadcast followers: the games of
  earlier rounds stand finished, and it feeds each game of the last round into the tournament move by move from the
  first move, so ingest, events and the widget work as in a tournament. A move comes after the
  time the player really took × `speed` (between `DEMO_MIN_S` and `DEMO_MAX_S`); a finished game stays
  `DEMO_FINAL_S` seconds and starts again. Meanwhile the clock of the player to move runs `1 / speed` seconds per
  second. Clock recalculation is off.
- **Pack.** `<games>.v3.pack.json.gz` beside the PGN holds every position's Toby analysis (both blocks' moves,
  regraded with the current rules), and the "moves by rating" curves; the AI coach texts only if `demo ai` was run (the pack in the
  repository has none: the coach is off by default). Nothing is computed while the demo loops and nothing costs money,
  unless the AI coach is turned on: it then writes its texts live.
- **Delays.** A new position's first block is shown after `DEMO_FIRST_DELAY`, the deepened one `DEMO_DEEP_DELAY`
  later, a coach text `DEMO_AI_DELAY` after it is asked for, as on a live server.
- **Making a pack** (on a strong machine):
  - `python -m humanboard.demo build` runs Toby on every position;
  - `python -m humanboard.demo ai [--limit-usd 5] [--redo] [--only 4,7]` adds the coach texts (with the Stockfish
    searches a live server would make), each game's positions in order so that every text sees the earlier ones
    (games side by side); `--only` takes pack game indices from 0. It is resumable and saves every 50 calls.

## Widget

- **Code.** `web/index.html`, `app.js` and `style.css`: vanilla JavaScript, no framework, no build step.
- **Layout.**
  - one column on phones;
  - two columns (board, analysis) from 700 px wide, and on phones held sideways;
  - three columns (game list, board, analysis) from 1100 px wide.
  The board grows and shrinks between fixed limits, and the game list is never taller than the board column.
- **Rounds.** A plain dropdown above the groups (the system's own picker on phones) lists the rounds played so far,
  newest first, for any number of rounds. Rounds not started
  are not listed, except the next one while no round is live ("starts today at 15:00", not selectable). A viewer on
  an earlier round gets a "Back to the live round" link and is not moved on when a new round
  starts. A viewer on the current round moves on with it. A game's link carries its round (`#A-3-7`).
- **Saved settings.** Language, the selected group and the analysis tab are kept in the browser's local storage
  (`hb.*` keys).
- **Viewer's own moves.** Viewers can move pieces to try their own line; "Back to game" returns to the broadcast.
  A line gets no analysis at all: Toby is a model of human play and is reliable only in positions humans reach
  (after a viewer left the queen hanging, it gave the capture about 10 %). The panel says so.
- **Languages.** `web/i18n/*.json`; English is the fallback for missing keys.

## Processes and threads

`hardware.py` sizes the processes for the machine, at start:

- **Toby package and device.** With an NVIDIA GPU (`nvidia-smi`, unless `CUDA_VISIBLE_DEVICES` hides it) and Toby
  Full installed (`/opt/toby-full` or `~/toby-full`), Full runs its network on the GPU; otherwise Toby Light
  (`/opt/toby`) runs on the CPU. The Docker setup downloads Full on a machine with an NVIDIA GPU
  (`compose.gpu.yaml`), else Light; `tools/get_toby.py --package full|light` installs either by hand. The Stockfish used is the one shipped with Toby.
- **Stockfish pool** (AI coach only): 8 processes (4 below 8 vCPUs), one thread each, at `nice +5` so that Toby
  wins the cores at a peak. A process starts when first used.
- **Toby processes:** on a GPU 4 (`TOBY_GPU_MAX`), but no more than one per 2 vCPUs (one vCPU kept for the rest)
  and no more than its free memory holds (0.9 GB each, 1 GB kept free); on a CPU one per 4 vCPUs (one kept), 2 to 6. The pools overlap the cores on purpose: positions arrive in bursts and
  the queue absorbs a short peak.
- **Sizing by measurement** (Ryzen 9 5950X + RTX 4060, 40 boards): a Toby position costs ~3.4 cpu-s on the GPU
  (2.4 of it in Toby's own Stockfish children) and 12-14 cpu-s on a CPU; a coach package ~1.9 cpu-s. The worst
  minute (round start, even with an AI coach text asked for every game) needs ~7 physical cores of a 5950X with a GPU, ~16 without. Plan by
  physical cores: hyperthreading adds only ~17 %. Minimum for the GPU path: 8 cores Zen 4 or newer, an RTX 3060
  8 GB or newer (30xx/40xx), 32 GB RAM.
- `/api/status` shows the outcome (`machine`) and the latencies.
- If a Toby call fails or times out (`TOBY_TIMEOUT_S`, 30 s), the process is killed and restarted; that job is
  skipped. Each Toby runs in its own process group, so killing it also ends its Stockfish children.
- At start, Toby processes left behind by a run that crashed (their parent gone) are killed before the machine is
  sized, since they hold memory and video memory. If the GPU's free memory still allows fewer than 4 Toby processes,
  the log and `--check` say so.
- A fatal error ends the program with exit code 1 (2 for a settings problem), and Docker restarts it.
