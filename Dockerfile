# Two images from one file (see docs/install.md, "Docker"):
#   --target tournament   a live broadcast of your tournament (compose.yaml)
#   --target demo         the demo: New Zagreb Classic 2026 games replayed with their analysis (compose.demo.yaml)
# (an archive server, compose.archive.yaml, runs the tournament image with --archive: no Toby needed)
# Toby (with its Stockfish) is not in the images: the compose files' "toby" service downloads it from
# https://toby.tribychess.org on the first start (tools/get_toby.py) into a volume mounted at /opt/toby.
FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --system --create-home --home-dir /app humanboard
WORKDIR /app
COPY app/requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY app/humanboard ./humanboard
COPY app/prompts ./prompts
COPY app/data ./data
COPY app/web ./web
COPY app/tools/get_toby.py ./tools/
RUN mkdir -p /app/logs /app/store && chown humanboard /app/logs /app/store
USER humanboard
EXPOSE 8080
CMD ["python", "-m", "humanboard", "--config", "/app/settings.toml", "--host", "0.0.0.0", "--port", "8080"]

# the demo: its games and analysis pack, and settings that work as they are (mount your own settings.toml over
# them to change the title, language or AI coach)
FROM base AS demo
COPY app/demo ./demo
COPY app/settings-demo.example.toml ./settings.toml

# a tournament: app/settings.toml (bash setup.sh) and app/secrets.env are mounted into /app
FROM base AS tournament
