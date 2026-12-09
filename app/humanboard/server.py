"""HTTP side: static widget, JSON endpoints and the single SSE stream."""
import asyncio
import collections
import gzip
import itertools
import json
import random
import re
import time
import logging
from pathlib import Path

import chess
from aiohttp import web

log = logging.getLogger("server")
WEB = Path(__file__).resolve().parent.parent / "web"


def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


class Hub:
    """Fan-out of events to SSE clients, each getting only what its screen shows (POST /api/sub):
      * rows: groups whose game list is on screen ("*" = all), plus followed games: a thin "row" event per
        change of a game and a thin "rowa" event when the current position gets its eval or chances;
      * game: the open game: every "game" event (moves) and every "analysis" event of that game.
    A client that cannot keep up is disconnected."""

    def __init__(self, tournament):
        self.t = tournament
        self.clients = {}  # queue -> subscription {"rows": set, "follow": set, "game": key or None}
        self.by_id = {}    # client id -> queue
        self.ids = itertools.count(1)

    @staticmethod
    def parse_sub(d):
        rows = d.get("rows")
        rows = {"*"} if rows is None else set(rows if isinstance(rows, list) else [rows])
        return {"rows": rows, "follow": set(d.get("follow") or []), "game": d.get("game")}

    def _wants_row(self, s, key):
        g = self.t.games.get(key)
        return key in s["follow"] or "*" in s["rows"] or (g is not None and g.group in s["rows"])

    async def publish(self, event, data):
        if event == "analysis" and data["key"] in self.t.games:
            self.t.games[data["key"]].aver += 1  # the cached full game JSON is out of date
        full = row = None
        for q, s in list(self.clients.items()):
            if event in ("game", "analysis"):
                key = data["key"]
                if s["game"] == key:
                    msg = full = full or sse(event, data)
                elif self._wants_row(s, key):
                    if row is None:
                        row = self._row(event, data) or b""
                    msg = row
                else:
                    continue
                if not msg:
                    continue
            else:
                msg = full = full or sse(event, data)
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                self.clients.pop(q, None)

    def _row(self, event, data):
        if event == "game":  # meta only, without the moves
            return sse("row", {k: v for k, v in data.items() if k not in ("moves", "fens", "from")})
        g = self.t.games.get(data["key"])
        if g is None or data["ply"] != g.ply or data["stage"] not in ("sf", "toby"):
            return None  # the list shows the current position only
        d = data["data"]
        thin = {"wp": d["wp"], "cp": d["cp"], "mate": d["mate"]} if data["stage"] == "sf" else {"wdl": d["wdl"]}
        return sse("rowa", {"key": data["key"], "ply": data["ply"], "fen": data["fen"], "stage": data["stage"], "data": thin})


def make_app(cfg, tournament, pipeline, hub):
    routes = web.RouteTableDef()

    ev = cfg["event"]

    def client_ip(req):
        """The viewer's address for the per-client limits. X-Forwarded-For is set by the client itself unless a
        proxy of ours overwrites it, so it is used only with server.trust_proxy (behind Caddy / nginx); the
        proxy's own entry is the last one."""
        if cfg["server"].get("trust_proxy"):
            xff = req.headers.get("X-Forwarded-For")
            if xff:
                return xff.split(",")[-1].strip()
        return req.remote or ""

    def page():
        """index.html with the event's names and accent colour (read again when the file changes)."""
        mtime = (WEB / "index.html").stat().st_mtime
        if page.cache is None or page.cache[0] != mtime:
            h = (WEB / "index.html").read_text(encoding="utf-8")
            esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
            if not ev["source_url"]:  # no address of the source code known: no "Source code" link
                h = re.sub(r"<!--source-->.*?<!--/source-->", "", h, flags=re.S)
            for k, v in (("{{TITLE}}", ev["title"]), ("{{SHORT}}", ev["short"]), ("{{ACCENT}}", ev["accent"]),
                         ("{{SOURCE}}", ev["source_url"]),
                         ("{{LANGS}}", json.dumps(cfg["_langs"], ensure_ascii=False)),
                         ("{{LANG}}", ev["language"])):
                h = h.replace(k, esc(v))
            page.cache = (mtime, h)
        return page.cache[1]
    page.cache = None

    @routes.get("/")
    async def index(_):
        return web.Response(text=page(), content_type="text/html", headers={"Cache-Control": "no-cache"})

    @routes.get("/api/state")
    async def state(_):
        return web.json_response(tournament.overview())

    game_cache = {}  # key -> (version, gzip bytes, plain bytes): one serialisation per change, for all viewers

    @routes.get("/api/game/{key}")
    async def game(req):
        g = tournament.games.get(req.match_info["key"])
        if g is None:
            raise web.HTTPNotFound()
        ver = (g.lichess_id, g.rev, g.aver)
        c = game_cache.get(g.key)
        if c is None or c[0] != ver:
            body = json.dumps(g.full(), separators=(",", ":")).encode()
            c = game_cache[g.key] = (ver, gzip.compress(body, 5), body)
        if "gzip" in req.headers.get("Accept-Encoding", ""):
            return web.Response(body=c[1], content_type="application/json",
                                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        return web.Response(body=c[2], content_type="application/json")

    @routes.post("/api/sub")
    async def subscribe(req):
        """What a connected client shows: {id, rows: [groups] or "*", follow: [keys], game: key or null}."""
        try:
            d = await req.json()
            q = hub.by_id[int(d["id"])]
        except (KeyError, ValueError, TypeError, json.JSONDecodeError):
            raise web.HTTPNotFound()
        if q in hub.clients:
            hub.clients[q] = Hub.parse_sub(d)
            # the position on the viewer's board is analysed first, then the rest of that game (see JobQueue)
            g = tournament.games.get(d.get("game"))
            view = d.get("view")
            ply = (view if isinstance(view, int) and 0 <= view <= g.ply else g.ply) if g else None
            await pipeline.set_view(int(d["id"]), g, ply)
        return web.json_response({"ok": True})

    @routes.post("/api/line")
    async def line(req):
        """A viewer's own line: {key, ply (branch point), moves: [uci, ...]} -> {fen, sf}. Stockfish only: no Toby
        and no AI coach in viewers' lines (see Pipeline.analyse_line)."""
        try:
            d = await req.json()
            g = tournament.games[d["key"]]
            ply, moves = int(d["ply"]), [str(m) for m in d["moves"]]
            if not 0 <= ply <= len(g.moves) or not 1 <= len(moves) <= 40:
                raise ValueError("bad ply or line length")
            board = chess.Board(g.fen_at(ply))
            for m in moves:
                mv = chess.Move.from_uci(m)
                if mv not in board.legal_moves:
                    raise ValueError("illegal move")
                board.push(mv)
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
            raise web.HTTPBadRequest(text=str(e))
        if board.is_game_over():
            return web.json_response({"fen": board.fen(), "over": True})
        res = await pipeline.analyse_line(g, ply, moves, board.fen())
        if res is None:
            return web.json_response({"busy": True}, status=503)
        return web.json_response(res)

    inflight = {}                                   # (fen, uci) -> future of an explanation being written
    taps = collections.defaultdict(collections.deque)  # client -> times of explanation requests
    TAPS_PER_HOUR = 30

    POSITION = "position"  # uci value for an explanation of the position (stored under this key)
    # demo: the AI coach texts of game positions come from the demo pack (never written while it loops); taps on the
    # bar or an arrow are written on request within the daily limit and kept, so each is paid for once
    demo = cfg["demo"]["enabled"]

    @routes.post("/api/explain")
    async def explain(req):
        """A viewer tapped a candidate move: {key, ply, moves (own line, may be empty), uci} -> {text}.
        Game positions keep their explanations (shared by all viewers); costs have their own daily cap."""
        llm = pipeline.llm
        if llm is None:
            return web.json_response({"off": True}, status=503)
        try:
            d = await req.json()
            g = tournament.games[d["key"]]
            ply, line, uci = int(d["ply"]), [str(m) for m in d.get("moves") or []], str(d["uci"])
            lang = d.get("lang") if d.get("lang") in cfg["_langs"] else "en"
            pos = uci == POSITION  # the viewer asked about the position itself (tap on the bar)
            if not 0 <= ply <= len(g.moves) or len(line) > 40:
                raise ValueError("bad ply or line length")
            board = chess.Board(g.fen_at(ply))
            for i, m in enumerate(line + ([] if pos else [uci])):
                mv = chess.Move.from_uci(m)
                if mv not in board.legal_moves:
                    raise ValueError("illegal move")
                if i < len(line):  # the tapped move itself is not played
                    board.push(mv)
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
            raise web.HTTPBadRequest(text=str(e))
        fen = board.fen()
        if line:  # viewers' lines: Stockfish only
            return web.json_response({"line": True}, status=409)
        # the AI only puts facts into words: it waits for all of them (asked for at once in lazy facts mode)
        if not await pipeline.facts(g, ply, fen):
            return web.json_response({"notready": True}, status=409)
        a = g.analysis.get(ply)
        if a and a.get("fen") != fen:
            a = None
        if not a or not a.get("toby") or not a["toby"].get("final", True):  # marks still on the way
            return web.json_response({"notready": True}, status=409)
        store = a.setdefault("explain", {})
        skey = uci if lang == "en" else f"{uci}|{lang}"  # explanations are kept per language
        if skey in store:
            return web.json_response({"text": store[skey]})
        ident = (fen, uci)  # one call writes every language
        if ident not in inflight:
            client = client_ip(req)
            t, now = taps[client], time.time()
            while t and t[0] < now - 3600:
                t.popleft()
            if len(t) >= TAPS_PER_HOUR:
                return web.json_response({"limit": True}, status=429)
            t.append(now)

            async def write():
                if pos:
                    res = await llm.explain(g, ply, line, a, None, None)
                else:
                    sf_after = await pipeline.sf_after(g.moves[:ply] + line + [uci])
                    res = await llm.explain(g, ply, line, a, uci, sf_after)
                if res is None:
                    return None
                for lg, text in res[0].items():  # every language comes from one call
                    store[uci if lg == "en" else f"{uci}|{lg}"] = text
                return res[0]
            inflight[ident] = asyncio.ensure_future(write())
            inflight[ident].add_done_callback(lambda _f: inflight.pop(ident, None))
        try:
            texts = await asyncio.shield(inflight[ident])
        except Exception as e:
            log.warning("explain failed: %s", e)
            return web.json_response({"error": True}, status=502)
        if texts is None:
            return web.json_response({"budget": True}, status=503)
        return web.json_response({"text": texts.get(lang) or texts.get("en")})

    coach_calls = collections.defaultdict(collections.deque)  # client -> request times (LLM texts written)
    COACH_PER_HOUR = 120

    @routes.post("/api/coach")
    async def coach(req):
        """AI coach text of the position on a viewer's board (only written when someone has the AI coach tab
        open): {key, ply, moves} -> {source, text}. Game positions keep the text and publish it to everyone."""
        llm = pipeline.llm
        try:
            d = await req.json()
            g = tournament.games[d["key"]]
            ply, line = int(d["ply"]), [str(m) for m in d.get("moves") or []]
            if llm is None and not (demo and not line):  # a demo's game positions have their texts in the pack
                return web.json_response({"off": True}, status=503)
            lang = d.get("lang") if d.get("lang") in cfg["_langs"] else "en"
            if not 0 <= ply <= len(g.moves) or len(line) > 40:
                raise ValueError("bad ply or line length")
            board = chess.Board(g.fen_at(ply))
            for m in line:
                mv = chess.Move.from_uci(m)
                if mv not in board.legal_moves:
                    raise ValueError("illegal move")
                board.push(mv)
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
            raise web.HTTPBadRequest(text=str(e))
        fen = board.fen()
        if line:  # viewers' lines: Stockfish only
            return web.json_response({"line": True}, status=409)
        if not demo and not await pipeline.facts(g, ply, fen):  # the AI only puts facts into words: all of them
            return web.json_response({"notready": True}, status=409)
        a = g.analysis.get(ply)
        if a and a.get("fen") != fen:
            a = None
        if not a or not a.get("toby") or not a["toby"].get("final", True):  # marks still on the way
            return web.json_response({"notready": True}, status=409)
        stage = "llm" if lang == "en" else f"llm_{lang}"  # coach texts are kept per language
        if a.get(stage):
            if demo and not line:  # the pack's text, after a delay like the AI's own
                await asyncio.sleep(random.uniform(*cfg["demo"]["ai_delay"]))
            return web.json_response(a[stage])
        if demo and not line:  # demo: game positions only have the texts of its pack (no AI cost while it loops)
            from .llm import template
            return web.json_response({"source": "template", "text": template(g, ply, a)})
        ident = ("coach", fen)  # one call writes every language
        if ident not in inflight:
            client = client_ip(req)
            t, now = coach_calls[client], time.time()
            while t and t[0] < now - 3600:
                t.popleft()
            if len(t) >= COACH_PER_HOUR:
                return web.json_response({"limit": True}, status=429)
            t.append(now)

            async def write():
                # what a stronger player would choose here (2 quick Toby calls, only when a text is written)
                gap = int(cfg["toby"].get("stronger_gap") or 0)
                moves = g.moves[:ply] + line
                own = int((g.white if len(moves) % 2 == 0 else g.black).get("elo_eff") or 0)
                if gap and own and not a["toby"].get("level"):
                    lv = await pipeline.level(moves, own, min(2800, own + gap))
                    if lv:
                        a["toby"]["level"] = lv
                out = await llm.describe(g, ply, line, a)
                for lg, res in out.items():
                    st = "llm" if lg == "en" else f"llm_{lg}"
                    a[st] = res
                    if not line and g.fen_at(ply) == fen:
                        await hub.publish("analysis", {"key": g.key, "ply": ply, "fen": fen, "stage": st, "data": res})
                return out
            inflight[ident] = asyncio.ensure_future(write())
            inflight[ident].add_done_callback(lambda _f: inflight.pop(ident, None))
        try:
            out = await asyncio.shield(inflight[ident])
        except Exception as e:
            log.warning("coach failed: %s", e)
            return web.json_response({"error": True}, status=502)
        return web.json_response(out.get(lang) or out["en"])

    @routes.post("/api/byrating")
    async def by_rating(req):
        """Graph 'moves by rating': {key, ply, moves (viewer's own line, may be empty)} -> {grid, moves}."""
        try:
            d = await req.json()
            g = tournament.games[d["key"]]
            ply, line = int(d["ply"]), [str(m) for m in d.get("moves") or []]
            if not 0 <= ply <= len(g.moves) or len(line) > 40:
                raise ValueError("bad ply or line length")
            board = chess.Board(g.fen_at(ply))
            for m in line:
                mv = chess.Move.from_uci(m)
                if mv not in board.legal_moves:
                    raise ValueError("illegal move")
                board.push(mv)
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
            raise web.HTTPBadRequest(text=str(e))
        if line:  # viewers' lines: Stockfish only
            return web.json_response({"line": True}, status=409)
        if board.is_game_over():
            return web.json_response({"over": True})
        res = await pipeline.by_rating(g.moves[:ply] + line, board.fen())
        if res is None:
            return web.json_response({"busy": True}, status=503)
        return web.json_response(res)

    @routes.get("/api/status")
    async def status(_):
        return web.json_response({"derived": cfg["_derived"], "clients": len(hub.clients),
                                  "games": len(tournament.games), **pipeline.status()})

    @routes.get("/events")
    async def events(req):
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        await resp.prepare(req)
        q = asyncio.Queue(maxsize=2000)
        cid = next(hub.ids)
        await resp.write(b"retry: 3000\n" + sse("hello", {"id": cid}) + sse("snapshot", tournament.overview()))
        hub.clients[q] = Hub.parse_sub({"rows": req.query.get("rows", "*").split(","),
                                         "follow": [k for k in req.query.get("follow", "").split(",") if k],
                                         "game": req.query.get("game") or None})
        hub.by_id[cid] = q
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    msg = b": keepalive\n\n"
                if q not in hub.clients and q.empty():
                    break
                await resp.write(msg)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            hub.clients.pop(q, None)
            hub.by_id.pop(cid, None)
            await pipeline.set_view(cid, None, None)
        return resp

    @web.middleware
    async def revalidate(req, handler):
        # widget files change between versions: browsers must revalidate (cheap 304s via Last-Modified)
        resp = await handler(req)
        if req.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    app = web.Application(middlewares=[revalidate])
    app.add_routes(routes)
    app.router.add_static("/static/", WEB, show_index=False)
    return app
