"""Lichess broadcast ingest: every round of each configured broadcast, the ongoing one via its PGN stream.

Terms (as on Lichess): a broadcast is one tournament's page on Lichess (its API calls this object "tour"); it has
rounds, and each round has games. Per broadcast: read the broadcast (its rounds, numbered from 1 in their order there),
pick the ongoing round (else the latest started one, else the first) and stream
/api/stream/broadcast/round/{round id}.pgn. The stream sends every game first and then the full PGN of a game whenever
it changes. On a dropped stream we reconnect, which reloads everything. The other rounds that have started are read
once (/api/broadcast/round/{round id}.pgn), and a round once more when the stream leaves it. The broadcast is read again
every minute to notice when the next round starts.
"""
import asyncio
import logging
import re
import time

import aiohttp

from . import constants as C

log = logging.getLogger("ingest")


class BroadcastFollower:
    def __init__(self, cfg, idx, bcfg, tournament, analyser, publish, session):
        self.cfg, self.idx, self.bcfg = cfg, idx, bcfg
        self.t, self.analyser, self.publish, self.session = tournament, analyser, publish, session
        self.base = C.LICHESS
        self.round_id = None
        self.round_n = {}     # round id -> number (from 1, the order on Lichess)
        self.loaded = set()   # ids of rounds other than the streamed one, read since the start
        self.info = {"idx": idx, "name": None, "round": None, "roundId": None, "status": "starting",
                     "group": bcfg.get("group"), "groups": list((bcfg.get("groups") or {}).keys())}
        tournament.broadcasts[idx] = self.info

    async def _get_json(self, url):
        async with self.session.get(url, headers={"Accept": "application/json"}) as r:
            if r.status == 429:
                log.warning("429 from Lichess; waiting 60 s")
                await asyncio.sleep(60)
                raise RuntimeError("rate limited")
            r.raise_for_status()
            return await r.json()

    def _where(self):
        groups = self.bcfg.get("groups") or {}
        return "group " + ", ".join(groups) if groups else f"group {self.bcfg.get('group') or '?'}"

    async def pick_round(self):
        if not self.bcfg.get("broadcast_id") and self.bcfg.get("round_id"):
            # the organizer pasted the link of a round (or a game): follow its whole broadcast
            data = await self._get_json(f"{self.base}/api/broadcast/-/-/{self.bcfg['round_id']}")
            self.bcfg["broadcast_id"] = data["tour"]["id"]  # Lichess calls the broadcast "tour"
            log.info("broadcast %d: link of a round, following broadcast %s", self.idx, self.bcfg["broadcast_id"])
        data = await self._get_json(f"{self.base}/api/broadcast/{self.bcfg['broadcast_id']}")
        rounds = data.get("rounds", [])
        self.info["name"] = data.get("tour", {}).get("name")
        now_ms = time.time() * 1000
        # the latest ongoing round: an earlier round can stay marked ongoing if it was never closed
        chosen = next((r for r in reversed(rounds) if r.get("ongoing")), None)
        if chosen is None:
            started = [r for r in rounds if r.get("finished") or (r.get("startsAt") or 0) <= now_ms]
            chosen = started[-1] if started else (rounds[0] if rounds else None)
        listed = []
        for n, r in enumerate(rounds, 1):
            self.round_n[r["id"]] = n
            st = ("live" if r.get("ongoing") else "finished" if r.get("finished") else
                  "started" if (r.get("startsAt") or 0) and r["startsAt"] <= now_ms else "upcoming")
            if r is not chosen and st == "live":
                st = "started"  # an earlier round left marked ongoing
            listed.append({"n": n, "id": r["id"], "name": r.get("name"), "status": st, "startsAt": r.get("startsAt")})
        if listed != self.t.rounds.get(self.idx):
            self.t.rounds[self.idx] = listed
            await self.publish("rounds", self.t.rounds_info())
        if chosen is None:
            return None, None, None
        status = "live" if chosen.get("ongoing") else ("finished" if chosen.get("finished") else "upcoming")
        return chosen["id"], chosen.get("name"), status

    async def load_rounds(self):
        """Read every round that has started, except the streamed one, once (its games and their analysis then
        stay; the saved games make this cheap after a restart)."""
        for r in self.t.rounds.get(self.idx, []):
            if r["id"] == self.round_id or r["id"] in self.loaded or r["status"] == "upcoming":
                continue
            try:
                async with self.session.get(f"{self.base}/api/broadcast/round/{r['id']}.pgn") as resp:
                    if resp.status == 429:
                        log.warning("429 from Lichess; reading the other rounds later")
                        return
                    resp.raise_for_status()
                    text = await resp.text()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # tried again in a minute (_watch_round); the live round goes on meanwhile
                log.warning("broadcast %d: round %s cannot be read now: %s", self.idx, r["name"] or r["n"], e)
                continue
            games = split_games(text)
            for p in games:
                await self._apply(p, True, r["id"])
            self.loaded.add(r["id"])
            log.info("broadcast %d: round %s read (%d games)", self.idx, r["name"] or r["n"], len(games))

    async def run(self):
        backoff = 2
        while True:
            try:
                rid, rname, status = await self.pick_round()
                if rid is None:
                    self.info["status"] = "no rounds"
                    await self.publish("broadcast", self.info)
                    await asyncio.sleep(60)
                    continue
                if rid != self.round_id:
                    log.info("broadcast %d: following round %s (%s)", self.idx, rname, rid)
                    if self.round_id is not None:
                        self.loaded.discard(self.round_id)  # the round just left: read once more, as it ended
                    self.round_id = rid
                    self.loaded.discard(rid)
                self.info.update(round=rname, roundId=rid, status=status or "live")
                await self.publish("broadcast", self.info)
                await self.load_rounds()
                await self.stream(rid)
                backoff = 2
            except asyncio.CancelledError:
                raise
            except aiohttp.ClientResponseError as e:
                if e.status == 404:
                    log.error("broadcast %d (%s): Lichess does not know this broadcast. Check its link under "
                              "[broadcasts] in the settings; trying again in 60 s", self.idx, self._where())
                    self.info["status"] = "not found"
                    await self.publish("broadcast", self.info)
                    await asyncio.sleep(60)
                    continue
                log.warning("broadcast %d: Lichess answered %s; retry in %d s", self.idx, e.status, backoff)
                self.info["status"] = "reconnecting"
                await self.publish("broadcast", self.info)
                await asyncio.sleep(backoff)
                backoff = min(60, backoff * 2)
            except Exception as e:
                log.warning("broadcast %d: %s: %s; retry in %d s", self.idx, type(e).__name__, e, backoff)
                self.info["status"] = "reconnecting"
                await self.publish("broadcast", self.info)
                await asyncio.sleep(backoff)
                backoff = min(60, backoff * 2)

    async def stream(self, rid):
        """Stream one round until it ends, the connection drops, or a different round becomes current."""
        url = f"{self.base}/api/stream/broadcast/round/{rid}.pgn"
        checker = asyncio.create_task(self._watch_round(rid))
        read = None
        try:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)
            async with self.session.get(url, timeout=timeout) as r:
                if r.status == 429:
                    log.warning("429 on stream; waiting 60 s")
                    await asyncio.sleep(60)
                    return
                r.raise_for_status()
                log.info("broadcast %d: stream open", self.idx)
                buf = ""
                initial = True  # the first batch is the whole round: treat it as backfill
                t_open = time.time()
                while True:
                    read = asyncio.ensure_future(r.content.read(65536))
                    done, _ = await asyncio.wait({read, checker}, timeout=2.0, return_when=asyncio.FIRST_COMPLETED)
                    if checker in done:
                        read.cancel()
                        log.info("broadcast %d: round changed, switching", self.idx)
                        return
                    if read in done:
                        chunk = read.result()
                        if not chunk:
                            log.info("broadcast %d: stream ended", self.idx)
                            await self._flush(buf, initial)
                            await asyncio.sleep(5)
                            return
                        buf += chunk.decode("utf-8", "replace")
                        parts = buf.split("\n\n\n")
                        buf = parts.pop()
                        for p in parts:
                            await self._apply(p, initial, rid)
                    else:
                        read.cancel()
                        # idle: a complete game may sit in the buffer without the trailing separator
                        if buf.strip().endswith(("1-0", "0-1", "1/2-1/2", "*")):
                            await self._apply(buf, initial, rid)
                            buf = ""
                        if initial and time.time() - t_open > 3:
                            initial = False
                            log.info("broadcast %d: initial load done (%d games)", self.idx,
                                     sum(1 for g in self.t.games.values() if g.bidx == self.idx and g.round_id == rid))
                            await self.sync_think_times(rid)
        finally:
            checker.cancel()
            if read is not None:
                read.cancel()
                # a read that ended with the connection: its error is the dropped stream itself
                read.add_done_callback(lambda f: f.cancelled() or f.exception())

    async def _flush(self, buf, initial):
        if buf.strip():
            await self._apply(buf, initial, self.round_id)

    async def _apply(self, text, initial, rid):
        text = text.strip()
        if not text:
            return
        try:
            res = self.t.upsert(self.idx, self.bcfg, text, self.round_n.get(rid, 1), rid)
        except Exception:
            log.exception("bad PGN game")
            return
        if res is None:
            return
        g, frm, changed = res
        if not changed:
            # unchanged (e.g. saved before a restart): queue only what it still lacks
            if initial:
                await self.analyser.game_changed(g)
            return
        await self.publish("game", game_event(g, frm))
        # the current position of an ongoing game is a live job; earlier positions without analysis are queued too
        await self.analyser.game_changed(g, live=g.result == "*" and not initial)

    async def _watch_round(self, rid):
        """Completes when the broadcast's current round is no longer rid."""
        while True:
            await asyncio.sleep(60)
            try:
                new_rid, rname, status = await self.pick_round()
            except Exception as e:
                log.debug("round check failed: %s", e)
                continue
            if status and status != self.info.get("status"):
                self.info["status"] = status
                await self.publish("broadcast", self.info)
            if new_rid and new_rid != rid:
                return
            await self.load_rounds()  # rounds that could not be read before
            await self.sync_think_times(rid)

    async def sync_think_times(self, rid):
        """Set when each ongoing game's last move was made, from the round's JSON (thinkTime = seconds the
        player to move has been thinking). Needed after a (re)start: games loaded in bulk have no arrival time,
        so their clocks would not run until the next move. Live arrivals (stream) stay authoritative unless
        they disagree by more than 15 s."""
        try:
            data = await self._get_json(f"{self.base}/api/broadcast/-/-/{rid}")
        except Exception as e:
            log.debug("broadcast %d: round JSON failed: %s", self.idx, e)
            return
        now = time.time()
        by_id = {g.lichess_id: g for g in self.t.games.values() if g.bidx == self.idx and g.round_id == rid}
        for jg in data.get("games", []):
            g = by_id.get(jg.get("id"))
            tt = jg.get("thinkTime")
            if g is None or tt is None or g.result != "*" or jg.get("status", "*") != "*":
                continue
            if (jg.get("fen") or "").split(" ")[0] != g.fens[-1].split(" ")[0]:
                continue  # JSON and stream are at different moves: wait for them to agree
            at = now - float(tt)
            if g.move_at is None or abs(g.move_at - at) > 15:
                g.move_at = at
                await self.publish("game", game_event(g, len(g.moves)))


def split_games(text):
    """A PGN file of several games -> the text of each (a game starts with a tag line after an empty line)."""
    return [p.strip() for p in re.split(r"\n\s*\n(?=\[)", text.strip()) if p.strip()]


def game_event(g, frm):
    """Game meta plus the moves (and FENs after them) from index frm on; the client splices them in."""
    d = g.meta()
    d["from"] = frm
    d["moves"] = [{"uci": u, "san": s, "clk": c} for u, s, c in zip(g.moves[frm:], g.sans[frm:], g.clocks[frm:])]
    d["fens"] = g.fens[frm + 1:]
    return d
