# Settings

All settings of a HumanBoard installation are in one file, `app/settings.toml`.

The easiest way to create or change it is the setup wizard. It asks the questions one by one, checks the Lichess
links as you paste them, and writes the file:

```
sudo bash setup.sh                 # on the server: settings plus installation (see install.md)
bash setup.sh --settings-only      # only the settings, on any computer
```

You can also edit the file in any text editor. Restart the program afterwards: run the wizard again, or
`sudo systemctl restart humanboard` on a server. If something in the file is wrong, the program does not start and
says in one sentence what to fix. `python -m humanboard --check` (in `app/`, with `.venv/bin/python`) checks the
settings, Toby and the broadcast links without starting anything.

## The file

Lines starting with `#` are explanations. Text goes in "quotes", numbers do not. An example with every setting is
`app/settings.example.toml`.

```toml
[tournament]
name = "New Zagreb Classic 2027"
title = "NZC Live"
short = "NZC"
colour = "#930a02"
group_label = "Open {group}"

[broadcasts]
A = "https://lichess.org/broadcast/new-zagreb-classic-2027--open-a/AbCd1234"
B = "https://lichess.org/broadcast/new-zagreb-classic-2027--open-b/EfGh5678"

[players]
unrated_rating = 1400
time_control = "90+30"

[website]
language = "en"
domain = "live.newzgclassic.com"
embedded_in = "https://newzgclassic.com"
source_code = ""

[ai_coach]
enabled = "on"
service = "https://NAME.openai.azure.com/openai/v1/responses"
model = "gpt-6.2-sol"
daily_limit_usd = 10
audience = "Many are casual players and parents following their children's games"
```

### [tournament]

| Setting | Meaning |
|---|---|
| `name` | Full name of the tournament. The AI coach uses it. |
| `title` | Title at the top of the page and in the browser tab. Default: the name. |
| `short` | Short name in the logo, 2–4 letters. |
| `colour` | Main colour of the page, as a hex code such as `"#930a02"`. |
| `group_label` | How a group is shown: `"Open {group}"` shows group A as "Open A". |
| `kind` | Optional: what kind of event it is, for the AI coach. Default "an open tournament". |

### [broadcasts]

One line per group: the group's name, then the link of its Lichess broadcast. To get the link, open the
broadcast on lichess.org and copy the address from the browser. Any link of the broadcast works: the broadcast
itself, one of its rounds, or one of its games.

```toml
A = "https://lichess.org/broadcast/example-open--open-a/AbCd1234"
```

**One broadcast for several groups.** Give the same link to each group, followed by its boards:

```toml
A = "https://lichess.org/broadcast/example-open/AbCd1234 boards 1-10"
B = "https://lichess.org/broadcast/example-open/AbCd1234 boards 11-20"
```

The program always follows the round being played and moves to the next round when it starts. Nothing needs
changing between rounds. Any delay set on the Lichess broadcast applies to HumanBoard too.

### [players]

| Setting | Meaning |
|---|---|
| `unrated_rating` | Rating the human-like engine uses for a player without a rating. Default 1400. |
| `time_control` | Minutes + seconds per move, such as `"90+30"`. Used only when a game on Lichess does not state its time control. |

Players' ratings come from the games on Lichess (their FIDE ratings).

### [website]

| Setting | Meaning |
|---|---|
| `language` | Language the page opens in: `"auto"` (the viewer's browser language), `"en"` or `"hr"`. Viewers can switch, and the page remembers their choice. |
| `languages` | Optional: only these languages are offered, e.g. `"en, hr"`. Default: all. |
| `domain` | Address of the broadcast page, such as `"live.newzgclassic.com"`. The wizard sets up HTTPS for it. Empty: the page is only on this computer. |
| `embedded_in` | Website(s) that may show the page in an iframe, separated by commas. Other sites cannot embed it. |
| `source_code` | Address of your copy of the source code, if public. The licence (AGPL) asks for it when you change the program. |
| `port` | Optional: port of the program on the server. Default 8080. |

### [ai_coach]

Plain-language texts about the positions, written by an AI model. They are written only when a viewer opens the
"AI coach" tab or taps a move. Each text is written once per position and language, then shared by all viewers.

| Setting | Meaning |
|---|---|
| `enabled` | `"on"` or `"off"`. |
| `service` | The model's API address. OpenAI: `https://api.openai.com/v1/chat/completions`. Azure OpenAI: your endpoint followed by `/openai/v1/responses` (the wizard adds that part). |
| `model` | Model name; on Azure, the deployment name. |
| `daily_limit_usd` | Most it may spend per day, in US dollars: half for coach texts, half for tapped moves. Past the limit, viewers get short template sentences. |
| `audience` | Who watches. The AI coach writes for them. |

**The API key** is not in this file. It is in `app/secrets.env`, which only the program can read. The wizard
asks for it without showing it on screen. To set it by hand, write one line in that file:
`AZURE_OPENAI_API_KEY=...` for Azure, or `OPENAI_API_KEY=...` for OpenAI.

Viewers are also limited per address: 120 coach texts and 30 tapped moves per hour. The AI model never gets player
names.

### [demo]

Demo mode shows finished games replayed in a loop instead of a Lichess broadcast, so the page can be shown at any
time, on the smallest server. The wizard asks for it first ("What should this server show?"); a demo needs no
`[broadcasts]` or `[players]`.

```toml
[demo]
enabled = "on"
games = "demo/nzc2026.pgn"
```

| Setting | Meaning |
|---|---|
| `enabled` | `"on"` or `"off"`. |
| `games` | The games, as PGN with clocks and a `[Group "A"]` tag per game, relative to the settings file. Default: eight games of New Zagreb Classic 2026. Their analysis is in the file beside it, `<name>.pack.json.gz` (see [architecture](architecture.md#demo-mode)). |
| `label` | Shown where the round would be. Default "Demo · New Zagreb Classic 2026". |
| `speed` | A move comes after the time the player really took, times this. Default `0.1` (a 5-minute think takes 30 s); the clock of the player to move then runs 10 seconds per second. |

Under `[advanced.demo]`: `min_s`, `max_s` (`3`, `40`: limits of the time between moves), `final_s` (`300`: how long
a finished game stays before it starts again), `stagger` (`true`: games start at different points), and the delays
that make the precomputed results appear as on a live server, each a `[min, max]` range in seconds: `sf_delay`
(`[1, 2]`, Stockfish after the move), `toby_delay` (`[2, 5]`, Toby after Stockfish), `ai_delay` (`[2, 4]`, an AI
coach text after it is asked for).

The AI coach texts of the demo positions are in the pack, so the loop costs nothing. Explanations of tapped moves are
written on request (viewers' own lines get Stockfish only), within `daily_limit_usd`.

## [advanced]

Technical settings, for people who know what they change. Everything here has a tested default; the wizard keeps
this part of the file as it is. Settings go under the section they belong to:

```toml
[advanced.stockfish]
nodes = 1000000

[advanced.features]
marks = [0.05, 0.10, 0.15]

[advanced]
backfill = false
```

A setting belongs to the section above it, so `backfill` goes under `[advanced]` itself, not under one of the
`[advanced.<name>]` sections.

### [advanced] (top level)

| Setting | Default | Meaning |
|---|---|---|
| `cores` | detect | Number of physical cores. The numbers of engine workers follow from it. Set it when a virtual server reports its cores wrongly (see `derived` in `/api/status`). |
| `backfill` | `true` | Analyse every position of every game. `false`: only current positions, final positions and positions someone is viewing; for an undersized server. |
| `log_dir` | `app/logs` | Folder for `humanboard.log` (20 MB per file, 3 old files kept). |

### [advanced.stockfish]

| Setting | Default | Meaning |
|---|---|---|
| `path` | `/opt/toby/Toby/stockfish/stockfish` | The Stockfish inside the Toby package. |
| `instances` | cores / 8, rounded up | Stockfish workers, one thread each. |
| `multipv` | `5` | Lines searched per position; moves almost as good as the best become extra blue arrows. |
| `nodes` | `800000` | Nodes per position, shared by all lines. |
| `movetime_ms` | `10000` | Safety cap per search. Searches are limited by `nodes`, so the same position always gets the same result; the cap only matters on an overloaded machine. |
| `hash_mb` | `64` | Hash per worker. |
| `check_nodes` | `600000` | Nodes for the separate search of each likely human move. |
| `check_engines` | `2` | Stockfish processes per Toby worker for those searches, run side by side. |

### [advanced.toby]

| Setting | Default | Meaning |
|---|---|---|
| `path` | `/opt/toby/Toby/toby` | Toby program. |
| `processes` | (cores − Stockfish workers) / 3 | Toby workers. |
| `threads` | `3` | Threads per Toby worker. |
| `timeout_s` | `30` | A Toby call taking longer is cancelled and Toby restarted. |
| `stronger_gap` | `200` | The "↑" mark and the AI coach compare with players this many rating points stronger; `0` turns this off. |
| `reclock_min_s`, `reclock_share` | `120`, `0.10` | The current position is computed again once the player to move has used at least this many seconds and this share of their clock, because practical chances depend on the clock. |

### [advanced.features]

"Expected score" is wins plus half the draws for the player to move, in practice (Toby). A move is judged by how
much expected score it gives away compared with the best option the player had (see
[Move quality](architecture.md#move-quality)).

| Setting | Default | Meaning |
|---|---|---|
| `marks` | `[0.05, 0.10, 0.15]` | Expected score given away for ?!, ? and ??. ?! gives a yellow arrow; ? and ?? give red arrows. |
| `near_best_cp` | `30` | A move within this many centipawns of Stockfish's best move gets no mark. |
| `find_gain`, `find_max_prob` | `0.03`, `0.15` | "!" for an unmarked move at least 3 points better than what players of this rating score in the position on average, and chosen by fewer than 15 % of them. |
| `find_min_ply` | `16` | No "!" before this half-move (16 = from move 9): in the opening a rare good move is usually just preparation. |
| `stronger_gain` | `0.05` | "↑" on a move that stronger players choose at least 5 points and 1.5 times more often. |
| `sf_check_min_p` | `0.05` | Moves chosen by at least 5 % of players get their own Stockfish search. |
| `reeval_gap` | `0.08` | Where that search and Toby disagree about a move by at least this much, Toby computes the position after the move. |
| `reeval_max` | `2` | At most this many such moves per position. |
| `engine_close_wp`, `engine_max` | `0.03`, `3` | Extra engine arrows: moves within 3 % winning chances of the best, at most 3. |
| `minefield_glow` | `0.25` | Chance of a mistake from which the red glow around the board starts. |
| `max_moves_sent` | `8` | Most likely moves sent to the page per position. |
| `tempting_gap` | `0.05` | A marked move that Toby's first instinct liked this much more than its final choice is called tempting (for the AI coach). |

### [advanced.rating]

`unrated_by_group`: a different rating for unrated players per group, e.g. `unrated_by_group = { A = 1900 }`.

### [advanced.llm] (AI coach)

| Setting | Default | Meaning |
|---|---|---|
| `reasoning_effort` | `"medium"` | How long the model thinks; `"low"` is cheaper but invents details more often. |
| `max_tokens` | `1500` | Length limit of an answer, thinking included. |
| `timeout_s` | `20` | Seconds to wait for an answer. |
| `usd_per_m_input`, `usd_per_m_output` | `2.0`, `10.0` | Prices per million tokens, used only to count spending against the daily limit. Set your model's prices. |
| `auto` | `false` | `true`: write a coach text for every new position of every game, even when nobody asks. |
| `workers` | `6` | Parallel requests when `auto` is on. |

### [advanced.lichess] and [advanced.server]

| Setting | Default | Meaning |
|---|---|---|
| `lichess.user_agent` | `"humanboard/0.2"` | How the program introduces itself to Lichess. Keep it generic. |
| `server.host` | `"127.0.0.1"` | Listen address; keep it local behind HTTPS. |
| `server.trust_proxy` | on when `domain` is set | Trust the address the HTTPS proxy reports for each viewer (for the per-viewer limits). |

## Interface languages

Each file `app/web/i18n/<code>.json` is one language; the page offers every file it finds (or the ones in
`[website] languages`).

| Key | Meaning |
|---|---|
| `_name` | Label in the language switch. |
| `_llm` | Language the AI texts are written in. |
| `_pieces` | Piece letters in this language (K, Q, R, B, N order). |

Missing texts fall back to English (`en.json`). To add a language, copy `en.json`, translate the values and restart.

## AI prompts

The instructions for the AI model are in `app/prompts/`:

| File | Use |
|---|---|
| `common.txt` | Audience, voice and rules shared by all prompts. `{event_name}`, `{event_kind}` and `{audience}` are filled in from the settings. |
| `system.txt` | The coach text of a position. |
| `explain.txt` | A tapped move. |
| `position.txt` | A tapped bar (the position itself). |

`tools/llm_try.py` tries prompt changes on the running program's positions. Changes take effect after a restart.
