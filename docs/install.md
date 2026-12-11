# Setting up HumanBoard on a server

The setup wizard does the work: it asks a few questions, installs everything, sets up HTTPS and prints the code to
embed the page in your website. You need about 30 minutes, most of it waiting for downloads. If you prefer Docker,
see [Docker](#docker).

## What you need

1. **A server** for the tournament days: Ubuntu 24.04, x86-64, best with an NVIDIA GPU (for example Hetzner GEX);
   see [Choosing a server](#choosing-a-server).
2. **The broadcast address**, for example `live.example.org`, pointing at the server: an A record (and AAAA for
   IPv6) at your DNS provider with the server's IP address. HTTPS starts working once this record is in place.
3. **Toby 2**: nothing to do. The wizard (and the Docker setup) downloads "Toby-linux-light" from
   <https://toby.tribychess.org> and checks it against the SHA-256 in the site's `toby_manifest.json`. A zip you
   downloaded yourself and copied to your home folder is used instead, if the wizard finds it. On a server with an
   NVIDIA GPU, add "Toby-linux-full" after the wizard (about 3.7 GB, the NVIDIA driver must be installed):
   `sudo bash app/tools/setup_toby.sh full`, then `sudo systemctl restart humanboard`; the program then runs Toby on
   the GPU.
4. **The Lichess broadcast links** of the tournament (one per group, or one for all groups).
5. Optional, for the AI coach: an OpenAI or Azure OpenAI API key.

## Steps

1. Log in to the server with SSH as a user with sudo rights.
2. Get HumanBoard and start the wizard:

   ```
   sudo apt update && sudo apt install -y git
   sudo git clone https://github.com/mario-testdome/humanboard.git /srv/humanboard
   cd /srv/humanboard && sudo bash setup.sh
   ```

3. Answer the questions. Enter keeps the value shown in [brackets]. The wizard asks about:
   - the tournament: name, page title, short name, colour, what the groups are called;
   - the Lichess broadcasts (it checks each link with Lichess and shows the broadcast's name);
   - the rating for unrated players and the time control;
   - the page: default language, its address, the website that embeds it;
   - the AI coach: on or off, service, model, daily spending limit, API key (not shown as you type).
4. The wizard then:
   - installs Toby (downloads it, or uses a zip in your home folder);
   - installs the Python environment;
   - checks the settings, Toby and the broadcasts;
   - starts HumanBoard as a service that restarts itself after errors and reboots;
   - sets up HTTPS (Caddy) and opens the firewall for web traffic if it is on.
5. It ends with the code for your website:

   ```html
   <iframe src="https://live.example.org" style="width:100%;height:100vh;border:0"></iframe>
   ```

   On Tilda, put it in a "HTML code" block (T123). A link straight to one board: `https://live.example.org/#A-7`
   (group A, board 7).

**Changing settings later.** Run `sudo bash setup.sh` again: it offers the current answers, so you only change what
is different, and it restarts the broadcast. Or edit `app/settings.toml` ([settings](configuration.md)) and run
`sudo systemctl restart humanboard`.

## During the event

| Question | Where to look |
|---|---|
| Is it following the round? | The page itself; the round name is at the top. |
| Is the analysis keeping up? | `https://<address>/api/status`: `latency_s` of the last 10 minutes, `first` (a move to its arrows) and `marks` (to its colours, marks and chances), p50 typical, p90 slowest. |
| How many viewers? | `clients` in `/api/status`. |
| What did the AI coach cost today? | `llm.spent_today_usd` in `/api/status`. |
| Errors | `journalctl -u humanboard -f`, or `app/logs/humanboard.log`. A status line is logged every minute. |

- **Restarting** (`sudo systemctl restart humanboard`) is safe at any time. Games reload from Lichess at once;
  the analysis is computed again, current positions first.
- **Corrections** of wrongly entered moves on Lichess are handled automatically.
- **If the analysis falls behind** (`marks` p90 above about 10 s while games are live), the server is too small.
  Current positions and the positions viewers look at still go first; move to a bigger server.

## After the event

Nothing needs saving: all state is in memory. Stop the service (`sudo systemctl disable --now humanboard`), delete
the server at your provider and remove the DNS record. If the AI key was made only for the event, revoke it.

**Updating HumanBoard:**

```
cd /srv/humanboard && sudo git pull && sudo bash setup.sh
```

## Choosing a server

Toby does nearly all the work: one call per position. Stockfish runs only for AI coach texts.

- **With an NVIDIA GPU** (Toby Full) a position takes well under a second of the GPU; each Toby process needs about
  two vCPUs and 0.9 GB of the GPU's memory. A GPU with 8 GB and 8 vCPUs or more follow 40 classical games (an RTX 4060
  desktop kept up with 40 boards replayed at twice the real pace, December 2026). Plan by physical cores
  (hyperthreading adds about 17 %): with a GPU, 8 cores of Zen 4 or newer and 32 GB RAM are a balanced minimum.
  Cloud options without a setup fee (December 2026): OVHcloud Public Cloud l4-90 (22 vCPU EPYC 9454, L4) or a10-45
  (30 vCPU EPYC 9554, A10), billed by the hour until the instance is deleted.
- **Without a GPU** (Toby Light) a position costs about 12 core-seconds and each Toby process keeps about six vCPUs
  busy; check a CPU-only server with a replay of the games you expect before the event.
- The program sizes itself at start (see [Processes and threads](architecture.md#processes-and-threads)); the
  wizard's check and `/api/status` (`machine`) print what it chose. The AI coach's Stockfish pool (8 processes) runs
  at a lower priority than Toby.
- **RAM.** About 1.5 GB per Toby process with Light, about 3 GB with Full (with its Stockfish helpers), plus 2 GB.
  The README has a [table](../README.md#how-big-a-server).
- **Disk.** Toby Light takes 1.3 GB installed, Full 5.4 GB (with its CUDA libraries); the download needs room for
  the zip as well while it is installed (0.7 / 3.7 GB).
- **A demo server** (wizard: "What should this server show?" → demo) replays finished games whose analysis is
  computed in advance, so it computes nothing. The smallest shared server is enough, for example Hetzner CX23
  (2 vCPU, 4 GB RAM, about €6 a month with an IPv4 address, December 2026).

## Without the wizard

The wizard runs these steps; you can run them by hand instead.

1. `sudo bash app/tools/setup_toby.sh` downloads Toby Light, checks it and installs it in `/opt/toby` (or
   `sudo bash app/tools/setup_toby.sh <zip> [sha256]` for a zip you downloaded). With an NVIDIA GPU, also
   `sudo bash app/tools/setup_toby.sh full` (into `/opt/toby-full`).
2. `sudo useradd --system --home /srv/humanboard humanboard && sudo chown -R humanboard: /srv/humanboard` creates
   the service user.
3. `sudo -u humanboard bash app/tools/setup.sh` creates the Python environment.
4. `bash setup.sh --settings-only`, or copy `app/settings.example.toml` to `app/settings.toml` and edit it.
5. Copy `deploy/humanboard.service` to `/etc/systemd/system/` and run `sudo systemctl enable --now humanboard`.
6. Install Caddy, adapt `deploy/Caddyfile` and copy it to `/etc/caddy/Caddyfile`.

## Docker

One `Dockerfile` makes two images, each with its compose file that also starts Caddy for HTTPS:

| Image | Compose file | For |
|---|---|---|
| `humanboard:tournament` | `compose.yaml` | A live broadcast of your tournament. Your settings and API key are mounted into it. |
| `humanboard:demo` | `compose.demo.yaml` | The demo. Games, analysis pack and settings are in the image; nothing to configure. |

Toby is not part of HumanBoard (it comes from its own site), so it is not in the images. Each compose file has a
short `toby` service that downloads it on the first start into a Docker volume and checks it against the site's
manifest; later starts find it there.

**In one command.** On a fresh Ubuntu server, after `git clone` as in [Steps](#steps):

```
sudo bash deploy/docker-server.sh demo demo.example.org https://example.org
sudo bash deploy/docker-server.sh tournament live.example.org https://example.org
```

The script installs Docker if needed, writes `.env`, asks the tournament questions (tournament only, the first
time), opens the firewall if it is on, and starts everything. The address must already point at the server (DNS):
Caddy then gets the HTTPS certificate by itself. Without an address the page is served over plain HTTP at the
server's IP address; the website argument (sites that may show the page in an iframe) can be left out too. Run the
same command again after `git pull`.

**By hand:**

1. Install Docker.
2. Point the page's address at the server (DNS) and write it in a file `.env` in this folder:

   ```
   DOMAIN=live.example.org
   EMBEDDED_IN=https://example.org
   ```

   `EMBEDDED_IN` lists the websites that may show the page in an iframe (space-separated; leave it out if none).
   `DOMAIN=:80` serves the page over plain HTTP at the server's IP address.
3. **Tournament:** `bash setup.sh --settings-only` writes `app/settings.toml` (with the same address under
   `domain`). Create `app/secrets.env` with the API key, or empty without the AI coach (`touch app/secrets.env`).
   Then:

   ```
   docker compose up -d --build
   ```

   **Demo:**

   ```
   docker compose -f compose.demo.yaml up -d --build
   ```

   The demo image has the settings of `app/settings-demo.example.toml` (AI coach off: the coach texts of the demo
   positions are in the pack and need no key). For your own title, language or AI coach, run
   `sudo bash setup.sh --settings-only` (choose the demo) and start it with
   `docker compose -f compose.demo.yaml -f deploy/compose.demo-settings.yaml up -d --build`;
   `deploy/docker-server.sh` does this by itself when `app/settings.toml` exists. The API key reaches the container
   as an environment variable from `app/secrets.env`.
4. Logs: `docker compose logs -f app` (add `-f compose.demo.yaml` before `logs` for the demo). After changing the
   settings: `docker compose restart app`. After `git pull`: run the `up -d --build` command again.

The program sizes its processes from the vCPUs the container sees (see [Choosing a server](#choosing-a-server)).
The images run Toby Light on the CPU only (no GPU is passed into the container); for a GPU server use the wizard.

## Terms

| Term | Meaning |
|---|---|
| Broadcast | A tournament's live page on Lichess (lichess.org/broadcast/...). It has rounds; each round has games. |
| Group | A section of the tournament shown together, such as Open A. One broadcast per group, or one for all. |
| Board | A game's board number in its round; with the group it names a game: A-7. |
| Practical chances | Chances of a White win, a draw or a Black win for these two players with these clocks. |
| Engine | A chess program: Toby 2 (human-like play) for everything on the page, Stockfish (strongest play) only for the AI coach's facts. |
