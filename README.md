# HumanBoard: human-like live chess broadcast

HumanBoard shows the games of a tournament the way spectators experience them. It does not stop at what the engine
says: it shows **what players of this rating are likely to play** and **what the practical chances are** for these
two players with these clocks. It was built for the New Zagreb Classic (Zagreb, Croatia) and works for any
tournament broadcast on Lichess.

For every position of every game it shows, from **Toby 2**, a human-like engine:

- the most likely human moves with percentages, as arrows (the thicker, the more often chosen), first in grey and a
  moment later in the colour of their mark, once Toby has looked one move deeper;
- the practical chances of a White win, a draw or a Black win;
- the chance that the player to move goes wrong now (a red glow around the board);
- **marks on moves**, one colour each everywhere (on the arrow, on the square after the move, in the move list):
  ?? / ? / ?! for how much of the practical chances a move gives away compared with the best move players of this rating play there (chosen by at least 2% of them),
  as their coach would see it after the game; ! and !! for a move that keeps the chances and scores clearly more than
  players of that rating usually manage there; a grey arrow is a good move. Tap an arrow, or the piece that just
  moved, for its numbers.

Under the board, for every position of every game (written by themselves, current positions first):

- a **"moves by rating"** graph showing how the choice of move changes from rating 1000 to 2800;
- **AI coach** texts in plain language from any OpenAI-compatible model. The facts come from Toby and from a few
  lines **Stockfish** checks for the text; the language model only puts them into words.

All rounds stay available, as on Lichess: viewers pick a round under the groups. Stockfish is not shown on the page:
no evaluation, no engine lines. Viewers can try their own moves on the board, without analysis (a human model is
reliable only in positions humans reach). The interface is in English and Croatian, and each other language is one JSON file.

## What an organizer needs

| | |
|---|---|
| Games | A **Lichess broadcast** of the tournament: one for all groups, or one per group. Any delay set on the broadcast (for example 15 minutes) is respected automatically, because HumanBoard reads the public broadcast. |
| Server | One rented Linux server for the tournament days. With 16 cores it can follow about 40 classical games; see [How big a server](#how-big-a-server). |
| Toby 2 | Free download from <https://toby.tribychess.org>, not part of this repository; the setup downloads it by itself. On a server with an NVIDIA GPU it takes the Full package (about 3.7 GB) and runs Toby on the GPU, else the Light package (about 700 MB) on the CPU. Both contain Stockfish. |
| Domain | A subdomain such as `live.example.org` pointing at the server, for HTTPS. |
| Website | Any site that can embed an iframe (Tilda, WordPress, plain HTML). |
| Optional | An OpenAI or Azure OpenAI API key for the AI coach, with a daily spending cap. |

The games and everything computed for them are saved in one SQLite file, so a restart computes nothing twice. After
the event that file can be moved to a very small server that only shows the finished games, with all their analysis
and texts, and computes nothing (see [docs/install.md](docs/install.md#after-the-event-the-archive)).

### How big a server

The load grows with **the number of moves played per minute**, so mainly with the number of games and their time
control. Every new position is one Toby call: about 12 core-seconds on a CPU (Light), well under a second of a
GPU (Full; measured December 2026). Stockfish runs only for AI coach texts, a few searches per text asked for. The
number of viewers matters little: they get results that are already computed, and the AI model runs at its
provider, not on the server.

What the program starts on a machine (it measures the machine itself; a vCPU of a shared server counts as less
than a dedicated core):

| vCPUs | Toby processes on a CPU (Light) | on a GPU (Full, 8 GB or more) | Stockfish pool (AI coach) |
|---|---|---|---|
| 4 | 2 | 1 | 4 |
| 8 | 2 | 3 | 8 |
| 16 | 3 | 4 | 8 |
| 32 | 6 | 4 | 8 |

The Stockfish pool runs at a lower priority than Toby. Plan by physical cores: hyperthreading adds only about 17 %.
For 40 classical games, at the worst minute (round start), even if every game's AI coach text were asked for, we measured the need at
about 7 cores of a Ryzen 9 5950X with a GPU and about 16 without one. A balanced minimum is 8 cores of Zen 4 or
newer, an NVIDIA RTX 3060 8 GB or newer (30xx/40xx; 50xx untested) and 32 GB RAM. A CPU-only server needs a
desktop 16-core (Ryzen 9 7950X class) or about 64 cloud vCPUs, and should be checked with a replay first.

- **Bursts** (fast opening moves, time trouble, catching up after a restart) wait in one queue, positions on
  viewers' screens first.
- **Faster games need more.** A rapid game (for example 15+10) produces moves about five times as fast as a
  classical one, so count it as about five games. Blitz is not a target.
- **RAM** is about 1.5 GB per Toby process with Light and about 3 GB with Full (each with its Stockfish helpers;
  measured December 2026), plus 1 to 2 GB for the rest.
- **The demo** computes nothing live and runs on the smallest shared server (2 vCPU, 4 GB).

Details and how to check the load during a test: [Choosing a server](docs/install.md#choosing-a-server).

## Getting started

On a fresh Ubuntu 24.04 server:

```
sudo apt update && sudo apt install -y git
sudo git clone https://github.com/mario-testdome/humanboard.git /srv/humanboard
cd /srv/humanboard && sudo bash deploy/docker-server.sh
```

HumanBoard runs in Docker. The script installs Docker (and, with an NVIDIA GPU, NVIDIA's container toolkit), asks
about the tournament, the Lichess broadcast links, the page and the AI coach, downloads Toby 2 and checks it against
its site's checksum, sets up HTTPS and prints the code to embed the page. All answers end up in one plain settings
file, `app/settings.toml`; `bash setup.sh` asks them again, and running the script again applies them. Details:
[docs/install.md](docs/install.md).

**Demo.** Without a tournament, the setup can start a demo instead (`sudo bash deploy/docker-server.sh demo`):
eight games of New Zagreb Classic 2026 replayed in a loop, with their analysis and AI coach texts computed in
advance, for getting a feel for the page. It runs on the smallest server ([sizing](docs/install.md#choosing-a-server), [settings](docs/configuration.md#demo)).

## Documentation

| Document | For |
|---|---|
| [docs/install.md](docs/install.md) | Setting up a server with Docker (GPU or CPU), running the event, shutting down, choosing a server |
| [docs/configuration.md](docs/configuration.md) | The settings file `app/settings.toml`, the API key, languages and AI prompts |
| [docs/architecture.md](docs/architecture.md) | How it works: ingest, analysis queue, move marks, streaming to viewers, HTTP API |
| [app/README.md](app/README.md) | Developers: running locally, tests, code layout, tools |
| [NOTICE.md](NOTICE.md) | Third-party components, licences and the attribution you must keep |

## Credits and licence

HumanBoard was created by Mario Živić for the live broadcast of [New Zagreb Classic](https://newzgclassic.com).

HumanBoard is free software under the **GNU Affero General Public License v3** ([LICENSE](LICENSE)).
- The page links to its source code in the credits once `source_code` is set. If you run a modified version for others, the AGPL requires you
  to offer them its source: set `source_code` under `[website]` in the settings to your repository.
- Toby is used unmodified and keeps its attribution: "Toby © Yosha Iglesias, toby.tribychess.org".

All third-party components and their terms are listed in [NOTICE.md](NOTICE.md).
