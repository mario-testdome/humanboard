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

from aiohttp import web

from . import constants as C
from .coach import stage as text_stage

log = logging.getLogger("server")
WEB = Path(__file__).resolve().parent.parent / "web"


def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


class Hub:
    """Fan-out of events to SSE clients, each getting only what its screen shows (POST /api/sub):
      * rows + round: groups whose game list is on screen ("*" = all) in the round shown (None: the current one): a
        thin "row" event per change of a game and a thin "rowa" event when the current position gets its practical
        chances;
      * game: the open game: every "game" event (moves) and every "analysis" event of that game.
    Other events ("rounds", "broadcast") go to everyone. A client that cannot keep up is disconnected."""

    def __init__(self, tournament):
        self.t = tournament
        self.clients = {}  # queue -> subscription {"rows": set, "round": int or None, "game": key or None}
        self.by_id = {}    # client id -> queue
        self.ids = itertools.count(1)

    @staticmethod
    def parse_sub(d):
        rows = d.get("rows")
        rows = {"*"} if rows is None else set(rows if isinstance(rows, list) else [rows])
        rnd = d.get("round")
        return {"rows": rows, "round": rnd if isinstance(rnd, int) else None, "game": d.get("game")}

    @staticmethod
    def _wants_row(s, g, cur):
        if g is None or g.round != (s["round"] if s["round"] is not None else cur):
            return False
        return "*" in s["rows"] or g.group in s["rows"]

    async def publish(self, event, data):
        if event == "analysis" and data["key"] in self.t.games:
            self.t.games[data["key"]].aver += 1  # the cached full game JSON is out of date
        full = row = None
        cur = self.t.current_round() if event in ("game", "analysis") and self.clients else None
        for q, s in list(self.clients.items()):
            if event in ("game", "analysis"):
                key = data["key"]
                if s["game"] == key:
                    msg = full = full or sse(event, data)
                elif self._wants_row(s, self.t.games.get(key), cur):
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
        if g is None or data["ply"] != g.ply or data["stage"] != "toby" or not data["data"].get("wdl"):
            return None  # the list shows the practical chances of the current position only
        return sse("rowa", {"key": data["key"], "ply": data["ply"], "fen": data["fen"], "stage": "toby",
                            "data": {"wdl": data["data"]["wdl"]}})


def make_app(cfg, tournament, analyser, hub):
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

    def json_body(req, cache, ckey, ver, make):
        """A JSON answer serialised once per version for all viewers (gzip when the browser takes it)."""
        c = cache.get(ckey)
        if c is None or c[0] != ver:
            body = json.dumps(make(), separators=(",", ":")).encode()
            c = cache[ckey] = (ver, gzip.compress(body, 5), body)
        if "gzip" in req.headers.get("Accept-Encoding", ""):
            return web.Response(body=c[1], content_type="application/json",
                                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        return web.Response(body=c[2], content_type="application/json")

    game_cache, round_cache = {}, {}

    @routes.get("/api/game/{key}")
    async def game(req):
        g = tournament.games.get(req.match_info["key"])
        if g is None:
            raise web.HTTPNotFound()
        return json_body(req, game_cache, g.key, g.version(), g.full)

    @routes.get("/api/round/{n}")
    async def round_games(req):
        """The overview rows of one round: {round, games}."""
        try:
            n = int(req.match_info["n"])
        except ValueError:
            raise web.HTTPBadRequest(text="bad round")
        gs = [g for g in tournament.games.values() if g.round == n]
        ver = tuple(sorted((g.key, g.version()) for g in gs))
        return json_body(req, round_cache, n, ver, lambda: {"round": n, "games": tournament.round_games(n)})

    @routes.post("/api/sub")
    async def subscribe(req):
        """What a connected client shows: {id, rows: [groups] or "*", round: n or null, game: key or null,
        view: ply}."""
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
            await analyser.set_view(int(d["id"]), g, ply)
        return web.json_response({"ok": True})

    def position(d):
        """The game and ply a request is about: {key, ply}."""
        try:
            g = tournament.games[d["key"]]
            ply = int(d["ply"])
        except (KeyError, ValueError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e))
        if not 0 <= ply <= len(g.moves):
            raise web.HTTPBadRequest(text="bad ply")
        return g, ply

    async def body(req):
        try:
            d = await req.json()
        except json.JSONDecodeError as e:
            raise web.HTTPBadRequest(text=str(e))
        if not isinstance(d, dict):
            raise web.HTTPBadRequest(text="expected an object")
        return d

    # demo: the AI coach texts come from the demo pack (never written while it loops)
    demo = cfg["demo"]["enabled"]
    archive = bool(cfg.get("archive"))  # an archive server shows saved texts and graphs only
    coach_calls = collections.defaultdict(collections.deque)  # client -> times of texts asked to be written

    @routes.post("/api/coach")
    async def coach(req):
        """The AI coach text of a game position: {key, ply, lang} -> {text}; {off: true} when the AI coach is not
        available, {none: true} on an archive server without a saved text. Written once (on request, or by the
        analyser for every position), kept and sent to everyone watching."""
        d = await body(req)
        if not cfg["ai_coach"].get("enabled"):  # off: no texts at all, not even saved or demo ones
            return web.json_response({"off": True}, status=503)
        g, ply = position(d)
        lang = d.get("lang") if d.get("lang") in cfg["_langs"] else "en"
        fen = g.fen_at(ply)
        st = text_stage(lang)
        a = g.analysis.get(ply)
        if a and a.get("fen") == fen and a.get(st):
            return web.json_response(a[st])
        if demo:
            # the pack's entry, also while the position's analysis is still "arriving" (grey arrows) on the page
            p = analyser.demo_entry(g, ply, fen) if analyser.demo_entry else None
            p = p or (a if a and a.get("fen") == fen else None)
            res = p and (p.get(st) or p.get("coach"))  # the English text when the pack has no translation
            if res:
                await asyncio.sleep(random.uniform(*C.DEMO_AI_DELAY))
                return web.json_response(res)
            return web.json_response({"off": True}, status=503)
        if archive:
            return web.json_response({"none": True})
        coach = analyser.coach
        if coach is None or not coach.available():
            return web.json_response({"off": True}, status=503)
        if (g.key, ply, fen) not in analyser.coach_inflight:
            client, now = client_ip(req), time.time()
            t = coach_calls[client]
            while t and t[0] < now - 3600:
                t.popleft()
            if len(t) >= C.COACH_PER_HOUR:
                return web.json_response({"limit": True}, status=429)
            t.append(now)
        try:
            out = await asyncio.shield(analyser.coach_text(g, ply, fen))
        except Exception:
            log.exception("coach failed")
            return web.json_response({"off": True}, status=503)
        if out == "notready":
            return web.json_response({"notready": True}, status=409)
        if out is None:
            return web.json_response({"off": True}, status=503)
        return web.json_response(out.get(lang) or out["en"])

    @routes.post("/api/byrating")
    async def by_rating(req):
        """Graph 'moves by rating' of a game position: {key, ply} -> {grid, moves}."""
        g, ply = position(await body(req))
        fen = g.fen_at(ply)
        if analyser._game_over(fen):
            return web.json_response({"over": True})
        a = g.analysis.get(ply)
        if a and a.get("fen") == fen and a.get("curve"):
            return web.json_response(a["curve"])
        if archive:
            return web.json_response({"none": True})
        res = await analyser.by_rating(g.moves[:ply], fen, (g.key, ply))
        if res is None:
            return web.json_response({"busy": True}, status=503)
        return web.json_response(res)

    @routes.get("/api/status")
    async def status(_):
        return web.json_response({"machine": cfg["_derived"], "archive": archive, "clients": len(hub.clients),
                                  "games": len(tournament.games), "rounds": tournament.rounds_info(),
                                  **analyser.status()})

    @routes.get("/events")
    async def events(req):
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        await resp.prepare(req)
        q = asyncio.Queue(maxsize=2000)
        cid = next(hub.ids)
        await resp.write(b"retry: 3000\n" + sse("hello", {"id": cid}) + sse("snapshot", tournament.overview()))
        hub.clients[q] = Hub.parse_sub({"rows": req.query.get("rows", "*").split(","),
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
            await analyser.set_view(cid, None, None)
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
