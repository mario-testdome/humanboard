"""The machine and how it is shared: physical cores, an NVIDIA GPU (if any) and whether the installed Toby can use
it, and from those the number of Toby processes and Stockfish instances that keep both stages equally busy.

Each position goes through both stages side by side (pipeline.py): Toby (its answer with the Deepening option) and
our Stockfish (the position's search, then the checks of the moves shown and the threat search). The split makes
both stages finish about as many positions per second, within the cores of the machine:
    stockfish_instances / SF_S  =  toby_processes / toby_wall          (equal throughput)
    toby_processes * toby_cores + stockfish_instances  <=  cores - RESERVE_CORES
On a GPU, Toby's network runs on the card (video memory per process: TOBY_VRAM_MB) and each process mostly waits for
its own internal Stockfish, about one core; on a CPU each process uses its toby.threads cores.
Measured 9. 12. 2026 (Ryzen 9 5950X, RTX 4060 8 GB, demo positions with real ratings and clocks, Toby 2.0 Full,
deepened answer; see docs/architecture.md, "Sizing"). Any value set in the settings wins over the plan.
"""
import logging
import time
import math
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("hardware")

# where each Toby package is looked for (toby.path = "auto"): Full ships the CUDA libraries (GPU or CPU), Light is
# CPU only and smaller
TOBY_PATHS = {"full": ("/opt/toby-full/Toby/toby", "~/toby-full/Toby/toby"), "light": ("/opt/toby/Toby/toby",)}
# Costs per position measured 9. 12. 2026 (Ryzen 9 5950X, RTX 4060 8 GB, 50 demo positions; used when the start-up
# calibration is off or fails): sf = our Stockfish's job (search 3M nodes + checks 1M + threat 300k, one thread),
# toby = core-seconds of a Toby process (with its internal Stockfish), toby_wall = its seconds per position,
# first_p90 / deep_p90 = p90 of its first answer and of the deepening after it (4 processes), vram = MB per process.
COSTS = {
    "gpu": {"sf": 3.7, "toby": 2.2, "toby_wall": 2.0, "first_p90": 0.6, "deep_p90": 1.8, "vram": 1400},
    "cpu": {"sf": 3.7, "toby": 12.8, "toby_wall": 2.1, "first_p90": 1.7, "deep_p90": 5.4, "vram": 0},
}
# One process measured alone is faster than several side by side: p90 with 4 processes / p90 alone (same run)
LOAD = {"gpu": 1.4, "cpu": 2.3}
VRAM_SPARE_MB = 1024  # left free on the card
RESERVE_CORES = 1     # the web server, the broadcast stream, the AI calls
# calibration positions (half-moves from the start): openings into typical middlegames, one warm-up first
CALIBRATION = [
    "e2e4",
    "e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 b5a4 g8f6 e1g1 f8e7 f1e1 b7b5 a4b3 d7d6 c2c3 e8g8 h2h3 c6a5 b3c2 c7c5 d2d4 d8c7",
    "d2d4 d7d5 c2c4 e7e6 b1c3 g8f6 c1g5 f8e7 e2e3 e8g8 g1f3 h7h6 g5h4 b7b6 c4d5 f6d5 h4e7 d8e7 c3d5 e6d5",
    "e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6 c1e3 e7e5 d4b3 c8e6 f2f3 f8e7 d1d2 e8g8 e1c1 b8d7",
    "d2d4 g8f6 c2c4 g7g6 b1c3 f8g7 e2e4 d7d6 g1f3 e8g8 f1e2 e7e5 e1g1 b8c6 d4d5 c6e7 f3e1 f6d7",
    "e2e4 c7c6 d2d4 d7d5 e4e5 c8f5 g1f3 e7e6 f1e2 c6c5 c1e3 b8d7 e1g1 g8e7",
    "e2e4 e7e6 d2d4 d7d5 b1d2 g8f6 e4e5 f6d7 f1d3 c7c5 c2c3 b8c6 g1e2 c5d4 c3d4 f7f6 e5f6 d7f6",
]


def find_toby(package="auto", device="auto"):
    """The Toby to use when toby.path is "auto". package: full, light, or auto = Full when an NVIDIA GPU is there
    (and toby.device is not cpu), else Light (smaller; on a CPU it gives the same answers, see docs); the other
    package when the wanted one is not installed."""
    if package not in ("full", "light"):
        package = "full" if gpus() and str(device).lower() != "cpu" else "light"
    order = [package, "light" if package == "full" else "full"]
    for pk in order:
        for p in TOBY_PATHS[pk]:
            q = Path(p).expanduser()
            if q.exists():
                return str(q)
    return TOBY_PATHS["light"][0]

def physical_cores() -> int:
    """Number of physical cores this process may use (Linux /proc/cpuinfo and the CPU affinity, e.g. taskset or a
    container's cpuset); falls back to logical CPUs / 2."""
    try:
        allowed = os.sched_getaffinity(0)
    except (AttributeError, OSError):
        allowed = None
    try:
        pairs = set()
        cpu = phys = core = None
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("processor"):
                    cpu = int(line.split(":")[1])
                elif line.startswith("physical id"):
                    phys = line.split(":")[1].strip()
                elif line.startswith("core id"):
                    core = line.split(":")[1].strip()
                elif not line.strip():
                    if core is not None and (allowed is None or cpu in allowed):
                        pairs.add((phys, core))
                    cpu = phys = core = None
        if pairs:
            return len(pairs)
    except OSError:
        pass
    return max(1, (os.cpu_count() or 2) // 2)


def gpus() -> list:
    """NVIDIA GPUs the system sees: [{name, total_mb, used_mb}], [] without a card or driver (nvidia-smi)."""
    exe = shutil.which("nvidia-smi")
    if not exe or os.environ.get("CUDA_VISIBLE_DEVICES", "x").strip() in ("", "-1"):
        return []  # no driver, or the GPU hidden from this process
    try:
        out = subprocess.run([exe, "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    res = []
    for line in out.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) == 3 and f[1].isdigit() and f[2].isdigit():
            res.append({"name": f[0], "total_mb": int(f[1]), "used_mb": int(f[2])})
    return res


def toby_has_cuda(toby_path) -> bool:
    """True if the installed Toby can run its network on an NVIDIA GPU: the Full package ships the CUDA libraries
    (Toby Light is CPU only)."""
    internal = Path(toby_path).parent / "_internal"
    return (internal / "nvidia").is_dir() or any(internal.glob("libcudart*"))


def device(cfg, gpu_list=None, cuda=None):
    """("gpu" or "cpu", the GPU's {name, total_mb, used_mb} or None, a note for the log). Raises ValueError for
    toby.device = gpu that cannot work."""
    tcfg = cfg["toby"]
    want = str(tcfg.get("device") or "auto").lower()
    if want == "cpu":
        return "cpu", None, ""
    gpu_list = gpus() if gpu_list is None else gpu_list
    cuda = toby_has_cuda(tcfg["path"]) if cuda is None else cuda
    if gpu_list and cuda:
        return "gpu", gpu_list[0], ""
    if want == "gpu":
        raise ValueError("toby.device is gpu, but " + (
            "the system sees no NVIDIA GPU (nvidia-smi)" if not gpu_list else
            f"the Toby at {tcfg['path']} cannot use one (Toby Light is CPU only: install Toby Full)"))
    note = f"GPU {gpu_list[0]['name']} found, but this Toby is CPU only (install Toby Full)" if gpu_list else ""
    return "cpu", None, note


def plan(cfg, costs=None, cores=None, gpu_list=None, cuda=None) -> dict:
    """Toby's device and the number of processes of each kind (see the module's docstring). costs: as COSTS[device]
    (the start-up calibration's numbers, else COSTS). Settings: cores, toby.device (auto / cpu / gpu),
    toby.processes, toby.threads, stockfish.instances; a value set there is kept.
    Rule: one core is kept for the server (RESERVE_CORES); the rest is split in the ratio of the two stages' costs
    per position (cores-seconds of our Stockfish's job : Toby's); Toby gets its share / cores one Toby process keeps
    busy (toby / toby_wall) processes, at most what the video memory holds ((free - VRAM_SPARE_MB) / vram); every
    core left goes to Stockfish (one thread per instance)."""
    tcfg, scfg = cfg["toby"], cfg["stockfish"]
    cores = cores or cfg.get("cores") or physical_cores()
    dev, gpu, note = device(cfg, gpu_list, cuda)
    c = dict(COSTS[dev], **(costs or {}))
    budget = max(2, cores - RESERVE_CORES)
    per_proc = max(0.5, c["toby"] / c["toby_wall"])  # cores one Toby process keeps busy
    toby_share = budget * c["toby"] / (c["toby"] + c["sf"])
    n = max(1, round(toby_share / per_proc))
    vram_cap = None
    if dev == "gpu":
        vram_cap = max(1, int((gpu["total_mb"] - gpu["used_mb"] - VRAM_SPARE_MB) // max(1, c["vram"])))
        n = min(n, vram_cap)
    n = tcfg.get("processes") or n
    s = scfg.get("instances") or max(1, math.floor(budget - n * per_proc))
    threads = tcfg.get("threads") or (2 if dev == "gpu" else 3)
    d = {"cores": cores, "device": dev, "toby_processes": n, "toby_threads": threads, "stockfish_instances": s,
         "gpu": None if gpu is None else {"name": gpu["name"], "total_mb": gpu["total_mb"], "vram_cap": vram_cap},
         "costs": {k: round(v, 2) for k, v in c.items()}, "calibrated": bool(costs)}
    if note:
        d["note"] = note
    return d


def timers(cfg, derived=None) -> dict:
    """The wait timers from the time budget (config "timing", see its comment): marks_s, deep_wait_s, backlog_s.
    The p90s come from the derived costs (calibrated, or COSTS) scaled to several processes (LOAD)."""
    tm = cfg["timing"]
    d = derived or cfg.get("_derived") or {}
    c = d.get("costs") or {}
    load = LOAD.get(d.get("device"), 1.0) if d.get("calibrated") and d.get("toby_processes", 1) > 1 else 1.0
    first = c.get("first_p90", tm["first_p90_s"]) * load
    deepen = c.get("deep_p90", tm["deep_p90_s"]) * load
    marks = tm["total_s"] - tm["ai_p90_s"] - tm["margin_s"]
    wait = tm.get("deep_wait_s")
    if wait is None:
        wait = min(tm["deep_wait_max_s"], max(tm["deep_wait_min_s"], marks - first))
    backlog = tm.get("backlog_s")
    if backlog is None:
        backlog = max(0.0, marks - first - min(wait, deepen))
    return {"marks_s": round(marks, 2), "deep_wait_s": round(wait, 2), "backlog_s": round(backlog, 2),
            "first_p90_s": round(first, 2), "deep_p90_s": round(deepen, 2)}


def _cpu_s(pid):
    """CPU seconds of process pid and all its descendants (Linux /proc), 0 if unknown."""
    tck, total, todo = os.sysconf("SC_CLK_TCK"), 0.0, [pid]
    while todo:
        p = todo.pop()
        try:
            with open(f"/proc/{p}/stat") as f:
                x = f.read().rsplit(")", 1)[1].split()
            total += (int(x[11]) + int(x[12])) / tck
            for t in os.listdir(f"/proc/{p}/task"):
                with open(f"/proc/{p}/task/{t}/children") as f:
                    todo += [int(c) for c in f.read().split()]
        except (OSError, ValueError, IndexError):
            continue
    return total


def _vram_used():
    g = gpus()
    return g[0]["used_mb"] if g else None


async def calibrate(cfg, log_fn=None) -> dict:
    """Measure this machine at start: one Stockfish and one Toby (on the planned device) on the CALIBRATION
    positions (the first is a warm-up). Returns costs as in COSTS (p90 = the slowest measured position), or None if
    it failed. About a minute."""
    import statistics
    from .engines import Stockfish, Toby
    say = log_fn or log.info
    d0 = plan(cfg)
    cfg = dict(cfg, _derived=dict(d0, toby_threads=d0["toby_threads"]))
    sf, toby = Stockfish(cfg, 900), Toby(cfg, 900)
    v0 = _vram_used() if d0["device"] == "gpu" else None
    try:
        await sf.start()
        await toby.start()
        vram = None
        if v0 is not None:
            v1 = _vram_used()
            vram = None if v1 is None else max(300, v1 - v0)
        sfc, tc, tw, first, deep = [], [], [], [], []
        for i, line in enumerate(CALIBRATION):
            moves = line.split()
            c0 = _cpu_s(sf.pid) if sf.pid else 0.0
            r = await sf.analyse(moves)
            alt = next((l["uci"] for l in r["lines"][1:]), None)
            if alt:
                await sf.analyse(moves, root=[alt], nodes=cfg["stockfish"]["check_nodes"])
            c1 = _cpu_s(sf.pid) if sf.pid else 0.0
            tc0, t0 = _cpu_s(toby.pid), time.time()
            raw = await toby.analyse("calibration", moves, 2000, 2000, 5400, 30, 4000, 4000, deep_wait=15)
            wall = time.time() - t0
            tc1 = _cpu_s(toby.pid)
            if i == 0:
                continue  # warm-up
            sfc.append(c1 - c0)
            tc.append(tc1 - tc0)
            tw.append(wall)
            first.append(raw["ms_first"] / 1000)
            deep.append((raw["ms"] - raw["ms_first"]) / 1000)
        costs = {"sf": statistics.mean(sfc) + 0.2,  # + the threat search (300k nodes)
                 "toby": statistics.mean(tc), "toby_wall": statistics.mean(tw),
                 "first_p90": max(first), "deep_p90": max(deep)}
        if vram:
            costs["vram"] = vram
        say("calibration (%s): %s" % (d0["device"], {k: round(v, 2) for k, v in costs.items()}))
        return costs
    except Exception as e:  # noqa: BLE001
        log.warning("calibration failed (%s): sizing from the stored measurements", e)
        return None
    finally:
        await toby.kill()
        await sf.close()


async def size(cfg):
    """Size the workers and the timers for this machine (cfg["_derived"]): measured at start when
    toby.calibrate is on, else from COSTS. Logs the outcome."""
    costs = await calibrate(cfg) if cfg["toby"].get("calibrate") else None
    d = plan(cfg, costs)
    d.update(timers(cfg, d))
    cfg["_derived"] = d
    log.info("workers: %d cores, Toby on %s%s: %d Toby process(es) x %d threads, %d Stockfish; timers: deepened "
             "answer awaited %.1f s, backlog relief after %.1f s, marks due %.1f s after a move%s",
             d["cores"], d["device"], f" ({d['gpu']['name']})" if d.get("gpu") else "", d["toby_processes"],
             d["toby_threads"], d["stockfish_instances"], d["deep_wait_s"], d["backlog_s"], d["marks_s"],
             f"; {d['note']}" if d.get("note") else "")
    return d
