# Setting up HumanBoard on a server

HumanBoard runs in Docker. One script does the work: it installs Docker, asks a few questions, downloads Toby 2,
sets up HTTPS and prints the code to embed the page in your website. It works on a server with an NVIDIA GPU and on
one without. You need about 30 minutes, most of it waiting for downloads.

## What you need

1. **A server** for the tournament days: Ubuntu 24.04, x86-64, best with an NVIDIA GPU (for example Hetzner GEX);
   see [Choosing a server](#choosing-a-server). With a GPU, its NVIDIA driver must be installed (`nvidia-smi` works).
2. **The broadcast address**, for example `live.example.org`, pointing at the server: an A record (and AAAA for
   IPv6) at your DNS provider with the server's IP address. HTTPS starts working once this record is in place.
3. **Toby 2**: nothing to do. On the first start the setup downloads it from <https://toby.tribychess.org> and checks
   it against the SHA-256 in the site's `toby_manifest.json`: "Toby-linux-full" (about 3.7 GB) on a server with an
   NVIDIA GPU, else "Toby-linux-light" (about 700 MB).
4. **The Lichess broadcast links** of the tournament (one per group, or one for all groups).
5. Optional, for the AI coach: an OpenAI or Azure OpenAI API key.

## Steps

1. Log in to the server with SSH as a user with sudo rights.
2. Get HumanBoard and start the setup:

   ```
   sudo apt update && sudo apt install -y git
   sudo git clone https://github.com/mario-testdome/humanboard.git /srv/humanboard
   cd /srv/humanboard && sudo bash deploy/docker-server.sh
   ```

3. Answer the questions. Enter keeps the value shown in [brackets]. The wizard asks:
   - what the server shows: a tournament or the demo;
   - the tournament: name, page title, short name, colour, what the groups are called;
   - the Lichess broadcasts (it checks each link with Lichess and shows the broadcast's name);
   - the rating for unrated players and the time control;
   - the page: default language, its address, the website that embeds it;
   - the AI coach: on or off, service, model, daily spending limit, API key (not shown as you type).
4. The script then:
   - installs Docker if needed;
   - with an NVIDIA GPU, installs the NVIDIA Container Toolkit (from NVIDIA's package repository) so that the
     container can use the GPU, and runs Toby Full on it; without one, Toby Light runs on the CPU
     (`HUMANBOARD_GPU=off` forces the CPU);
   - opens the firewall for web traffic if it is on;
   - builds and starts HumanBoard, Caddy for HTTPS and, the first time, the download of Toby;
   - restarts HumanBoard after errors and after a reboot (Docker's `restart: unless-stopped`).
5. It ends with the code for your website:

   ```html
   <iframe src="https://live.example.org" style="width:100%;height:100vh;border:0"></iframe>
   ```

   On Tilda, put it in a "HTML code" block (T123). A link straight to one board: `https://live.example.org/#A-7`
   (group A, board 7).

**Changing settings later.** Run `bash setup.sh` (it offers the current answers, so you only change what is
different), or edit `app/settings.toml` ([settings](configuration.md)). Then run `sudo bash deploy/docker-server.sh`
again to apply them.

**On Windows** (a desktop with Docker Desktop and its WSL2 backend), run the same script from WSL as root:
`wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/<path>/humanboard/deploy/docker-server.sh`. Docker Desktop passes an
NVIDIA GPU into the container by itself, so the script installs nothing; without an address the page is at
`http://localhost`. Docker Desktop must be running (Settings → General → start it when you sign in) and reachable
from the distro (Settings → Resources → WSL integration).

**Address and embedding.** The script takes the page's address and the embedding website from the settings
(`domain`, `embedded_in`), or from its arguments: `sudo bash deploy/docker-server.sh tournament live.example.org
https://example.org`. Without an address the page is served over plain HTTP at the server's IP address.

## During the event

| Question | Where to look |
|---|---|
| Is it following the round? | The page itself; the round name is at the top. |
| Is the analysis keeping up? | `https://<address>/api/status`: `latency_s` of the last 10 minutes, `first` (a move to its arrows) and `marks` (to its colours, marks and chances), p50 typical, p90 slowest. |
| Is it using the GPU? | `machine` in `/api/status`: `device` is `gpu` or `cpu`. |
| How many viewers? | `clients` in `/api/status`. |
| What did the AI coach cost today? | `ai_coach.spent_today_usd` in `/api/status`. |
| Errors | `docker compose logs -f app` in `/srv/humanboard` (the script prints the exact command). A status line is logged every minute. |

- **Restarting** (`sudo bash deploy/docker-server.sh`, or `docker compose restart app`) is safe at any time. The
  games and their analysis are saved (every 10 s and on stopping) in the `store` volume, in
  `/app/store/humanboard.sqlite`; after a restart they are back at once and only new moves are computed. A file
  saved for other broadcasts is kept aside under a dated name, and a new one is started.
- **Corrections** of wrongly entered moves on Lichess are handled automatically.
- **If the analysis falls behind** (`marks` p90 above about 10 s while games are live), the server is too small.
  Current positions and the positions viewers look at still go first; move to a bigger server.
- **A settings problem** stops the program with a one-sentence message in the log; Docker keeps restarting it
  until the file is fixed.

## After the event: the archive

The finished games can stay online for weeks or months on a very small server (1 vCPU, 1 GB of memory is plenty):
the archive serves the saved games with all their arrows, graphs and AI texts and computes nothing (no Toby, no
Stockfish, no AI calls; positions that were never analysed show without analysis).

1. On the tournament server, while it still runs: `bash deploy/export-archive.sh`. It writes
   `humanboard-archive.tar.gz` (the saved games and the settings).
2. Copy that file to the new server, into a checkout of this repository, and run
   `sudo bash deploy/docker-server.sh archive` there. It unpacks the file and starts the archive
   (`compose.archive.yaml`: the program with `--archive`, the file mounted read-only, and Caddy for HTTPS).
3. Point the DNS record at the new server, then stop the tournament server (`docker compose down` in
   `/srv/humanboard`) and delete it at your provider. If the AI key was made only for the event, revoke it.

To end the archive, stop it and delete the server; the tarball is the whole record of the event.

**Updating HumanBoard:**

```
cd /srv/humanboard && sudo git pull && sudo bash deploy/docker-server.sh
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
- The program sizes itself at start from the vCPUs the container sees and the GPU (see
  [Processes and threads](architecture.md#processes-and-threads)); `/api/status` (`machine`) shows what it chose.
  The AI coach's Stockfish pool (8 processes) runs at a lower priority than Toby.
- **RAM.** About 1.5 GB per Toby process with Light, about 3 GB with Full (with its Stockfish helpers), plus 2 GB.
  The README has a [table](../README.md#how-big-a-server).
- **Disk.** Docker and the images take a few GB. Toby Light takes 1.3 GB installed, Full 5.4 GB (with its CUDA
  libraries); the download needs room for the zip as well while it is installed (0.7 / 3.7 GB).
- **A demo server** (`sudo bash deploy/docker-server.sh demo`) replays finished games whose analysis is computed in
  advance, so it computes nothing. The smallest shared server is enough, for example Hetzner CX23 (2 vCPU, 4 GB RAM,
  about €6 a month with an IPv4 address, December 2026).

## How the Docker setup is built

One `Dockerfile` makes two images, each with its compose file that also starts Caddy for HTTPS:

| Image | Compose file | For |
|---|---|---|
| `humanboard:tournament` | `compose.yaml` | A live broadcast of your tournament. Your settings and API key are mounted into it. |
| `humanboard:demo` | `compose.demo.yaml` | The demo. Games, analysis pack and settings are in the image; nothing to configure. |

- `compose.gpu.yaml`, added on top of either, downloads Toby Full instead of Light and passes the GPU into the
  container (NVIDIA driver and NVIDIA Container Toolkit on the host).
- `deploy/compose.demo-settings.yaml`, added on top of the demo, mounts your own `app/settings.toml` and API key
  (your own title, language or AI coach for the demo); the script adds it when `app/settings.toml` exists.
- Toby is not part of HumanBoard (it comes from its own site), so it is not in the images. A short `toby` service
  downloads it on the first start into a Docker volume and checks it against the site's manifest; later starts find
  it there.
- `.env` beside the compose files holds `DOMAIN` (the address, or `:80` for plain HTTP at the IP address) and
  `EMBEDDED_IN` (the sites that may show the page in an iframe, space-separated). The script writes it.

**By hand**, without the script: install Docker (and for a GPU the NVIDIA Container Toolkit), write `.env`, run
`bash setup.sh` for `app/settings.toml`, create `app/secrets.env` (empty without the AI coach), then

```
docker compose up -d --build                                   # tournament, CPU
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build   # tournament, GPU
docker compose -f compose.demo.yaml up -d --build              # demo
```

## Terms

| Term | Meaning |
|---|---|
| Broadcast | A tournament's live page on Lichess (lichess.org/broadcast/...). It has rounds; each round has games. |
| Group | A section of the tournament shown together, such as Open A. One broadcast per group, or one for all. |
| Board | A game's board number in its round; with the group it names a game: A-7. |
| Practical chances | Chances of a White win, a draw or a Black win for these two players with these clocks. |
| Engine | A chess program: Toby 2 (human-like play) for everything on the page, Stockfish (strongest play) only for the AI coach's facts. |
