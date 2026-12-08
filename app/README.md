# The app (developer notes)

One program: it follows Lichess broadcasts, analyses every position with Stockfish and Toby 2, writes AI coach
texts on request, and serves the widget plus one SSE stream. How it works: [../docs/architecture.md](../docs/architecture.md).
Settings: [../docs/configuration.md](../docs/configuration.md).

## Run locally

Linux or WSL2 (Ubuntu 24.04; Python 3.11+), Toby in `/opt/toby` (`sudo bash tools/setup_toby.sh` downloads it).

```
bash tools/setup.sh --dev        # .venv with aiohttp + python-chess (requirements.lock), plus pytest
bash ../setup.sh --settings-only     # or copy settings.example.toml to settings.toml and edit it
bash run.sh                          # or: bash run.sh other-settings.toml
```

- **Opening it.** Open http://localhost:8080; a board directly: http://localhost:8080/#A-7.
- **Monitoring.** Status, queue sizes and latencies: `/api/status`. Log: `logs/humanboard.log`.
- **Python environment.** `run.sh` uses `.venv`, or the environment in `$HUMANBOARD_VENV`.
- **Testing without a tournament.** Any ongoing Lichess broadcast works for testing. A finished one works too: its
  games load at once and are analysed as backfill. Or run the demo: copy `settings-demo.example.toml` to
  `settings-demo.toml` (kept out of git like `settings.toml`) and run `bash run.sh settings-demo.toml`.

## Tests

```
.venv/bin/python -m pytest
```

`tests/test_core.py` covers:
- Toby output parsing, move classes and marks against the best option, "!" and "↑";
- move re-evaluation when Stockfish and Toby disagree, and the played move valued from the position after it;
- ratings, time controls, corrections and rating changes;
- the queue levels;
- the SSE hub sending each client only what it shows;
- demo mode: PGN replay, the pack, delayed results, the wizard's demo settings.

## Code

| File | Role |
|---|---|
| `humanboard/__main__.py` | Entry point: config, logging, starting the workers, the server and one follower per broadcast |
| `humanboard/config.py` | `settings.toml` mapped onto the internal settings and their defaults, process counts from the core count, interface languages |
| `humanboard/check.py` | `--check`: settings, engines, broadcast links, AI key |
| `humanboard/ingest.py` | Lichess round discovery, PGN stream, reconnects, round switching, think times for running clocks |
| `humanboard/state.py` | Games, full FEN per ply, ratings, time controls, corrections, the overview sent to new viewers |
| `humanboard/pipeline.py` | `JobQueue` (view / shown / watched / back), Stockfish and Toby workers, Stockfish checks and Toby re-evaluation of likely moves, recalculation on the clock (one timer per game), reuse of searches already done, viewer requests |
| `humanboard/engines.py` | Stockfish (python-chess) and Toby (own UCI loop: clocked `go infinite`, first final block, `toby level ... dist`) |
| `humanboard/features.py` | Move classes and marks on the practical-chances scale (against the best option), the played move, chance of a mistake, re-evaluation, "↑" |
| `humanboard/demo.py` | Demo mode: games replayed in a loop with analysis from a pack; `build` and `ai` commands that make the pack |
| `humanboard/llm.py` | Facts for the language model (no player names), coach texts and explanations, cost caps |
| `humanboard/coachfacts.py` | The facts for the AI coach in the order a strong player thinks: last move, position, the opponent's threat (null-move search), options with best replies and how their lines end, practical chances |
| `humanboard/server.py` | Page, JSON endpoints, per-viewer SSE (`/events` + `/api/sub`), cached gzip game data |
| `web/` | Widget: `index.html`, `app.js`, `style.css`, `i18n/*.json`; chessground + chessops in `web/vendor` |
| `prompts/` | AI coach prompts (`common.txt` shared; `system.txt`, `explain.txt`, `position.txt`) |
| `tests/` | Unit tests |

## Tools

| Script | Use |
|---|---|
| `../setup.sh [--settings-only]` | The setup wizard (`tools/wizard.py`, standard library only) |
| `tools/setup.sh [--dev]` | Create or update `.venv` from `requirements.lock` |
| `python3 tools/wizard.py --example` | Regenerate `settings.example.toml` after changing the wizard's file layout |
| `tools/setup_toby.sh [zip] [sha256] [dir]` | Install Toby (unmodified) to `/opt/toby`: downloaded from its site and checked against its manifest unless a zip is given (`tools/get_toby.py`; `TOBY_SITE` sets a mirror); checks that it answers |
| `python -m humanboard.demo build` / `ai [--limit-usd N] [--explanations]` | Make the demo pack (`demo/<games>.pack.json.gz`): analysis and graphs, then AI coach texts; see the architecture doc |
| `tools/llm_try.py [n_games] [effort ...]` | Try prompt changes on the running server's current positions |
| `tools/facts_ab.py [--call]` | Compare coach texts with the earlier plain facts and the current ones on 20 demo positions (`ab/facts_ab.md`) |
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
- **Lichess.** Keep the User-Agent generic (`lichess.user_agent`) and respect 429 responses.
- **Secrets.** `secrets.env`, `settings.toml` and other `settings-*.toml` files are local; never commit them (only
  the `*.example.toml` files are in git).
- **Docker.** `../Dockerfile` has two targets, `tournament` and `demo` (`../compose.yaml`, `../compose.demo.yaml`).
