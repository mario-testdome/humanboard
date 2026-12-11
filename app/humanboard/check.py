"""Checks of the settings and the server, in plain words: python -m humanboard --check (also run by the setup
wizard). Every problem comes with what to do about it."""
import json
import os
import urllib.error
import urllib.request

from . import constants as C


def engines(cfg):
    """Problems with the engine paths (empty list = fine)."""
    out = []
    for name, path in (("Toby", cfg["toby"]["path"]), ("Stockfish", cfg["toby"]["stockfish"])):
        if not os.path.isfile(path):
            out.append(f"{name} was not found at {path}. With Docker it is downloaded on the first "
                       "start; else install it with sudo python3 tools/get_toby.py [--package full]. Stockfish comes "
                       "in the same package.")
        elif not os.access(path, os.X_OK):
            out.append(f"{name} at {path} cannot be started (not executable): chmod +x {path}")
    return out


def _get(cfg, path):
    req = urllib.request.Request(C.LICHESS + path, headers={"User-Agent": C.USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def broadcast(cfg, b):
    """(ok, text) for one configured broadcast: its name and current round on Lichess."""
    groups = ", ".join(b.get("groups") or {}) or b.get("group") or "?"
    try:
        bid = b.get("broadcast_id")
        if not bid and b.get("round_id"):  # link of a round: its broadcast (Lichess calls it "tour")
            bid = _get(cfg, f"/api/broadcast/-/-/{b['round_id']}")["tour"]["id"]
        data = _get(cfg, f"/api/broadcast/{bid}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, f"Group {groups}: Lichess does not know this broadcast. Check its link under [broadcasts]."
        return False, f"Group {groups}: Lichess answered {e.code}; try again in a minute."
    except (urllib.error.URLError, OSError) as e:
        return False, f"Group {groups}: Lichess cannot be reached ({e}). Check the server's internet connection."
    rounds = data.get("rounds") or []
    live = next((r for r in reversed(rounds) if r.get("ongoing")), None)
    state = f"round {live.get('name')} is live" if live else f"{len(rounds)} round(s), none live now"
    return True, f"Group {groups}: {data.get('tour', {}).get('name', '?')} ({state})"


def demo(cfg):
    """(ok, text) for the demo: its games and whether their analysis was computed in advance."""
    from .demo import load, pack_path
    try:
        games, pack = load(cfg)
    except Exception as e:
        return False, f"Demo: the games cannot be read ({e}). Check games under [demo]."
    if not games:
        return False, f"Demo: no games in {cfg['demo']['games']}."
    if pack is None:
        return True, (f"Demo: {len(games)} games; no analysis pack ({pack_path(cfg['demo']['games']).name}), so this "
                      "server analyses them itself (slow on a small server)")
    n = sum(len(g.get("analysis") or {}) for g in pack["games"])
    return True, f"Demo: {len(games)} games, {n} positions analysed in advance"


def ai_coach(cfg):
    llm = cfg["llm"]
    if not llm.get("enabled"):
        return True, "AI coach: off"
    from .coach import read_secret
    name = "AZURE_OPENAI_API_KEY" if ".azure.com" in llm["url"] else "OPENAI_API_KEY"
    if not read_secret(name):
        return False, (f"AI coach: on, but there is no API key ({name} in app/secrets.env). Run the setup wizard "
                       "again, or turn the AI coach off; without a key the AI coach tab says it is not available.")
    return True, f"AI coach: on ({llm['model']}, at most ${llm['daily_cap_usd']:g} a day)"


def run(cfg):
    """Print every check; returns True when nothing needs fixing."""
    ok = True
    print(f"Settings: {cfg['_path']}")
    print(f"Page: {cfg['event']['title']}, languages {', '.join(cfg['_langs'])} "
          f"(default: {'browser' if cfg['event']['language'] == 'auto' else cfg['event']['language']})")
    probs = engines(cfg)
    for p in probs:
        print("PROBLEM  " + p)
    if not probs:
        print("OK       Toby and Stockfish found")
    ok &= not probs
    if cfg["demo"]["enabled"]:
        good, text = demo(cfg)
        print(("OK       " if good else "PROBLEM  ") + text)
        ok &= good
    else:
        for b in cfg["broadcasts"]:
            good, text = broadcast(cfg, b)
            print(("OK       " if good else "PROBLEM  ") + text)
            ok &= good
    good, text = ai_coach(cfg)
    print(("OK       " if good else "PROBLEM  ") + text)
    ok &= good
    d = cfg["_derived"]
    gpu = f" ({d['gpu']['name']})" if d.get("gpu") else ""
    print(f"Server: {d['cores']} vCPUs, Toby {'Full on the GPU' if d['device'] == 'gpu' else 'Light on the CPU'}{gpu} -> "
          f"{d['toby_processes']} Toby processes, {d['stockfish_pool']} Stockfish for the AI coach")
    if (d.get("gpu") or {}).get("memory_limited"):
        print(f"WARNING  Only {d['gpu']['free_mb']} MB of the GPU's memory is free, so fewer Toby processes start. "
              "Close programs that use the GPU (games, video, a Toby left from a crashed run) before the round.")
    return ok
