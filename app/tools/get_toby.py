"""Install Toby 2 (Linux package, unmodified) for HumanBoard; the Python standard library only.

    python3 get_toby.py [--package light|full] [--zip FILE] [--sha256 HEX] [--dest DIR]

Light (CPU only, about 700 MB) goes to /opt/toby, Full (with the CUDA libraries for an NVIDIA GPU, about 3.7 GB) to
/opt/toby-full: the places the program looks for them (constants.TOBY_PATHS). Without --zip it downloads the package
named in Toby's manifest (https://toby.tribychess.org/toby_manifest.json) and checks it against the SHA-256 given
there. With --zip it installs that file (checked against --sha256, or against the manifest when the file has the
manifest's name and the site can be reached). Nothing happens when the same version is already installed in dest.
The package also contains Stockfish, which HumanBoard uses for the AI coach.
Toby © Yosha Iglesias, toby.tribychess.org (AGPL v3): keep it unmodified.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

SITE = (os.environ.get("TOBY_SITE") or "https://toby.tribychess.org").rstrip("/") + "/"  # TOBY_SITE: a mirror
UA = {"User-Agent": "humanboard/0.2"}


DEST = {"light": "/opt/toby", "full": "/opt/toby-full"}


def manifest(package):
    with urllib.request.urlopen(urllib.request.Request(SITE + "toby_manifest.json", headers=UA), timeout=30) as r:
        m = json.load(r)
    return m["linux"][package]  # {"fichier": file name, "sha256": ..., "taille": size in bytes}


def download(name, size, path):
    print(f"Downloading {SITE}{name} ({size / 1e6:.0f} MB) ...", flush=True)
    done, step = 0, max(size // 10, 1)
    with urllib.request.urlopen(urllib.request.Request(SITE + name, headers=UA), timeout=60) as r, \
            open(path, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if done // step != (done - len(chunk)) // step:
                print(f"  {100 * done // size} %", flush=True)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def unpack(path, dest):
    """Unzip keeping the files' permissions (zipfile itself drops them)."""
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            out = z.extract(info, dest)
            mode = info.external_attr >> 16
            if mode and not info.is_dir():
                os.chmod(out, mode & 0o7777)


def handshake(toby):
    """The engine must answer uciok (its first start takes a few seconds)."""
    try:
        out = subprocess.run([toby], input="uci\nquit\n", capture_output=True, text=True, timeout=120,
                             cwd=os.path.dirname(toby)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(line.startswith("uciok") for line in out.splitlines())


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--package", choices=["light", "full"], default="light",
                    help="light (CPU only, default) or full (NVIDIA GPU)")
    ap.add_argument("--zip", help="a Toby-linux zip already on this machine (default: download it)")
    ap.add_argument("--sha256", help="its SHA-256 (default: from the manifest)")
    ap.add_argument("--dest", help="where to install (default /opt/toby for light, /opt/toby-full for full)")
    a = ap.parse_args()
    a.dest = a.dest or DEST[a.package]

    toby = os.path.join(a.dest, "Toby", "toby")
    sf = os.path.join(a.dest, "Toby", "stockfish", "stockfish")
    marker = os.path.join(a.dest, "installed.txt")  # the name of the package installed here
    m = None
    try:
        m = manifest(a.package)
    except Exception as e:
        if not a.zip:
            sys.exit(f"Cannot read Toby's manifest ({e}). Download Toby-linux-{a.package} from {SITE} yourself and "
                     "run this again with --zip FILE.")
        print(f"(Toby's manifest could not be read: {e})")
    name = os.path.basename(a.zip) if a.zip else m["fichier"]
    if os.path.isfile(toby) and os.path.isfile(marker) and open(marker).read().strip() == name:
        print(f"Toby is already installed in {a.dest} ({name}).")
        return

    tmp = None
    try:
        if a.zip:
            path = a.zip
        else:
            tmp = tempfile.mkdtemp(prefix="toby-", dir=os.path.dirname(os.path.abspath(a.dest)) or None)
            path = os.path.join(tmp, name)
            download(name, m["taille"], path)
        want = a.sha256 or (m["sha256"] if m and m["fichier"] == name else None)
        got = sha256(path)
        if want and got.lower() != want.lower():
            sys.exit("Checksum does not match: wrong or damaged download.")
        print("Checksum OK." if want else f"No checksum to compare with; this one is {got}.")
        os.makedirs(a.dest, exist_ok=True)
        unpack(path, a.dest)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    for f in (toby, sf):
        os.chmod(f, os.stat(f).st_mode | 0o755)
    print(f"Toby: {toby}\nStockfish: {sf}")
    if not handshake(toby):
        sys.exit("Toby did not answer; it needs Linux x86-64 with glibc 2.35+ (Ubuntu 22.04 or newer).")
    with open(marker, "w") as f:
        f.write(name + "\n")
    if a.dest not in DEST.values():
        print(f"Toby answers. Note: the program looks for Toby only in {DEST['light']} (Light) and "
              f"{DEST['full']} or ~/toby-full (Full); move it there.")
    else:
        print("Toby answers.")


if __name__ == "__main__":
    main()
