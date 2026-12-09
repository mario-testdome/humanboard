"""Configuration: the organizer's settings.toml merged with the defaults, plus process
counts derived from the core count.

settings.toml has a few plain sections ([tournament], [broadcasts], [players], [website], [ai_coach]) that map onto
the internal configuration below; [advanced] takes any internal key with the same nesting (e.g. [advanced.stockfish]
nodes = 1000000)."""
import json
import math
import os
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
    "lichess": {"base_url": "https://lichess.org", "user_agent": "humanboard/0.2"},
    "time_control": {"base": 5400, "increment": 30},
    "cores": None,  # vCPUs; None = detect (hardware.py splits them between Stockfish and Toby)
    # multipv: lines searched (moves almost as good as the best one are shown too); nodes for all lines together
    # (about 1M per line). Searches are limited by nodes (one thread, empty hash), so a position always gets the
    # same result; movetime_ms is only a safety cap for an overloaded machine
    "stockfish": {"path": "/opt/toby/Toby/stockfish/stockfish", "nodes": 3000000, "movetime_ms": 10000,
                  # instances: None = from the machine (hardware.plan)
                  "hash_mb": 64, "instances": None, "multipv": 3,
                  # a checked move that is not among those lines gets a search of its own with this many nodes
                  # (features.check_set)
                  "check_nodes": 1000000,
                  # the threat search for the AI coach: the position with the side to move passing (null move)
                  "threat_nodes": 300000,
                  # the facts the AI coach and the arrows' engine lines need besides the search (the checks, the
                  # threat, the refutation): eager = for every live position, lazy = only when a position's AI text
                  # or arrow explanation is asked for; auto = eager with a GPU, lazy on a CPU only (hardware.py)
                  "facts": "auto"},
    # path: "auto" = the package (full / light / auto: Full with an NVIDIA GPU, else Light) where hardware.TOBY_PATHS
    # finds it (Toby Full can use an NVIDIA GPU, Toby Light only the CPU); device: auto / cpu / gpu; processes,
    # threads: None = from the machine (hardware.plan); calibrate: measure this machine's speeds at start (1-2 min)
    # to size the workers and the timers
    "toby": {"path": "auto", "package": "auto", "device": "auto", "processes": None, "threads": None, "timeout_s": 30,
             "calibrate": True,
             "stronger_gap": 200,  # the AI coach (on request) compares with a player rated this much higher (0 = off)
             # recalculate the current position when the player to move has used this much clock since the last
             # calculation: at least reclock_min_s seconds and reclock_share of the clock they had then
             "reclock_min_s": 120, "reclock_share": 0.10},
    # unrated players: a fixed rating (NZC 2026 Open E: unrated players scored like ~1370 against rated ones),
    # optionally per group, e.g. {"A": 1900}
    "rating": {"unrated": 1400, "unrated_by_group": {}},
    "features": {
        # marks of moves (arrows and played moves) from Toby's practical values (features.grade): ?! ? ?? for a move
        # giving away at least these shares of the expected score against the best option B; ! and !! for a move
        # within marks[0] of B that scores at least praise[0] / praise[1] more than the position's average (players
        # of this rating), from half-move praise_min_ply on
        "marks": [0.05, 0.10, 0.15], "praise": [0.05, 0.10], "praise_min_ply": 12,
        # arrows: the likeliest moves with p >= arrow_min_p, at most this many (plus ! and !! moves)
        "arrows": 3, "arrow_min_p": 0.02,
        # engine moves shown besides the best: within this much win% of it (Lichess curve), at most this many
        "engine_close_wp": 0.03, "engine_max": 3,
        "minefield_glow": 0.25, "max_moves_sent": 8},
    "backfill": True,
    # The time budget from a move to everything on the viewer's screen (Toby's first answer, the engine, the marks,
    # an AI text asked for at once): total_s at the 90th percentile, margin_s of it for the stream. The marks must be
    # out by marks_s = total_s - ai_p90_s - margin_s (AI coach latency measured on the 664 demo texts, 8. 12. 2026:
    # median 2.9 s, p90 5.1 s), so Toby's deepened answer is awaited for deep_wait_s = marks_s - p90 of the first
    # answer (clamped to deep_wait_min_s..deep_wait_max_s), and when live positions wait in the queue longer than
    # backlog_s = marks_s - p90 of the first answer - p90 of the deepening, Toby answers with its first block only
    # until the queue is short again. The p90s are measured at start (hardware.calibrate; numbers below: this
    # machine, Ryzen 9 5950X + RTX 4060, 9. 12. 2026, 4 Toby processes: first answer p90 0.6 s, deepening p90 1.8 s
    # more -> marks_s 4.4, deep_wait_s 3.8, backlog_s 2.0). Values set here win over the measured ones.
    "timing": {"total_s": 10.0, "ai_p90_s": 5.1, "margin_s": 0.5, "deep_wait_s": None, "backlog_s": None,
               "deep_wait_min_s": 0.5, "deep_wait_max_s": 5.0, "first_p90_s": 0.6, "deep_p90_s": 1.8},
    "llm": {"enabled": False, "model": "gpt-6.2-sol", "url": "https://api.openai.com/v1/chat/completions",
            "daily_cap_usd": 20, "explain_daily_cap_usd": 5, "usd_per_m_input": 2.0, "usd_per_m_output": 10.0,
            "workers": 6, "timeout_s": 20, "reasoning_effort": "medium", "max_tokens": 1500, "auto": False},
    "log_dir": None,
    # demo mode (humanboard/demo.py): finished games replayed in a loop instead of Lichess broadcasts. games: the
    # PGN (relative to the settings file), its analysis in <name>.pack.json.gz beside it; label: shown as the round;
    # a move every (time really taken x speed) seconds, between min_s and max_s; a finished game restarts after final_s.
    # The pack's results are shown after delays like a live server's (seconds, random in [min, max]): Stockfish
    # sf_delay after the move, Toby toby_delay after Stockfish, an AI coach text ai_delay after it is asked for
    "demo": {"enabled": False, "games": "demo/nzc2026.pgn", "label": "Demo · New Zagreb Classic 2026",
             "speed": 0.1, "min_s": 3, "max_s": 40, "final_s": 300, "stagger": True,
             "sf_delay": [1, 2], "toby_delay": [2, 5], "ai_delay": [2, 4]},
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
    "advanced": None,  # internal keys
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
        srv.update(domain=d, trust_proxy=True)  # with a domain the wizard puts Caddy in front
    if w.get("embedded_in") not in (None, ""):
        e = w["embedded_in"]
        srv["embedded_in"] = [s.strip() for s in (e.split(",") if isinstance(e, str) else e) if s.strip()]
    if "port" in w:
        srv["port"] = int(w["port"])
    if srv:
        cfg["server"] = srv
    llm = {}
    if "enabled" in ai:
        llm["enabled"] = _onoff(ai["enabled"], "[ai_coach] enabled")
    if ai.get("service") not in (None, ""):
        llm["url"] = str(ai["service"]).strip()
    if ai.get("model") not in (None, ""):
        llm["model"] = str(ai["model"]).strip()
    if "daily_limit_usd" in ai:
        total = float(ai["daily_limit_usd"])
        llm["daily_cap_usd"] = llm["explain_daily_cap_usd"] = round(total / 2, 2)  # coach texts / tapped moves
    if llm:
        cfg["llm"] = llm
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
    adv = doc.get("advanced", {})
    for k in adv:
        if k not in DEFAULTS:
            raise SettingsError(f'Unknown setting "{k}" in [advanced]. Possible: {", ".join(sorted(DEFAULTS))}.')
    return _merge(cfg, adv)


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


physical_cores = hardware.physical_cores  # kept for older imports


def languages():
    """Interface languages: web/i18n/<code>.json, each with "_name" (shown) and "_llm" (language of the AI texts)."""
    names, llm = {}, {}
    for f in sorted((WEB / "i18n").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        names[f.stem] = d.get("_name", f.stem)
        llm[f.stem] = d.get("_llm", d.get("_name", f.stem))
    return names, llm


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
    if cfg["toby"]["path"] in (None, "", "auto"):
        cfg["toby"]["path"] = hardware.find_toby(cfg["toby"]["package"], cfg["toby"]["device"])
    try:
        cfg["_derived"] = hardware.plan(cfg)
    except ValueError as e:
        raise SettingsError(str(e))
    cfg["_derived"].update(hardware.timers(cfg))
    cfg["_path"] = str(Path(path).resolve())
    names, llm = languages()
    ev = cfg["event"]
    offered = [c for c in ev["languages"] if c in names] or list(names)
    unknown = [c for c in ev["languages"] if c not in names]
    if unknown:
        raise SettingsError(f'Unknown language "{unknown[0]}" in [website] languages. Available: {", ".join(names)}.')
    if ev["language"] != "auto" and ev["language"] not in offered:
        raise SettingsError(f'[website] language should be "auto" or one of {", ".join(offered)}, '
                            f'not "{ev["language"]}".')
    cfg["_langs"] = {c: names[c] for c in offered}
    cfg["_llm_lang"] = llm
    return cfg
