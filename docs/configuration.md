# Settings

All settings of a HumanBoard installation are in one file, `app/settings.toml`.

The easiest way to create or change it is the setup wizard. It asks the questions one by one, checks the Lichess
links as you paste them, and writes the file:

```
bash setup.sh                      # the questions; writes app/settings.toml (and app/secrets.env for the AI key)
```

On a server, `sudo bash deploy/docker-server.sh` runs the wizard the first time by itself ([install](install.md)).

You can also edit the file in any text editor. Apply the changes with `sudo bash deploy/docker-server.sh` (or
`docker compose restart app`). If something in the file is wrong, the program does not start and says in one
sentence what to fix (`docker compose logs app`). In a development setup, `.venv/bin/python -m humanboard --check`
(in `app/`) checks the settings, Toby and the broadcast links without starting anything.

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

Plain-language texts about the positions, written by an AI model. A text is written only when a viewer opens the
"AI coach" tab of a game position; it is written once per position and language, then shared by all viewers.

| Setting | Meaning |
|---|---|
| `enabled` | `"on"` or `"off"` (default). Off: no AI coach at all, also no saved or demo texts; the page shows "Moves by rating" alone, and none of the coach's Stockfish searches or model calls run. |
| `service` | The model's API address. OpenAI: `https://api.openai.com/v1/chat/completions`. Azure OpenAI: your endpoint followed by `/openai/v1/responses` (the wizard adds that part). |
| `model` | Model name; on Azure, the deployment name. |
| `daily_limit_usd` | Most it may spend per day, in US dollars. Texts are written for every position by themselves, about $0.0075 each: a round of 40 classical games costs about $24, so allow about $60 on a day with two rounds. Past the limit, or when the model does not answer, viewers see "AI not available right now". |
| `audience` | Who watches. The AI coach writes for them. |

**The API key** is not in this file. It is in `app/secrets.env`, which only the program can read. The wizard
asks for it without showing it on screen. To set it by hand, write one line in that file:
`AZURE_OPENAI_API_KEY=...` for Azure, or `OPENAI_API_KEY=...` for OpenAI.

Viewers are also limited per address: 120 coach texts per hour. The AI model never gets player names.

### [demo]

Demo mode shows finished games replayed in a loop instead of a Lichess broadcast. It is for us, to get a feel for the
page without a tournament; it runs on the smallest server. A demo needs no `[broadcasts]` or `[players]`.

```toml
[demo]
enabled = "on"
games = "demo/nzc2026.pgn"
```

| Setting | Meaning |
|---|---|
| `enabled` | `"on"` or `"off"`. |
| `games` | The games, as PGN with clocks and a `[Group "A"]` tag per game, relative to the settings file. Default: eight games of New Zagreb Classic 2026. Their analysis (Toby and the "moves by rating" curves, no AI coach texts) is in the file beside it, `<name>.v3.pack.json.gz` (see [architecture](architecture.md#demo-mode)). |
| `label` | Shown where the round would be. Default "Demo · New Zagreb Classic 2026". |
| `speed` | A move comes after the time the player really took, times this (between 3 and 40 seconds). Default `0.1` (a 5-minute think takes 30 s); the clock of the player to move then runs 10 seconds per second. |

Everything shown in the demo comes from the pack, so the loop costs nothing and computes nothing.

## Internal values

The file holds only what an organizer decides. Everything else (the hardware split, Stockfish nodes, the thresholds of
the marks, the number of arrows, the AI model's limits and prices, the demo's timing) is in
`app/humanboard/constants.py`, with a comment for each value. The machine is measured at start: Toby Full on an
NVIDIA GPU, else Toby Light on the CPU, and the numbers of Toby and Stockfish processes follow from the vCPUs (and the
GPU's free memory); see [Processes and threads](architecture.md#processes-and-threads). The program prints what it
chose at start and in `/api/status` (`machine`). Logs go to `app/logs/humanboard.log`.

An old settings file with an `[advanced]` section is refused with a message naming it: delete that section.

## Interface languages

Each file `app/web/i18n/<code>.json` is one language; the page offers every file it finds (or the ones in
`[website] languages`).

| Key | Meaning |
|---|---|
| `_name` | Label in the language switch. |
| `_ai_language` | Language the AI texts are written in. |
| `_pieces` | Piece letters in this language (K, Q, R, B, N order). |

Missing texts fall back to English (`en.json`). To add a language, copy `en.json`, translate the values and restart.

## AI prompts

The instructions for the AI model are in `app/prompts/`:

| File | Use |
|---|---|
| `common.txt` | Audience, voice, rules and how to read the facts. `{event_name}`, `{event_kind}` and `{audience}` are filled in from the settings. |
| `system.txt` | The coach text of a position. |

`tools/coach_try.py` tries prompt changes on positions of the demo pack, without a running server. The program reads
the prompts at start, so changes take effect after a restart.
