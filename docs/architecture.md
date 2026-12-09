# Architecture

HumanBoard is one Python program (asyncio, aiohttp) on one server. It follows Lichess broadcasts, analyses every
position with Stockfish and Toby 2, and serves a static widget plus one Server-Sent Events (SSE) stream per viewer.
There is no database, no cache server and no admin interface: all state is in memory and is rebuilt from Lichess
on restart.

```
Lichess broadcast ──PGN stream──▶ ingest ──▶ tournament state ──▶ analysis queue ──▶ Stockfish workers
                                                  ▲                                         │
                                                  │                                   Toby workers
                                                  │                                         │
viewers ◀──SSE (only what each screen shows)── hub ◀──── results ◀─────────────────────────┘
        ──POST (what I look at, my line, explain, coach)──▶ server ──▶ LLM (on request)
```

## Terms

The code, the settings and these documents use these words in one sense each.

| Term | Meaning |
|---|---|
| Broadcast | A tournament's live page on Lichess. Lichess's API calls this object `tour`; HumanBoard says broadcast and *broadcast id* everywhere (the 8-character code at the end of its link). |
| Round | One round of a broadcast, with its own *round id*. The program follows the round being played. |
| Game | One game of the round. Its key is group and board, such as `A-7`. |
| Group | A section shown together (Open A). Set per broadcast, or by board ranges within one broadcast. |
| Board | The game's board number in its round. |
| Ply | A half-move: one move by one side. Positions are numbered by ply, 0 being the start position. |
| Position | The board after a given ply of a game; the unit of analysis. |
| Practical chances | Win/draw/loss probabilities for these two players with these clocks (Toby). |
| Expected score | Wins plus half the draws for the player to move. |
| Drop | Expected score a move gives away compared with the position's value. |
| Job | One position waiting for one engine. Jobs move through two stages: Stockfish, then Toby. |
| Backfill | Analysis of earlier positions of games, after the current ones. |

## Components

| Module | Role |
|---|---|
| `ingest.py` | Follows each configured broadcast: picks the ongoing round, reads its PGN stream, reconnects with backoff, switches rounds, and syncs think times from the round's JSON. |
| `state.py` | Games and their positions (full FEN per ply), clocks, ratings, time controls, results, analysis per ply; board corrections. |
| `pipeline.py` | Job queue with priorities, Stockfish and Toby workers, move re-evaluation, recalculation on the clock, viewer requests. |
| `engines.py` | Stockfish through python-chess; Toby through its own UCI loop. |
| `features.py` | Turns Toby's output into what the page shows: move classes and marks, practical chances, chance of a mistake, re-evaluated moves, "↑". |
| `llm.py` | Facts for the language model, coach texts and explanations, daily cost caps, template fallback. |
| `server.py` | The page, JSON endpoints and the SSE hub. |
| `config.py` | Reads `settings.toml` and maps it onto the internal settings with their defaults; process counts from the core count; interface languages. |
| `check.py` | `--check`: settings, engines, broadcast links and AI key, in plain words. |
| `web/` | The widget: plain ES modules, no build step. Board and move rules by Lichess' chessground and chessops (in `web/vendor`). |

## Ingest

For each broadcast, `BroadcastFollower`:

1. Reads the broadcast (`/api/broadcast/{broadcast id}`) and picks its latest round marked ongoing. If none is,
   it picks the latest round that has started, else the first round. If the settings give the link of a round or a
   game, the program first looks up its broadcast (`/api/broadcast/-/-/{round id}`).
2. Streams `/api/stream/broadcast/round/{id}.pgn`. Lichess first sends every game of the round, then the full PGN of
   a game whenever it changes. The first batch is treated as backfill; later changes are live.
3. Every minute it reads the broadcast again. When another round becomes current, it drops the old round's games
   and follows the new one. It also reads the round's JSON for `thinkTime`, so a running clock is known even right
   after a restart (this only corrects when the last move was made; recalculation on the clock has its own timers).
4. On errors it reconnects with backoff (2 s doubling to 60 s). After a 429 from Lichess it waits 60 s.

Because only the public broadcast is read, any delay set on the broadcast applies to HumanBoard too.

**Corrections.** When a game's moves change before the last known move (an arbiter fixing a wrongly entered move),
the analysis after the divergence is dropped. Viewers get the moves from the changed index on. When a rating
changes, Toby's results for that game are dropped and computed again.

## Analysis of a position

A new position goes to our Stockfish and to Toby at the same time (two queues, see below), and viewers get each part
as soon as it is there:

1. **Toby's first answer** (about 0.5 s on a GPU, 1–2 s on a CPU): Toby 2 with both ratings, the time control and
   the clocks at that moment (the clock of the player to move runs down while they think). The program sends
   `go infinite` and reads Toby's final blocks, which hold per-move W/D/L:
   - the probability of each move for these players;
   - the practical chances (W/D/L) of the position;
   - each move's W/D/L.
   The first block is published at once with the arrows and the chances but no marks (`final: false`), and it queues
   our Stockfish's checks of the moves it shows.
2. **The engine** (our Stockfish, `multipv` lines sharing `nodes`, both in `[advanced.stockfish]`): evaluation, best
   move, lines. Every search is limited by nodes, on one thread, from an empty hash, so a position always gets the
   same result whatever ran before (`movetime_ms` is only a safety cap). The Stockfish used is the one shipped with
   Toby. Then, for the AI coach, the threat search (the opponent's move if the side to move passed).
3. **Toby's final answer, with the marks.** With its Deepening option (on), Toby then evaluates the positions after
   its three likeliest moves and its best move, blends them into those moves' values (fitted on game results) and
   sends a second, updated block. The program waits for it at most `deep_wait_s` (see "Time budget"), else it keeps
   the first block (`deep: false`). Its moves are graded (Move quality, below), the move played from here and the
   one that led here too, and the result is published (`final: true`).
4. **Checks** (our Stockfish, `check_nodes`, one search per move): the moves shown (`features.check_set`) that are
   not among the engine's own lines. They start with Toby's first answer, run while Toby deepens, and the final
   answer queues any move it adds. Their lines are what a tap on an arrow shows and what the AI coach uses
   (`sfCheck`, `cpLoss`); each finished check updates the position. They never change a mark.
5. The game list gets only the chances of current positions.

**Time budget.** From a move to everything on the viewer's screen (Toby's first answer, the engine, the marks, an AI
text asked for at once) should take at most `timing.total_s` (10 s) at the 90th percentile. The AI coach needs up to
`ai_p90_s` (p90 of the 664 demo texts: 5.1 s; median 2.9 s) and the stream `margin_s` (0.5 s), so the marks are due
`marks_s` = 4.4 s after a move. Toby's deepened answer is awaited `deep_wait_s` = `marks_s` − p90 of the first
answer (clamped to 0.5–5 s). When live positions wait in Toby's queue longer than `backlog_s` = `marks_s` − p90 of
the first answer − p90 of the deepening, Toby answers with its first block only (backlog relief, `/api/status`
`mode: relief`) until the queue is short again; no position is skipped. The p90s are measured at start (Processes,
below); on Mario's machine (RTX 4060, 4 Toby processes) the timers are 3.8 s and 2.0 s.
**Recalculation on the clock.** Practical chances depend on the clock. The current position of an ongoing game is
given to Toby again once the player to move has used at least `reclock_min_s` seconds and `reclock_share` of the
clock they had at the last calculation. That moment is known in advance, so each game has one timer set for it:

- set when Toby's result for the current position arrives, and set again when the time of the last move is
  corrected from the round's `thinkTime`;
- cancelled when the game gets a new current position (a move, a correction, the result);
- checked again when it fires: if the game is gone (round switch) or no longer at that position, it does nothing.

What viewers look at does not change it, since the game list shows every game's chances. If the chances moved by 3
points or more, AI texts written for the old chances are dropped.

**Reuse.** A search that was already done is not done again (both kept in memory, the latest 20,000 of each):

- **Stockfish**, by position. The refutation line for the AI coach and a viewer's "explain" search the position
  after a likely move; if that move is played, it is the next position's search.
- **Toby**, by game, ply and position, with the ratings and clocks it was given. Reused while both clocks are within
  the recalculation rule above.

### Move quality

Marks should say what the player's coach would conclude in a post-game analysis without a computer: did the move
throw away practical chances that a player of this strength had? So a move is judged on the scale of practical
chances for these two players with these clocks (Toby), never by Stockfish's evaluation.

- **A move's value** is the expected score (wins plus half the draws) of the player to move after it, from Toby's
  per-move W/D/L in its final answer: for its likeliest moves and its best move already deepened by Toby itself.
  A played move Toby did not list gets Toby's chances in the position after it (`after: true`).
- **The best option** B is the listed move with the highest value.
- **Marks** (`[advanced.features]`): ?!, ?, ?? when a move gives away at least 5, 10, 15 points of expected score
  against B (`marks`, the thresholds Lichess uses on its winning-chances scale). A move most players of this rating
  choose is marked too if it throws chances away; one that hardly changes the practical result (for example in a
  position already decided for these players) is not, however much Stockfish dislikes it. From half-move
  `praise_min_ply` (12) on, a move within 5 points of B gets ! or !! when it scores 5 or 10 points more than what
  players of this rating score here on average (`praise`). The arrow colours follow: green keeps the chances,
  yellow is ?!, red is ? or ??.
- **The played move** is graded from the same values as its arrow, so its arrow and its mark in the move list agree.
- **Chance of a mistake** (the red glow) is the total probability of the red moves.

Toby's printed "score cp" is its own W/D/L turned into centipawns, not a Stockfish value (Toby's source,
`toby_uci.py` `q_to_cp`), so it is not used. Toby's internal Stockfish (150k nodes on every move, 250k on the
candidates) only shapes the move probabilities; a move's W/D/L comes from its network on the position after the
move, and Deepening is Toby's own, calibrated way of looking one move further.
## Queue and priorities

Both stages share one `JobQueue` design with four levels, served in this order:

| Level | What |
|---|---|
| `view` | What viewers are looking at right now, first come first served: the game position on a viewer's board, a viewer's own line, the "moves by rating" graph, data for the AI coach. Each viewer looks at whatever they like; their requests queue together (own lines and the rest are refused as busy past 12 at once). |
| `shown` | What screens show anyway: the current position of every game and the final position of finished games. |
| `watched` | The other positions of games someone has open; the moves after the viewed one first. |
| `back` | Everything else (backfill). |

- **Telling the server what is viewed.** The widget tells the server what it is looking at (`POST /api/sub` with the
  game and ply). Queued jobs of that game then move up to `view` and `watched`. A disconnect clears the viewer's
  entry.
- **Running jobs** are never interrupted.
- **Stale jobs.**
  - A job is dropped when its ply no longer has that FEN, after a correction.
  - A live job whose position is no longer current is demoted to backfill, or dropped when `backfill` is off.

## Streaming to viewers

Each viewer opens one SSE stream, `GET /events?rows=<groups or *>&follow=<keys>&game=<key>`. The first message is
`hello` with a client id, then a `snapshot` of all games. The viewer then updates its subscription with
`POST /api/sub` whenever the screen changes. The hub sends each client only what it shows:

| Event | Sent to | Content |
|---|---|---|
| `game` | viewers of that game | Game meta plus moves (and FENs) from the first changed index |
| `analysis` | viewers of that game | One stage's result for one ply (`sf`, `toby`, `llm`) |
| `row` | viewers of the game's group in the list, or followers | Game meta without moves |
| `rowa` | the same | Evaluation or chances of the current position only |
| `broadcast` | everyone | Round name and status (live, finished, reconnecting) |
| `snapshot` | everyone | All games, after a round switch |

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
| `GET /api/state` | Overview of all games and broadcasts, and the thresholds the widget uses |
| `GET /api/game/{key}` | One game with all analysis |
| `GET /api/status` | Process counts, clients, queue sizes per level, viewed positions, counters, live latencies, AI spending |
| `POST /api/sub` | `{id, rows, follow, game, view}`: what a client shows |
| `POST /api/line` | `{key, ply, moves}`: Stockfish for a viewer's own line (up to 40 moves); no Toby, AI coach or graph there |
| `POST /api/byrating` | `{key, ply, moves}`: move distributions for ratings 1000 to 2800 (cached per position) |
| `POST /api/coach` | `{key, ply, moves, lang}`: the AI coach text (one call writes every language; kept per position and language, shared by all viewers) |
| `POST /api/explain` | `{key, ply, moves, uci, lang}`: two sentences on a tapped move; `uci: "position"` for the bar |

Limits per viewer address: 120 coach texts and 30 explanations per hour. AI texts are written once per position
and language, then shared.

## AI coach

The AI coach is off unless `enabled = "on"` under `[ai_coach]`.

- **When.** A coach text is written only when a viewer has the AI coach tab open, unless `auto` is set under `[advanced.llm]`.
- **Input.** The model gets a list of facts computed by the program, never player names:
  - the position and the last 20 plies (10 moves by each side; all moves if fewer), so the plans both players
    have been following are visible;
  - an assessment of the last move;
  - the engines' lines and chances;
  - move qualities;
  - simple tactical facts (loose and pinned pieces, passed pawns, checks, captures);
  - for a likely move that is a mistake, Stockfish's refutation;
  - what stronger players choose;
  - for the coach text, the moment it leads with, chosen by the program (`llm.moment`) so the text agrees with the
    marks on the moves: a forced mate, a missed punishment, a blunder, a mistake, a great find, a big swing in the
    practical chances (key moments, up to 75 words), or an inaccuracy, check, capture, time trouble or a quiet
    position (regular moments, up to 35 words); and whether the practical chances changed with the last move.
- **Style.** Like a commentator: the first sentence (at most 10 words) is the news, the explanation follows. The
  practical chances are mentioned only when they changed or when the board and the practical chances disagree. A
  tap on the bar starts with a verdict on both numbers, a tap on an arrow with a 1 to 3 word verdict ("Trap.").
  The widget shows the last move's mark ("?? Blunder") above the coach text.
  After a move without a mark the text may start with one icon from a fixed list (`llm.ICONS`: 🔄 swing, ⏰ time
  trouble, 🏁 mate, ⚠️ threat, 🪤 trap, 🛟 rescue); the program removes any other emoji and gives every language
  the English text's icon. After a marked move the mark says it, so there is no icon.
- **Output.** There is no validator. If the API fails, there is no key, or the daily cap is reached, a template
  sentence is shown instead.
- **Languages.** The prompts are in English. One call returns a JSON object with the English text and a faithful
  translation into each other interface language (moves stay in English notation), so the languages never
  contradict each other and the facts are sent once.

## Demo mode

`humanboard/demo.py`; on with `[demo] enabled = "on"`.

- **Games.** A PGN with clocks and a `Group` tag per game (default `demo/nzc2026.pgn`, eight games of New Zagreb
  Classic 2026 from its public Lichess broadcasts). `DemoPlayer` replaces the broadcast followers: it feeds each game
  into the tournament move by move, as a PGN cut after the current ply, so ingest, events and the widget work as in a
  tournament. A move comes after the time the player really took × `speed` (between `min_s` and `max_s`); a finished
  game stays `final_s` seconds and starts again. Meanwhile the clock of the player to move runs `1 / speed` seconds
  per second (`clockRate` in the game data), faster or slower where the wait was cut to `min_s`..`max_s`, so it
  reaches the time the move really left. Clock recalculation is off.
- **AI coach.** The coach texts of the game positions come from the pack, also with the AI coach off; viewers' own
  lines and taps on arrows or the bar are written live when the AI coach is on.
- **Pack.** `<games>.pack.json.gz` beside the PGN holds the analysis of every position (Stockfish, Toby, marks,
  refutations), the "moves by rating" graphs and the AI coach texts in every interface language. It fills the
  Stockfish cache and the graph cache at start, so viewers' lines that reach a game position cost nothing either. Each
  position's analysis is the same dict on every loop, so a text written on request is kept. Without a pack, or for a
  game the pack does not know, the server analyses the positions itself.
- **Delays.** A new position's results are shown after short random delays, as on a live server: Stockfish after
  `sf_delay`, Toby `toby_delay` later, a coach text `ai_delay` after it is asked for. While a position waits for
  them, a viewer opening it does not send it to the engines (`Pipeline.held`).
- **Making a pack** (on a strong machine, with the settings of the server that will use it):
  - `python -m humanboard.demo build` runs the real pipeline on every position (about 20 minutes for the eight
    games on 16 cores);
  - `python -m humanboard.demo ai [--limit-usd 10] [--explanations]` adds the coach texts (and optionally the
    explanations of tapped moves); `--redo` writes every text again after a prompt change (an old text is replaced
    only when the new one is written). It is resumable and saves every 100 calls. The eight games, in English and
    Croatian, cost about $7 (December 2026).

## Widget

- **Code.** `web/index.html`, `app.js` and `style.css`: vanilla JavaScript, no framework, no build step.
- **Layout.**
  - one column on phones;
  - two columns (board, analysis) from 700 px wide, and on phones held sideways;
  - three columns (game list, board, analysis) from 1100 px wide.
  The board grows and shrinks between fixed limits, and the game list is never taller than the board column.
- **Saved settings.** Language, followed players, the selected group and the analysis tab are kept in the
  browser's local storage (`hb.*` keys).
- **Viewer's own moves.** Viewers can move pieces to try their own line (`POST /api/line`); "Back to game" returns
  to the broadcast. A line gets Stockfish only. Toby is a model of human play and is reliable only in positions
  humans reach: after a viewer left the queen hanging (Veverec – Vidaković, 33.Qd4), it gave the capture about 10 %,
  and Toby 2 Accurate did no better. The chances row keeps only the engine's score, the panel says that human moves, practical chances and the
  AI coach follow the game, and the AI coach,
  explanations and "moves by rating" refuse lines (`409 {line: true}`).
- **Languages.** `web/i18n/*.json`; English is the fallback for missing keys.

## Processes and threads

`hardware.py` sizes the workers for the machine, at start:

- **Device.** Toby Full ships the CUDA libraries and runs its network on an NVIDIA GPU when the system has one
  (`nvidia-smi`, unless `CUDA_VISIBLE_DEVICES` hides it); Toby Light runs on the CPU only (a GPU next to it is
  reported, not used). `toby.package = "auto"` takes Full when there is a GPU, else Light; `toby.device`
  (auto / cpu / gpu) can force the device.
- **Calibration** (`toby.calibrate`, about a minute): one Stockfish and one Toby on six fixed positions measure the
  core-seconds per position of our Stockfish's job (search, a check, the threat search) and of Toby (with its
  internal Stockfish), Toby's p90 times and the video memory a Toby process takes. Without it, the numbers measured
  on 9. 12. 2026 are used (Ryzen 9 5950X + RTX 4060: Stockfish 3.7 core-s; Toby 2.2 core-s on the GPU, 12.8 on the
  CPU; 1.35 GB video memory per Toby process).
- **Split.** One core stays free for the server. The rest is split in the ratio of the two stages' costs; Toby gets
  its share divided by the cores one Toby process keeps busy, at most what the video memory holds (1 GB spare), and
  every core left goes to Stockfish (one thread per instance). Measured: 4 Toby processes on an RTX 4060 give 84–92
  positions a minute; a 40-board 90+30 round averages about 30 a minute with peaks about three times that.
- **Overrides.** `cores`, `toby.processes`, `toby.threads`, `stockfish.instances` and the `timing` values set in the
  settings win. `/api/status` shows the outcome (`workers`, `timers`), the latencies from the move (`first`, `sf`,
  `marks`, `checks`, `done`), `busy_s` (engine seconds per step), `mode` and `queue_max_live`.
- Viewer requests ("moves by rating", the AI coach's comparison) run in the Toby processes between positions.
- If a Toby call fails or times out, the process is killed and restarted; that job is skipped.
- A fatal error ends the program with exit code 1, and systemd restarts it.
