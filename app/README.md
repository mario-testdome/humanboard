# The app (developer notes)

One program: it follows Lichess broadcasts, analyses every position with Toby 2, writes AI coach texts when they are turned on
(off by default; a few Stockfish searches each), and serves the widget plus one SSE stream. How it works: [../docs/architecture.md](../docs/architecture.md).
Settings: [../docs/configuration.md](../docs/configuration.md).

## Run locally

Servers run HumanBoard in Docker (`../deploy/docker-server.sh`, [install](../docs/install.md)). For development it
runs straight from this folder: Linux or WSL2 (Ubuntu 24.04; Python 3.11+), Toby Light in `/opt/toby`
(`sudo python3 tools/get_toby.py` downloads it), or Toby Full in `/opt/toby-full` or `~/toby-full` for an NVIDIA GPU
(`sudo python3 tools/get_toby.py --package full`).

```
bash tools/setup.sh --dev        # .venv with aiohttp + python-chess (requirements.lock), plus pytest
bash ../setup.sh                 # the settings wizard; or copy settings.example.toml to settings.toml and edit it
bash run.sh                      # or: bash run.sh other-settings.toml
```

- **Opening it.** Open http://localhost:8080; a board directly: http://localhost:8080/#A-7.
- **Monitoring.** Status, queue sizes and latencies: `/api/status`. Log: `logs/humanboard.log`.
- **Python environment.** `run.sh` uses `.venv`, or the environment in `$HUMANBOARD_VENV`.
- **Testing without a tournament.** Any ongoing Lichess broadcast works for testing. A finished one works too: its
  games load at once and every position is analysed. Or run the demo: copy `settings-demo.example.toml` to
  `settings-demo.toml` (kept out of git like `settings.toml`) and run `bash run.sh settings-demo.toml`.

## Tests

```
.venv/bin/python -m pytest
```

| Test file | Covers |
|---|---|
| `tests/test_analysis.py` | Toby output parsing, marks against the best likely move, the played move, the first and the deepened block; the queue order and ranks, recalculation on the clock, the hardware plan, "moves by rating" |
| `tests/test_coach.py` | The AI coach: its Stockfish searches, the brief (no engine numbers, lines, threats, traps, form, memory, openings), the call in every language, the coach endpoint |
| `tests/test_server.py` | Ratings, time controls, corrections and rating changes; the SSE hub sending each client only what it shows |
| `tests/test_settings.py` | `settings.toml` and the wizard |
| `tests/test_demo.py` | Demo mode (replay, the pack) |

`tests/helpers.py` has the shared test data (a Toby answer, PGN and settings builders, a stand-in Toby).
`python -m pyflakes humanboard tools tests` is the lint.

## Code

| File | Role |
|---|---|
| `humanboard/__main__.py` | Entry point: config, logging, starting the workers, the server and one follower per broadcast |
| `humanboard/config.py` | `settings.toml` (organizer settings only) with their defaults, interface languages |
| `humanboard/constants.py` | Every internal value (thresholds, nodes, timeouts, prices, demo timing) |
| `humanboard/hardware.py` | Toby Full or Light, GPU, and the number of processes for the machine |
| `humanboard/check.py` | `--check`: settings, engines, broadcast links, AI key |
| `humanboard/ingest.py` | Lichess round discovery, PGN stream, reconnects, round switching, think times for running clocks |
| `humanboard/state.py` | Games, full FEN per ply, ratings, time controls, corrections, the overview sent to new viewers |
| `humanboard/analysis.py` | `Analyser` and `JobQueue` (rank computed when a worker takes a job), Toby workers, grading of played moves, recalculation on the clock (checked every 30 s), "moves by rating" curves, the AI coach's Stockfish searches |
| `humanboard/engines.py` | Toby (own UCI loop: clocked `go infinite`, first and deepened block, `toby level ... dist`) and Stockfish (python-chess) |
| `humanboard/grading.py` | What Toby's answer means: marks on the practical-chances scale (against the best likely move), the played move, chance of a mistake, the first block's view, the arrows shown, the main idea, a trap, the position for the threat search |
| `humanboard/demo.py` | Demo mode: games replayed in a loop with analysis from a pack; `build` and `ai` commands that make the pack |
| `humanboard/openings.py` | Opening names and ECO codes by position, from the Lichess opening table in `data/openings` |
| `humanboard/coach_brief.py` | The brief for the AI coach in words, no engine numbers (no player names): story, last move, position, threat, options with their roles, practical chances, the moment and icon |
| `humanboard/coach.py` | The AI coach's call to the model (Responses or Chat Completions), every language in one JSON answer, daily cost cap |
| `humanboard/server.py` | Page, JSON endpoints, per-viewer SSE (`/events` + `/api/sub`), cached gzip game data |
| `web/` | Widget: `index.html`, `app.js`, `style.css`, `i18n/*.json`; chessground + chessops in `web/vendor` |
| `prompts/` | AI coach prompts (`common.txt` shared, `system.txt` the coach text) |
| `data/openings/` | Lichess opening table (`a.tsv` … `e.tsv`, CC0), for `openings.py` |
| `demo/` | Demo games (`nzc2026.pgn`) and their analysis pack (`nzc2026.v3.pack.json.gz`) |
| `tests/` | Unit tests |

## Tools

| Script | Use |
|---|---|
| `../deploy/docker-server.sh [demo\|tournament] [address] [website]` | Install and start on a server with Docker (GPU or CPU) |
| `../setup.sh` | The settings wizard (`tools/wizard.py`, standard library only): `settings.toml` and `secrets.env` |
| `tools/setup.sh [--dev]` | Create or update `.venv` from `requirements.lock` (development) |
| `python3 tools/wizard.py --example` | Regenerate `settings.example.toml` after changing the wizard's file layout |
| `tools/get_toby.py [--package light\|full] [--zip Z] [--sha256 S] [--dest D]` | Install Toby (unmodified): Light to `/opt/toby`, or Full to `/opt/toby-full`; downloaded from its site and checked against its manifest unless a zip is given (`TOBY_SITE` sets a mirror); checks that it answers. The Docker setup runs it |
| `python -m humanboard.demo build` / `ai [--limit-usd N] [--redo] [--only 4,7]` | Make the demo pack (`demo/<games>.v3.pack.json.gz`): Toby's analysis and graphs, then AI coach texts; see the architecture doc |
| `tools/coach_try.py [--n 20] [--positions 0:40,3:22] [--model M] [--facts] [--out file]` | The AI coach on demo pack positions, without a server: texts, times, cost (costs money, `--limit-usd`, default 0.20) |
| `tools/fetch_vendor.sh`, `tools/copy_vendor.sh` | Refresh chessground and chessops in `web/vendor` (pinned versions, from npm tarballs) |

**Updating dependencies.**
1. Run `.venv/bin/pip install -U aiohttp chess`.
2. Run the tests.
3. Run `.venv/bin/pip freeze > requirements.lock`.

## Conventions

- **Licences.**
  - Toby is used unmodified: "Toby © Yosha Iglesias, toby.tribychess.org" (AGPL v3). The credit stays in the page
    footer.
  - The widget includes GPL code (chessground, chessops), and the whole program is AGPL v3.
- **Lichess.** Keep the User-Agent generic (`constants.USER_AGENT`) and respect 429 responses.
- **Secrets.** `secrets.env`, `settings.toml` and other `settings-*.toml` files are local; never commit them (only
  the `*.example.toml` files are in git).
- **Docker.** `../Dockerfile` has two targets, `tournament` and `demo` (`../compose.yaml`, `../compose.demo.yaml`);
  `../compose.gpu.yaml` adds Toby Full and the GPU on top of either.
