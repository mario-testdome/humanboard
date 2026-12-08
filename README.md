# HumanBoard: human-like live chess broadcast

HumanBoard shows the games of a tournament the way spectators experience them. It does not stop at what the engine
says: it shows **what players of this rating are likely to play** and **what the practical chances are** for these
two players with these clocks. It was built for the New Zagreb Classic (Zagreb, Croatia) and works for any
tournament broadcast on Lichess.

For every position of every game it shows:

- **Stockfish**: evaluation, best move and moves almost as good (blue arrows; tap one for its line), and a mark on
  the bar where the Lichess engine bar would be.
- **Toby 2**, a human-like engine:
  - the most likely human moves with percentages, as arrows coloured green, yellow or red by how much they cost
    in practice;
  - the practical chances of a White win, a draw or a Black win;
  - the chance that the player to move goes wrong now (a red glow around the board).
- **Marks on moves** (?!, ?, ??, !): how much of the practical chances a move gives away compared with the best
  option the player had, as their coach would see it after the game; "!" for a rarely chosen move that clearly
  beats what players of that rating usually manage. **↑** marks the move that stronger players choose clearly more
  often.
- **On request**:
  - a "moves by rating" graph showing how the choice of move changes from rating 1000 to 2800;
  - **AI coach** texts in plain language from any OpenAI-compatible model. The facts come from the engines; the
    language model only puts them into words.

Viewers can follow players (their games go to the top of the list) and try their own moves on the board; Stockfish analyses their line
(Toby and the AI coach only follow the game: a human model is reliable only in positions humans reach). The interface is in English and Croatian, and each other language is one JSON file.

## What an organizer needs

| | |
|---|---|
| Games | A **Lichess broadcast** of the tournament: one for all groups, or one per group. Any delay set on the broadcast (for example 15 minutes) is respected automatically, because HumanBoard reads the public broadcast. |
| Server | One rented Linux server for the tournament days. With 16 cores it can follow about 40 classical games; see [How big a server](#how-big-a-server). |
| Toby 2 | Free download from <https://toby.tribychess.org> (Linux light package, which also contains Stockfish). It is not part of this repository. |
| Domain | A subdomain such as `live.example.org` pointing at the server, for HTTPS. |
| Website | Any site that can embed an iframe (Tilda, WordPress, plain HTML). |
| Optional | An OpenAI or Azure OpenAI API key for the AI coach, with a daily spending cap. |

Nothing has to be stored or backed up. All state lives in memory and is rebuilt from Lichess on restart.

### How big a server

The load grows with **the number of moves played per minute**, so mainly with the number of games and their time
control. Every new position costs about 13.5 core-seconds of CPU: Toby with its checks about 12, Stockfish about 1.6 (measured
December 2026). The number of viewers matters little: they get results that are already computed, and the AI coach
runs at the model provider, not on the server.

Rough guide for classical games (90+30), on **dedicated** cores (a vCPU of a shared server counts as less):

| Games broadcast | Cores | Workers the program starts (Stockfish + Toby) | RAM |
|---|---|---|---|
| up to 10 | 4 | 1 + 1 | 4 GB |
| 20 | 8 | 1 + 2 | 8 GB |
| 40 | 16 | 2 + 4 | 8 GB |
| 80 | 32 | 4 + 9 | 16 GB |

- Each row leaves about three times the steady need free. The rest goes to positions that come in bursts (fast
  opening moves, time trouble, catching up after a restart) and to viewers' own lines (Stockfish only), of which at most 12 are
  analysed at once.
- **Faster games need more.** A rapid game (for example 15+10) produces moves about five times as fast as a
  classical one, so count it as about five games. Blitz is not a target.
- **RAM** is about 1.5 GB per Toby worker plus 1 to 2 GB for the rest.
- **The demo** computes almost nothing live and runs on the smallest shared server (2 vCPU, 4 GB).

Details and how to check the load during a test: [Choosing a server](docs/install.md#choosing-a-server).

## Getting started

On a fresh Ubuntu 24.04 server:

```
sudo git clone https://github.com/mario-testdome/humanboard.git /srv/humanboard
cd /srv/humanboard && sudo bash setup.sh
```

The wizard downloads Toby 2 from its site and checks it against the site's checksum (about 700 MB).

The setup wizard asks about the tournament, the Lichess broadcast links, the page and the AI coach, installs
everything, sets up HTTPS and prints the code to embed the page. All answers end up in one plain settings file,
`app/settings.toml`; run the wizard again to change them. Details: [docs/install.md](docs/install.md).

**Demo.** Without a tournament, the wizard can set up a demo instead: eight games of New Zagreb Classic 2026
replayed in a loop, with their analysis and AI coach texts computed in advance. It works right after installation and
runs on the smallest server ([sizing](docs/install.md#choosing-a-server), [settings](docs/configuration.md#demo)).

**Docker.** Two images from one Dockerfile: `compose.yaml` for a tournament, `compose.demo.yaml` for the demo.
`sudo bash deploy/docker-server.sh demo <address>` sets up a server with Docker in one command
([Docker](docs/install.md#docker)).

## Documentation

| Document | For |
|---|---|
| [docs/install.md](docs/install.md) | Setting up a server with the wizard, running the event, shutting down, choosing a server |
| [docs/configuration.md](docs/configuration.md) | The settings file `app/settings.toml`, the API key, languages and AI prompts |
| [docs/architecture.md](docs/architecture.md) | How it works: ingest, analysis queue, move marks, streaming to viewers, HTTP API |
| [app/README.md](app/README.md) | Developers: running locally, tests, code layout, tools |
| [NOTICE.md](NOTICE.md) | Third-party components, licences and the attribution you must keep |

## Credits and licence

HumanBoard was created by Mario Živić for the live broadcast of [New Zagreb Classic](https://newzgclassic.com).

HumanBoard is free software under the **GNU Affero General Public License v3** ([LICENSE](LICENSE)).
- The page links to its source code in the credits. If you run a modified version for others, the AGPL requires you
  to offer them its source: set `source_code` under `[website]` in the settings to your repository.
- Toby is used unmodified and keeps its attribution: "Toby © Yosha Iglesias, toby.tribychess.org".

All third-party components and their terms are listed in [NOTICE.md](NOTICE.md).
