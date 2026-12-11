"""Configuration: the organizer's settings.toml merged with the defaults, plus the machine plan (hardware.py).

settings.toml has plain sections ([tournament], [broadcasts], [players], [website], [ai_coach], [demo]) that map onto
the configuration below. Everything an organizer never changes is in constants.py."""
import json
import re
import tomllib
from pathlib import Path

from . import hardware

WEB = Path(__file__).resolve().parent.parent / "web"

DEFAULTS = {
    "broadcasts": [],
    # the event: names on the page and in the AI coach's instructions, group label, accent colour, source link
    "event": {"name": "the tournament", "kind": "an open tournament", "title": "HumanBoard", "short": "HB",
              "audience": "Many are casual players and parents following their children's games",
              "group_label": "Group {group}", "accent": "#930a02", "source_url": "",
              # interface: default language ("auto" = the viewer's browser language) and the languages offered
              # (empty = every file in web/i18n)
              "language": "auto", "languages": []},
    # trust_proxy: behind our own proxy; domain / embedded_in: used by the setup wizard for HTTPS and embedding
    "server": {"host": "127.0.0.1", "port": 8080, "trust_proxy": False, "domain": "", "embedded_in": []},
    "time_control": {"base": 5400, "increment": 30},
    # unrated players: a fixed rating (NZC 2026 Open E: unrated players scored like ~1370 against rated ones)
    "rating": {"unrated": 1400},
    # the AI coach (an OpenAI-compatible service: Responses API, Chat Completions or Azure OpenAI v1)
    "ai_coach": {"enabled": False, "model": "gpt-6.2-sol",
            "url": "https://api.openai.com/v1/chat/completions", "daily_cap_usd": 10},
    "log_dir": None,
    # demo mode (humanboard/demo.py): finished games replayed in a loop instead of Lichess broadcasts. games: the
    # PGN (relative to the settings file), its analysis in a pack beside it (demo.pack_path); label: shown as the
    # round; speed: a move every (time really taken x speed) seconds
    "demo": {"enabled": False, "games": "demo/nzc2026.pgn", "label": "Demo · New Zagreb Classic 2026", "speed": 0.1},
}

DEFAULT_SETTINGS = "settings.toml"


class SettingsError(Exception):
    """A problem in the organizer's settings, with a message meant for them (no traceback)."""


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _merge(base[k], v)
        elif not k.startswith("_"):
            out[k] = v
    return out


# ---- settings.toml ---------------------------------------------------------------------------------------------

_ID = re.compile(r"^[A-Za-z0-9]{8}$")


def parse_link(text):
    """A Lichess broadcast link (or bare id) -> {"broadcast_id": id}, or {"round_id": id} for the link of a round
    or a game (its broadcast is looked up when the program starts). Accepted: lichess.org/broadcast/<name>/<broadcast
    id>, lichess.org/broadcast/<name>/<round name>/<round id>[/<game id>], or a broadcast id alone."""
    s = (text or "").strip().split("#")[0].split("?")[0].rstrip("/")
    if _ID.match(s):
        return {"broadcast_id": s}
    m = re.search(r"lichess\.org/broadcast/(.+)$", s)
    if m:
        parts = [p for p in m.group(1).split("/") if p]
        if len(parts) == 2 and _ID.match(parts[1]):
            return {"broadcast_id": parts[1]}
        if len(parts) in (3, 4) and _ID.match(parts[2]):
            return {"round_id": parts[2]}
    raise SettingsError(f'"{text}" is not a Lichess broadcast link. Open the broadcast on lichess.org and copy '
                        "the address from the browser (it looks like https://lichess.org/broadcast/<name>/<code>).")


def _onoff(v, where):
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("on", "yes", "true", "1"):
        return True
    if s in ("off", "no", "false", "0", ""):
        return False
    raise SettingsError(f'{where} should be "on" or "off", not "{v}".')


def parse_time_control(v):
    """"90+30" (minutes + seconds per move), "5400+30" (seconds) or "90" -> {"base": s, "increment": s}."""
    m = re.match(r"^\s*(\d+)\s*(?:\+\s*(\d+))?\s*$", str(v))
    if not m:
        raise SettingsError(f'time_control should look like "90+30" (minutes + seconds per move), not "{v}".')
    base = int(m.group(1))
    return {"base": base * 60 if base < 1000 else base, "increment": int(m.group(2) or 0)}


def _broadcasts(table):
    """[broadcasts]: group = "link" or "link boards 1-10". The same link with board ranges for several groups is
    one broadcast holding several groups."""
    if not isinstance(table, dict) or not table:
        raise SettingsError("[broadcasts] is empty: add one line per group, for example "
                            'A = "https://lichess.org/broadcast/<name>/<code>".')
    by_link, order = {}, []
    for group, value in table.items():
        if not isinstance(value, str):
            raise SettingsError(f'[broadcasts] {group}: put the link in quotes, e.g. {group} = "https://lichess.org/...".')
        m = re.match(r"^(.*?)\s+boards?\s+(\d+)\s*-\s*(\d+)\s*$", value.strip(), re.I)
        link, rng = (m.group(1), (int(m.group(2)), int(m.group(3)))) if m else (value, None)
        ref = parse_link(link)
        ident = tuple(sorted(ref.items()))
        if ident not in by_link:
            by_link[ident] = {"ref": ref, "groups": {}}
            order.append(ident)
        by_link[ident]["groups"][str(group)] = rng
    out = []
    for ident in order:
        ref, groups = by_link[ident]["ref"], by_link[ident]["groups"]
        if len(groups) == 1:
            (g, rng), = groups.items()
            b = dict(ref, group=g)
            if rng:
                b["groups"] = {g: list(rng)}
        else:
            missing = [g for g, r in groups.items() if r is None]
            if missing:
                raise SettingsError(f"Groups {', '.join(groups)} use the same broadcast link: add the boards of each "
                                    f'group, e.g. {missing[0]} = "<link> boards 1-10".')
            b = dict(ref, groups={g: list(r) for g, r in groups.items()})
        out.append(b)
    return out


SECTIONS = {
    "tournament": {"name", "title", "short", "colour", "color", "group_label", "kind"},
    "broadcasts": None,  # any group name
    "players": {"unrated_rating", "time_control"},
    "website": {"language", "languages", "domain", "embedded_in", "source_code", "port"},
    "ai_coach": {"enabled", "service", "model", "daily_limit_usd", "audience"},
    "demo": {"enabled", "games", "label", "speed"},
}


def from_settings(doc):
    """Parsed settings.toml -> overrides of DEFAULTS."""
    for sec, val in doc.items():
        if sec not in SECTIONS:
            raise SettingsError(f'Unknown section [{sec}]. The sections are: '
                                + ", ".join(f"[{s}]" for s in SECTIONS) + ".")
        allowed = SECTIONS[sec]
        if allowed is not None:
            if not isinstance(val, dict):
                raise SettingsError(f"[{sec}] should be a section header on a line of its own.")
            for k in val:
                if k not in allowed:
                    raise SettingsError(f'Unknown setting "{k}" in [{sec}]. Possible: {", ".join(sorted(allowed))}.')
    t, p = doc.get("tournament", {}), doc.get("players", {})
    w, ai = doc.get("website", {}), doc.get("ai_coach", {})
    ev, cfg = {}, {}
    for src, dst in (("name", "name"), ("title", "title"), ("short", "short"), ("group_label", "group_label"),
                     ("kind", "kind")):
        if t.get(src) not in (None, ""):
            ev[dst] = str(t[src])
    if ev.get("name") and "title" not in ev:
        ev["title"] = ev["name"]
    colour = t.get("colour", t.get("color"))
    if colour not in (None, ""):
        if not re.match(r"^#[0-9A-Fa-f]{6}$", str(colour)):
            raise SettingsError(f'colour should look like "#930a02" (a hex colour code), not "{colour}".')
        ev["accent"] = colour
    if ev.get("group_label") and "{group}" not in ev["group_label"]:
        ev["group_label"] = ev["group_label"].rstrip() + " {group}"
    if w.get("language") not in (None, ""):
        ev["language"] = str(w["language"]).strip().lower()
    if w.get("languages") not in (None, ""):
        langs = w["languages"]
        ev["languages"] = [s.strip().lower() for s in (langs.split(",") if isinstance(langs, str) else langs) if s.strip()]
    if w.get("source_code") not in (None, ""):
        ev["source_url"] = str(w["source_code"])
    if ai.get("audience") not in (None, ""):
        ev["audience"] = str(ai["audience"])
    cfg["event"] = ev
    if "broadcasts" in doc:
        cfg["broadcasts"] = _broadcasts(doc["broadcasts"])
    if "unrated_rating" in p:
        try:
            cfg["rating"] = {"unrated": int(p["unrated_rating"])}
        except (TypeError, ValueError):
            raise SettingsError(f'unrated_rating should be a number such as 1400, not "{p["unrated_rating"]}".')
    if "time_control" in p:
        cfg["time_control"] = parse_time_control(p["time_control"])
    srv = {}
    if w.get("domain") not in (None, ""):
        d = re.sub(r"^https?://", "", str(w["domain"]).strip()).strip("/")
        srv.update(domain=d, trust_proxy=True)  # with a domain Caddy is in front (deploy/docker-server.sh)
    if w.get("embedded_in") not in (None, ""):
        e = w["embedded_in"]
        srv["embedded_in"] = [s.strip() for s in (e.split(",") if isinstance(e, str) else e) if s.strip()]
    if "port" in w:
        srv["port"] = int(w["port"])
    if srv:
        cfg["server"] = srv
    coach = {}
    if "enabled" in ai:
        coach["enabled"] = _onoff(ai["enabled"], "[ai_coach] enabled")
    if ai.get("service") not in (None, ""):
        coach["url"] = str(ai["service"]).strip()
    if ai.get("model") not in (None, ""):
        coach["model"] = str(ai["model"]).strip()
    if "daily_limit_usd" in ai:
        total = float(ai["daily_limit_usd"])
        coach["daily_cap_usd"] = total
    if coach:
        cfg["ai_coach"] = coach
    dm, demo = doc.get("demo", {}), {}
    if "enabled" in dm:
        demo["enabled"] = _onoff(dm["enabled"], "[demo] enabled")
    for k in ("games", "label"):
        if dm.get(k) not in (None, ""):
            demo[k] = str(dm[k])
    if "speed" in dm:
        try:
            demo["speed"] = float(dm["speed"])
        except (TypeError, ValueError):
            raise SettingsError(f'[demo] speed should be a number such as 0.1, not "{dm["speed"]}".')
    if demo:
        cfg["demo"] = demo
    return cfg


def read_file(path):
    """settings.toml -> overrides of DEFAULTS."""
    p = Path(path)
    if not p.exists():
        raise SettingsError(f"Settings file {p} not found. Run the setup wizard (bash setup.sh) or copy "
                            "settings.example.toml to settings.toml.")
    text = p.read_text(encoding="utf-8-sig")
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{p.name}: {e}. Check quotes around text and that each setting is on its own line.")
    return from_settings(doc)


def languages():
    """Interface languages: web/i18n/<code>.json, each with "_name" (shown) and "_ai_language" (language of the AI texts)."""
    names, ai_lang = {}, {}
    for f in sorted((WEB / "i18n").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        names[f.stem] = d.get("_name", f.stem)
        ai_lang[f.stem] = d.get("_ai_language", d.get("_name", f.stem))
    return names, ai_lang


def load(path: str, need_source=True) -> dict:
    """need_source: the settings must give games to show (broadcasts, or the demo); off for building a demo pack."""
    raw = read_file(path)
    cfg = _merge(DEFAULTS, raw)
    demo = cfg["demo"]
    demo["games"] = str((Path(path).resolve().parent / demo["games"]).resolve())
    if demo["enabled"]:
        if need_source and not Path(demo["games"]).exists():
            raise SettingsError(f"Demo mode is on, but the demo games are missing ({demo['games']}). Check games "
                                "under [demo], or turn the demo off.")

    elif need_source and not cfg["broadcasts"]:
        raise SettingsError("No Lichess broadcast is set: add the links under [broadcasts] "
                            '(or turn on the demo: [demo] enabled = "on").')
    path_t, dev = hardware.find_toby()
    cfg["toby"] = {"path": path_t, "stockfish": hardware.stockfish_path(path_t)}
    cfg["_derived"] = hardware.plan(dev)
    cfg["_path"] = str(Path(path).resolve())
    names, ai_lang = languages()
    ev = cfg["event"]
    offered = [c for c in ev["languages"] if c in names] or list(names)
    unknown = [c for c in ev["languages"] if c not in names]
    if unknown:
        raise SettingsError(f'Unknown language "{unknown[0]}" in [website] languages. Available: {", ".join(names)}.')
    if ev["language"] != "auto" and ev["language"] not in offered:
        raise SettingsError(f'[website] language should be "auto" or one of {", ".join(offered)}, '
                            f'not "{ev["language"]}".')
    cfg["_langs"] = {c: names[c] for c in offered}
    cfg["_ai_language"] = ai_lang
    return cfg
