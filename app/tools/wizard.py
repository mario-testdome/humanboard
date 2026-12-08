"""HumanBoard setup wizard: asks a few questions, writes settings.toml and secrets.env, and (as root on a server)
installs Toby and the Python environment, sets up HTTPS with Caddy and the system service, checks everything and
prints the code to embed the page. Started by setup.sh in the repository; run it again to change the settings.

    sudo bash setup.sh                  full setup of this server
    bash setup.sh --settings-only       only the questions and the two files (any computer, no root needed)
    python3 app/tools/wizard.py --example > app/settings.example.toml     (regenerates the example file)

Standard library only: it runs before the app's Python environment exists."""
import argparse
import datetime
import getpass
import glob
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
REPO = APP.parent
sys.path.insert(0, str(APP))
from humanboard import config as C  # noqa: E402  (standard library only)

SETTINGS = APP / C.DEFAULT_SETTINGS
SECRETS = APP / "secrets.env"
SERVICE_USER = "humanboard"
MARK = "# Written by the HumanBoard setup wizard (bash setup.sh); run it again to change this file."


# ---- questions ---------------------------------------------------------------------------------------------------

def say(text=""):
    print(text, flush=True)


def ask(question, default="", check=None):
    """One answer; Enter keeps the default. check(answer) returns an error text or None."""
    while True:
        hint = f" [{default}]" if default not in ("", None) else ""
        try:
            a = input(f"{question}{hint}: ").strip()
        except EOFError:
            sys.exit("\nNo more answers (input ended); nothing was saved.")
        a = a or str(default or "")
        err = check(a) if check else None
        if not err:
            return a
        say(f"  ! {err}")


def yes(question, default=True):
    a = ask(question + (" (Y/n)" if default else " (y/N)"), "").lower()
    return default if not a else a.startswith(("y", "d"))  # d = da


def choose(question, options, default=1):
    say(question)
    for i, o in enumerate(options, 1):
        say(f"  {i}) {o}")
    a = ask("Number", default, lambda x: None if x.isdigit() and 1 <= int(x) <= len(options) else
            f"Type a number from 1 to {len(options)}.")
    return int(a)


def lichess_name(link, ua):
    """Name of the broadcast behind a link, or an error text starting with '!'."""
    try:
        ref = C.parse_link(link)
    except C.SettingsError as e:
        return "! " + str(e)

    def get(path):
        req = urllib.request.Request("https://lichess.org" + path, headers={"User-Agent": ua, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    try:
        bid = ref.get("broadcast_id") or get(f"/api/broadcast/-/-/{ref['round_id']}")["tour"]["id"]  # "tour" = broadcast
        return get(f"/api/broadcast/{bid}").get("tour", {}).get("name") or "?"
    except urllib.error.HTTPError as e:
        return "! Lichess does not know this broadcast." if e.code == 404 else f"! Lichess answered {e.code}."
    except (urllib.error.URLError, OSError) as e:
        return f"! Lichess cannot be reached ({e})."


def link_ok(ua):
    def check(a):
        if not a:
            return "Paste the link of the broadcast."
        name = lichess_name(a, ua)
        if name.startswith("!"):
            say("  " + name)
            return None if yes("  Use this link anyway?", False) else "Paste another link."
        say(f"  Found: {name}")
        return None
    return check


def current():
    """Answers from the existing settings.toml (raw values as the organizer wrote them), or {}."""
    if not SETTINGS.exists():
        return {}
    import tomllib
    try:
        return tomllib.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as e:
        say(f"The current {SETTINGS.name} cannot be read ({e}); starting from the defaults.")
        return {}


def advanced_block():
    """The [advanced] part of the existing settings.toml, kept as written."""
    if not SETTINGS.exists():
        return ""
    lines = SETTINGS.read_text(encoding="utf-8-sig").splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^\s*\[advanced", line):
            return "\n".join(lines[i:]).rstrip() + "\n"
    return ""


def initials(name):
    words = [w for w in re.findall(r"[A-Za-zČĆŽŠĐčćžšđ0-9]+", name) if w.lower() not in ("the", "of", "and") and not w.isdigit()]
    return "".join(w[0] for w in words)[:4].upper() or "HB"


def questions(cur, ua):
    t, b, p = cur.get("tournament", {}), cur.get("broadcasts", {}), cur.get("players", {})
    w, ai, dm = cur.get("website", {}), cur.get("ai_coach", {}), cur.get("demo", {})
    v = {}
    was_demo = C._onoff(dm.get("enabled", "off"), "enabled")
    n = choose("What should this server show?", [
        "a tournament: live games from Lichess broadcasts",
        "the demo: games of New Zagreb Classic 2026 replayed in a loop, with their analysis ready (no broadcast "
        "needed, runs on the smallest server)"], 2 if was_demo else 1)
    v["demo"] = n == 2
    if v["demo"]:
        v.update(DEMO)
        v["title"] = ask("Title at the top of the page", t.get("title", DEMO["title"]) if was_demo else DEMO["title"])
    else:
        questions_tournament(v, t, b, p, ua)
    questions_website(v, w)
    questions_ai(v, ai)
    return v


# settings of the demo (its games are New Zagreb Classic 2026, groups Open A-D)
DEMO = {"name": "New Zagreb Classic 2026", "title": "HumanBoard demo", "short": "HB", "colour": "#930a02",
        "group_label": "Open {group}", "broadcasts": {}, "unrated_rating": 1400, "time_control": "90+30"}


def questions_tournament(v, t, b, p, ua):
    say("\n== Tournament ==")
    v["name"] = ask("Full name of the tournament (for the AI coach), e.g. New Zagreb Classic 2027",
                    t.get("name", ""), lambda a: None if a else "Type the name.")
    v["title"] = ask("Title at the top of the page", t.get("title", v["name"] + " Live"))
    v["short"] = ask("Short name for the logo, 2–4 letters", t.get("short", initials(v["name"])),
                     lambda a: None if 1 <= len(a) <= 6 else "Use 1 to 6 characters.")
    v["colour"] = ask("Main colour of the page, as a hex code such as #930a02", t.get("colour", "#930a02"),
                      lambda a: None if re.match(r"^#[0-9A-Fa-f]{6}$", a) else "Use # and six digits/letters, e.g. #930a02.")
    word = re.sub(r"\s*\{group\}\s*", "", t.get("group_label", "Group {group}")) or "Group"
    word = ask('What are the groups called? (e.g. "Open" gives "Open A")', word)
    v["group_label"] = f"{word} {{group}}"

    say("\n== Lichess broadcasts ==")
    say("Open each broadcast on lichess.org and copy the address from the browser.")
    groups = {}
    if b and yes("Keep the current broadcasts (" + ", ".join(f"{g}" for g in b) + ")?"):
        groups = dict(b)
    else:
        mode = choose("How are the games broadcast?", ["one Lichess broadcast per group",
                                                       "one Lichess broadcast for all groups (split by board numbers)"])
        if mode == 1:
            while True:
                g = ask("Group (e.g. A; Enter when done)" if groups else "Group (e.g. A)", "")
                if not g:
                    if groups:
                        break
                    continue
                groups[g] = ask(f"Link of group {g}", "", link_ok(ua))
        else:
            link = ask("Link of the broadcast", "", link_ok(ua))
            while True:
                g = ask("Group (e.g. A; Enter when done)" if groups else "Group (e.g. A)", "")
                if not g:
                    if groups:
                        break
                    continue
                r = ask(f"Boards of group {g}, e.g. 1-10", "",
                        lambda a: None if re.match(r"^\d+\s*-\s*\d+$", a) else "Write it as first-last, e.g. 1-10.")
                groups[g] = f"{link} boards {r.replace(' ', '')}"
    v["broadcasts"] = groups

    say("\n== Players and games ==")
    v["unrated_rating"] = int(ask("Rating the model uses for a player without a rating", p.get("unrated_rating", 1400),
                                  lambda a: None if a.isdigit() and 500 <= int(a) <= 3000 else "Type a rating such as 1400."))
    v["time_control"] = ask('Time control, minutes + seconds per move (used if a game does not say)',
                            p.get("time_control", "90+30"),
                            lambda a: None if re.match(r"^\d+(\+\d+)?$", a.replace(" ", "")) else 'Write it like "90+30".')


def questions_website(v, w):
    say("\n== Website ==")
    names, _ = C.languages()
    codes = list(names)
    cur_lang = w.get("language", "auto")
    opts = ["the viewer's browser language"] + [f"{names[c]} ({c})" for c in codes]
    dflt = 2 + codes.index(cur_lang) if cur_lang in codes else 1
    n = choose("Language the page opens in (viewers can switch)", opts, dflt)
    v["language"] = "auto" if n == 1 else codes[n - 2]
    v["domain"] = ask("Address of the broadcast page, e.g. live.newzgclassic.com (Enter: only on this computer)",
                      w.get("domain", ""))
    v["embedded_in"] = ""
    if v["domain"]:
        e = w.get("embedded_in", "")
        e = ", ".join(e) if isinstance(e, list) else e
        v["embedded_in"] = ask("Website that shows the page in an iframe, e.g. https://newzgclassic.com", e)
    v["source_code"] = ask("Address of your copy of the source code, if public (Enter: none)", w.get("source_code", ""))


def questions_ai(v, ai):
    say("\n== AI coach ==")
    say("Plain-language texts about the positions, written by an AI model (OpenAI or Azure OpenAI), paid per use.")
    on = C._onoff(ai.get("enabled", "off"), "enabled")
    v["ai"] = yes("Use the AI coach?", on)
    v["service"], v["model"], v["limit"], v["key"] = ai.get("service", ""), ai.get("model", "gpt-6.2-sol"), \
        ai.get("daily_limit_usd", 10), None
    v["audience"] = ai.get("audience", C.DEFAULTS["event"]["audience"])
    if v["ai"]:
        azure = ".azure.com" in v["service"]
        n = choose("AI service", ["OpenAI (api.openai.com)", "Azure OpenAI"], 2 if azure else 1)
        if n == 1:
            v["service"] = "https://api.openai.com/v1/chat/completions"
        else:
            base = ask("Azure endpoint address, e.g. https://NAME.openai.azure.com", v["service"] if azure else "",
                       lambda a: None if ".azure.com" in a else "The address ends in .azure.com.")
            v["service"] = base if "/openai/" in base else base.rstrip("/") + "/openai/v1/responses"
        v["model"] = ask("Model name (on Azure: the deployment name)", v["model"])
        v["limit"] = float(ask("Most it may spend per day, in USD", v["limit"],
                               lambda a: None if re.match(r"^\d+(\.\d+)?$", a) else "Type a number, e.g. 10."))
        name = "AZURE_OPENAI_API_KEY" if n == 2 else "OPENAI_API_KEY"
        have = bool(read_secrets().get(name))
        say("API key (typing is not shown)" + ("; Enter keeps the current key" if have else "") + ":")
        if sys.stdin.isatty():
            k = getpass.getpass("  key: ").strip()
        else:  # answers piped in (scripted setup)
            k = sys.stdin.readline().strip()
        v["key"] = (name, k) if k else None
        v["audience"] = ask("Who watches? (the AI coach writes for them)", v["audience"])


# ---- files -------------------------------------------------------------------------------------------------------

def q(s):
    return json.dumps(str(s), ensure_ascii=False)  # a TOML basic string


def render(v, advanced=""):
    """settings.toml text from the answers."""
    lines = [MARK, "# Lines starting with # are explanations. Text goes in quotes.", "",
             "[tournament]",
             "# Full name, used by the AI coach", f"name = {q(v['name'])}",
             "# Title at the top of the page", f"title = {q(v['title'])}",
             "# Short name in the logo (2-4 letters)", f"short = {q(v['short'])}",
             "# Main colour of the page (hex code)", f"colour = {q(v['colour'])}",
             "# How a group is shown; {group} becomes its name", f"group_label = {q(v['group_label'])}",
             "",
             *(["[demo]",
                "# \"on\": finished games replayed in a loop instead of Lichess broadcasts (games: the PGN, its analysis",
                "# in <name>.pack.json.gz beside it)", "enabled = \"on\"", f"games = {q(v.get('games') or 'demo/nzc2026.pgn')}",
                ""] if v.get("demo") else
               ["[broadcasts]",
                "# One line per group: group = \"link of its Lichess broadcast\". One broadcast for several groups:",
                "# give the same link to each group with its boards, e.g. A = \"https://lichess.org/broadcast/... boards 1-10\"",
                *[f"{g if re.match(r'^[A-Za-z0-9_-]+$', g) else q(g)} = {q(link)}" for g, link in v["broadcasts"].items()],
                "",
                "[players]",
                "# Rating the model uses for a player without a rating", f"unrated_rating = {v['unrated_rating']}",
                "# Time control (minutes + seconds per move), used when a game does not say",
                f"time_control = {q(v['time_control'])}",
                ""]),
             "[website]",
             "# Language the page opens in: \"auto\" (the viewer's browser) or a code such as \"en\" or \"hr\"",
             f"language = {q(v['language'])}",
             "# Address of the broadcast page (empty: only on this computer)", f"domain = {q(v['domain'])}",
             "# Website(s) that may show the page in an iframe, separated by commas", f"embedded_in = {q(v['embedded_in'])}",
             "# Address of your copy of the source code, if public", f"source_code = {q(v['source_code'])}",
             "",
             "[ai_coach]",
             "# \"on\" or \"off\"", f"enabled = {q('on' if v['ai'] else 'off')}",
             "# OpenAI or Azure OpenAI address; the API key is in secrets.env, not here", f"service = {q(v['service'])}",
             "# Model (on Azure: the deployment name)", f"model = {q(v['model'])}",
             "# Most it may spend per day, in USD", f"daily_limit_usd = {v['limit']:g}",
             "# Who watches: the AI coach writes for them", f"audience = {q(v['audience'])}",
             "",
             advanced.rstrip() if advanced else
             "# [advanced]\n# Technical settings with the same names as in docs/configuration.md, for example:\n"
             "# [advanced.stockfish]\n# nodes = 1000000"]
    return "\n".join(lines) + "\n"


def read_secrets():
    out = {}
    if SECRETS.exists():
        for line in SECRETS.read_text(encoding="utf-8").splitlines():
            k, _, val = line.partition("=")
            if k.strip() and not k.strip().startswith("#") and val.strip():
                out[k.strip()] = val.strip()
    return out


def write(path, text, mode=0o644, owner=None):
    tmp = path.with_suffix(path.suffix + ".new")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.chmod(tmp, mode)
    if owner:
        shutil.chown(tmp, owner, owner)
    tmp.replace(path)


def write_files(v, owner=None):
    text = render(v, advanced_block())
    C.from_settings(__import__("tomllib").loads(text))  # never write a file the program would refuse
    write(SETTINGS, text, 0o644, owner)
    say(f"Saved {SETTINGS}")
    if v.get("key"):
        sec = read_secrets()
        sec[v["key"][0]] = v["key"][1]
        body = "# API key(s) for the AI coach. Keep this file private; never share or commit it.\n" + \
               "".join(f"{k}={val}\n" for k, val in sec.items())
        write(SECRETS, body, 0o600, owner)
        say(f"Saved the API key in {SECRETS} (readable only by the program)")


# ---- server ------------------------------------------------------------------------------------------------------

def run(cmd, user=None, check=True):
    if user:
        cmd = ["runuser", "-u", user, "--"] + cmd
    say("$ " + " ".join(cmd))
    return subprocess.run(cmd, check=check, cwd=APP)  # in app/: python -m humanboard finds the package there


def has_systemd():
    return Path("/run/systemd/system").exists()


def ensure_user():
    try:
        pwd.getpwnam(SERVICE_USER)
    except KeyError:
        run(["useradd", "--system", "--home-dir", str(REPO), "--shell", "/usr/sbin/nologin", SERVICE_USER])
    run(["chown", "-R", f"{SERVICE_USER}:{SERVICE_USER}", str(REPO)])
    if subprocess.run(["runuser", "-u", SERVICE_USER, "--", "test", "-r", str(APP / "run.sh")]).returncode:
        sys.exit(f"The program's folder {REPO} is inside a private folder. Move it, e.g. sudo mv {REPO} /srv/humanboard,"
                 " and run setup.sh from there.")


def find_toby_zip():
    pats = ["~/Toby-linux*.zip", "~/Downloads/Toby-linux*.zip", "/root/Toby-linux*.zip", "/tmp/Toby-linux*.zip",
            str(REPO / "Toby-linux*.zip"), str(REPO.parent / "Toby-linux*.zip"), "./Toby-linux*.zip"]
    if os.environ.get("SUDO_USER"):
        pats.append(f"/home/{os.environ['SUDO_USER']}/Toby-linux*.zip")
    found = sorted({f for p in pats for f in glob.glob(os.path.expanduser(p))})
    return found[-1] if found else ""


def ensure_toby(cfg):
    if os.path.isfile(cfg["toby"]["path"]):
        say(f"Toby is installed ({cfg['toby']['path']}).")
        return
    say("\nToby 2 is not installed yet.")
    z = find_toby_zip()
    if z:
        say(f"Found {z}.")
    if not z or not yes("Install it from this zip?"):
        if yes("Download Toby 2 from https://toby.tribychess.org now (about 700 MB)?"):
            z = ""
        else:
            z = ask("Path of a Toby-linux-light zip on this server", z,
                    lambda a: None if os.path.isfile(a) else "No such file.")
    # checked against the SHA-256 in Toby's manifest
    run(["python3", str(APP / "tools" / "get_toby.py")] + (["--zip", z] if z else [])
        + ["--dest", os.path.dirname(os.path.dirname(cfg["toby"]["path"]))])


def service_text():
    return f"""{MARK}
[Unit]
Description=HumanBoard live chess broadcast
After=network-online.target
Wants=network-online.target

[Service]
User={SERVICE_USER}
WorkingDirectory={APP}
ExecStart={APP}/.venv/bin/python -m humanboard --config {SETTINGS}
Restart=always
RestartSec=5
# exit code 2 = a settings problem: do not restart until it is fixed
RestartPreventExitStatus=2
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""


def caddy_text(cfg):
    srv = cfg["server"]
    anc = " ".join(["'self'"] + [a if a.startswith("http") else "https://" + a for a in srv["embedded_in"]])
    return f"""{MARK}
{srv['domain']} {{
\tencode zstd gzip
\theader {{
\t\t# which sites may show the page in an iframe
\t\tContent-Security-Policy "frame-ancestors {anc}"
\t\t-Server
\t}}
\treverse_proxy 127.0.0.1:{srv['port']} {{
\t\t# live updates (Server-Sent Events): pass every event on at once
\t\tflush_interval -1
\t}}
}}
"""


def install_caddy(cfg):
    path = Path("/etc/caddy/Caddyfile")
    if not shutil.which("caddy"):
        run(["apt-get", "install", "-y", "caddy"])
    if path.exists() and MARK not in path.read_text(encoding="utf-8", errors="replace"):
        bak = path.with_name("Caddyfile.before-humanboard-" + datetime.date.today().isoformat())
        shutil.copy2(path, bak)
        say(f"The old Caddy settings are kept in {bak}")
    write(path, caddy_text(cfg))
    if shutil.which("ufw") and "Status: active" in subprocess.run(["ufw", "status"], capture_output=True, text=True).stdout:
        run(["ufw", "allow", "80,443/tcp"])  # the firewall must let web traffic in
    run(["systemctl", "enable", "caddy"])
    run(["systemctl", "reload-or-restart", "caddy"])


def system_setup(cfg):
    say("\n== Installing ==")
    pk = ["python3-venv", "unzip", "unattended-upgrades"]
    run(["apt-get", "update", "-q"], check=False)
    run(["apt-get", "install", "-y"] + pk)
    auto = Path("/etc/apt/apt.conf.d/20auto-upgrades")
    if not auto.exists():  # security updates install themselves (a server may run for months, e.g. the demo)
        write(auto, 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n')
    ensure_toby(cfg)
    ensure_user()
    run(["bash", str(APP / "tools" / "setup.sh")], user=SERVICE_USER)
    say("\n== Checking ==")
    ok = run([str(APP / ".venv" / "bin" / "python"), "-m", "humanboard", "--check", "--config", str(SETTINGS)],
             user=SERVICE_USER, check=False).returncode == 0
    if not ok and not yes("Some checks failed (see above). Start the program anyway?", False):
        sys.exit("Fix the problems and run bash setup.sh again.")
    if not has_systemd():
        say("This system has no systemd: start the program with  bash app/run.sh")
        return
    say("\n== Starting ==")
    write(Path("/etc/systemd/system/humanboard.service"), service_text())
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "humanboard"])
    run(["systemctl", "restart", "humanboard"])
    if cfg["server"]["domain"]:
        install_caddy(cfg)


def finish(cfg):
    d = cfg["server"]["domain"]
    url = f"https://{d}" if d else f"http://localhost:{cfg['server']['port']}"
    say("\n== Done ==")
    say(f"Broadcast page: {url}")
    if d:
        say("Code for the tournament website (Tilda: block T123 'HTML code'):")
        say(f'  <iframe src="{url}" style="width:100%;height:100vh;border:0"></iframe>')
        say(f"A link to one board: {url}/#A-2  (group A, board 2)" if cfg["demo"]["enabled"] else
            f"A link to one board: {url}/#A-7  (group A, board 7)")
        say("The address must point to this server (DNS A record) before HTTPS works.")
    say("Log: journalctl -u humanboard -f   Status: " + url + "/api/status")
    say("To change anything, run bash setup.sh again (or edit app/settings.toml and run: sudo systemctl restart humanboard).")


# ---- main --------------------------------------------------------------------------------------------------------

EXAMPLE = {"name": "Example Open 2027", "title": "Example Open Live", "short": "EO", "colour": "#930a02",
           "group_label": "Open {group}",
           "broadcasts": {"A": "https://lichess.org/broadcast/example-open-2027--open-a/AbCd1234",
                          "B": "https://lichess.org/broadcast/example-open-2027--open-b/EfGh5678"},
           "unrated_rating": 1400, "time_control": "90+30", "language": "auto", "domain": "live.example.org",
           "embedded_in": "https://example.org", "source_code": "", "ai": False, "service": "", "model": "gpt-6.2-sol",
           "limit": 10, "audience": C.DEFAULTS["event"]["audience"]}


def main():
    ap = argparse.ArgumentParser(description="HumanBoard setup wizard")
    ap.add_argument("--settings-only", action="store_true", help="only ask the questions and write the settings")
    ap.add_argument("--example", action="store_true", help="print an example settings.toml and exit")
    a = ap.parse_args()
    if a.example:
        sys.stdout.write(render(EXAMPLE))
        return
    say("HumanBoard setup. Press Enter to keep the value in [brackets].")
    full = not a.settings_only
    if full and os.geteuid() != 0:
        sys.exit("The full setup installs programs: run it as  sudo bash setup.sh  (or use --settings-only).")
    v = questions(current(), C.DEFAULTS["lichess"]["user_agent"])
    say("\n== Saving ==")
    write_files(v, SERVICE_USER if full and _user_exists() else None)
    cfg = C.load(str(SETTINGS))
    if full:
        system_setup(cfg)
        finish(cfg)
    else:
        say("Settings saved. Start the program with  bash app/run.sh  (it reads app/settings.toml).")


def _user_exists():
    try:
        pwd.getpwnam(SERVICE_USER)
        return True
    except KeyError:
        return False


if __name__ == "__main__":
    try:
        main()
    except C.SettingsError as e:
        sys.exit(f"Settings problem: {e}")
    except KeyboardInterrupt:
        sys.exit("\nStopped; nothing more was changed.")
