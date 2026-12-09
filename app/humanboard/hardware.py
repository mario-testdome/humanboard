"""The machine and how it is shared: its vCPUs, an NVIDIA GPU (if any) and whether the installed Toby can use it, and
from those the number of Toby processes and Stockfish instances that keep both stages equally fast.

Each position goes through both stages side by side (pipeline.py): Toby (its answer with the Deepening option) and
our Stockfish (the position's search; in "eager" facts mode also the checks of the moves shown and the threat
search). Servers expose vCPUs, and whether two of them share a physical core is not reliably known (lscpu's threads
per core is only a hint), so the split is chosen empirically:
  1. one Stockfish and one Toby, alone, on the CALIBRATION positions: seconds and vCPU-seconds per position, Toby's
     video memory per process;
  2. from those, for every number of Toby processes p (within the vCPUs left after RESERVE_CORES and the video
     memory), the Stockfish instances s that fit beside it, and the positions per minute each stage would do;
  3. the SPLIT_P best p of step 2, each with Stockfish on all, 3/4 and 1/2 of the vCPUs left (SPLIT_S: a vCPU may
     be half a core), run side by side for SPLIT_TEST_S seconds each; the split with the highest
     min(Toby positions/min, Stockfish positions/min) is used. Its Toby times give the wait timers.
Measured 9. 12. 2026 (Ryzen 9 5950X 16 cores / 32 threads, RTX 4060 8 GB, demo positions with real ratings and
clocks, Toby 2.0, deepened answer; see docs/architecture.md, "Processes and threads"). Any value set in the settings
wins over the plan.
"""
import asyncio
import logging
import time
import math
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("hardware")

# where each Toby package is looked for (toby.path = "auto"): Full ships the CUDA libraries (GPU or CPU), Light is
# CPU only and smaller (on a CPU both give identical answers at the same speed, measured on 50 positions)
TOBY_PATHS = {"full": ("/opt/toby-full/Toby/toby", "~/toby-full/Toby/toby"), "light": ("/opt/toby/Toby/toby",)}
# Costs per position measured 9. 12. 2026 (used when the start-up calibration is off or fails), one process alone:
# sf / sf_wall = vCPU-seconds / seconds of our Stockfish's job in eager facts mode (search 3M nodes + about two
# checks of 1M + threat 300k, one thread; the search alone, the lazy mode's job, is SF_MAIN_SHARE of it),
# toby / toby_wall = vCPU-seconds / seconds of a Toby process (with its internal Stockfish), first_p90 / deep_p90 =
# p90 of its first answer and of the deepening after it under load, vram = MB per process.
COSTS = {
    "gpu": {"sf": 4.1, "sf_wall": 4.1, "toby": 3.0, "toby_wall": 1.5, "first_p90": 0.7, "deep_p90": 1.8, "vram": 850},
    "cpu": {"sf": 4.1, "sf_wall": 4.1, "toby": 13.8, "toby_wall": 2.25, "first_p90": 1.5, "deep_p90": 4.7, "vram": 0},
}
SF_MAIN_SHARE = 0.75
# One process measured alone is faster than several side by side: p90 with 4 processes / p90 alone (same run); only
# used when the split test did not measure the times under load
LOAD = {"gpu": 1.4, "cpu": 2.3}
VRAM_SPARE_MB = 1024  # left free on the card
RESERVE_CORES = 1     # vCPUs for the web server, the broadcast stream, the AI calls
SPLIT_TEST_S = 15     # seconds each candidate split runs in the calibration
SPLIT_P = 2           # Toby process counts tried (the model's best), each with Stockfish on SPLIT_S of the vCPUs left
SPLIT_S = (1.0, 0.75, 0.5)  # (vCPUs may be hyperthreads: fewer Stockfish instances can do more)# calibration positions (half-moves from the start): openings into typical middlegames, one warm-up first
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

def vcpus() -> int:
    """vCPUs this process may use (its CPU affinity: taskset, a container's cpuset), else all the system has."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 2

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


def facts_mode(cfg, dev) -> str:
    """stockfish.facts: eager (checks, threat and refutation for every live position) or lazy (only for a position
    whose AI text or arrow explanation is asked for); auto = eager with a GPU (vCPUs to spare), lazy on a CPU."""
    m = str(cfg["stockfish"].get("facts") or "auto").lower()
    return m if m in ("eager", "lazy") else ("eager" if dev == "gpu" else "lazy")


def candidates(c, budget, vram_cap=None) -> list:
    """Every split (p Toby processes, s Stockfish instances) that fits budget vCPUs, best first by the model:
    Toby p / toby_wall positions a second using p * toby / toby_wall vCPUs, Stockfish s / sf_wall a second using s."""
    rate = max(0.5, c["toby"] / c["toby_wall"])  # vCPUs one Toby process keeps busy
    pmax = max(1, int((budget - 1) // rate))
    if vram_cap:
        pmax = min(pmax, vram_cap)
    out = []
    for p in range(1, pmax + 1):
        s = max(1, math.floor(budget - p * rate))
        tp, sp = 60 * p / c["toby_wall"], 60 * s / c["sf_wall"]
        out.append({"p": p, "s": s, "model_toby_pm": round(tp, 1), "model_sf_pm": round(sp, 1)})
    out.sort(key=lambda x: (-min(x["model_toby_pm"], x["model_sf_pm"]), -max(x["model_toby_pm"], x["model_sf_pm"])))
    return out


def plan(cfg, costs=None, cores=None, gpu_list=None, cuda=None, chosen=None) -> dict:
    """Toby's device and the number of processes of each kind (see the module's docstring). costs: as COSTS[device]
    (the calibration's, else COSTS); chosen: the split the calibration measured best ({p, s, ...}), else the
    model's best. Settings: cores (vCPUs), toby.device (auto / cpu / gpu), toby.processes, toby.threads,
    stockfish.instances, stockfish.facts; a value set there is kept."""
    tcfg, scfg = cfg["toby"], cfg["stockfish"]
    cores = cores or cfg.get("cores") or vcpus()
    dev, gpu, note = device(cfg, gpu_list, cuda)
    facts = facts_mode(cfg, dev)
    c = dict(COSTS[dev])
    if facts == "lazy":
        c.update(sf=c["sf"] * SF_MAIN_SHARE, sf_wall=c["sf_wall"] * SF_MAIN_SHARE)
    c.update(costs or {})
    budget = max(2, cores - RESERVE_CORES)
    vram_cap = None
    if dev == "gpu":
        vram_cap = max(1, int((gpu["total_mb"] - gpu["used_mb"] - VRAM_SPARE_MB) // max(1, c["vram"])))
    cands = candidates(c, budget, vram_cap)
    best = chosen or cands[0]
    n = tcfg.get("processes") or best["p"]
    s = scfg.get("instances") or best["s"]
    threads = tcfg.get("threads") or (2 if dev == "gpu" else 3)
    pc = physical_cores()
    d = {"cores": cores, "device": dev, "facts": facts, "toby_processes": n, "toby_threads": threads,
         "stockfish_instances": s, "smt_hint": round(vcpus() / pc, 1) if pc else None,
         "gpu": None if gpu is None else {"name": gpu["name"], "total_mb": gpu["total_mb"], "vram_cap": vram_cap},
         "costs": {k: round(v, 2) for k, v in c.items()}, "calibrated": bool(costs),
         "split": best, "candidates": cands[:SPLIT_P]}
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
    if c.get("loaded"):  # measured with the chosen split running (calibration): no scaling
        load = 1.0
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


async def _sf_job(sf, moves, cfg, eager):
    """Our Stockfish's job for one position: the search; in eager facts mode also two checks and the threat."""
    from .coachfacts import threat_search
    r = await sf.analyse(moves)
    if eager:
        for alt in [l["uci"] for l in r["lines"][1:3]]:
            await sf.analyse(moves, root=[alt], nodes=cfg["stockfish"]["check_nodes"])
        b = __import__("chess").Board()
        for u in moves:
            b.push_uci(u)
        await threat_search(sf, b.fen(), cfg["stockfish"]["threat_nodes"])


def _p90(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(0.9 * len(xs)))] if xs else None


async def calibrate(cfg, log_fn=None):
    """Measure this machine at start (see the module's docstring). Returns (costs as in COSTS, the chosen split
    with its measured positions/min), or (None, None) if it failed. One to two minutes."""
    import statistics
    from .engines import Stockfish, Toby
    say = log_fn or log.info
    d0 = plan(cfg)
    eager = d0["facts"] == "eager"
    run_cfg = dict(cfg, _derived=dict(d0))
    sfs, tobys = [], []
    v0 = _vram_used() if d0["device"] == "gpu" else None
    try:
        # 1. one of each, alone
        sf, toby = Stockfish(run_cfg, 900), Toby(run_cfg, 900)
        sfs.append(sf)
        tobys.append(toby)
        await sf.start()
        await toby.start()
        vram = None
        if v0 is not None:
            v1 = _vram_used()
            vram = None if v1 is None else max(300, v1 - v0)
        sfc, sfw, tc, tw = [], [], [], []
        for i, line in enumerate(CALIBRATION):
            moves = line.split()
            c0, t0 = _cpu_s(sf.pid) if sf.pid else 0.0, time.time()
            await _sf_job(sf, moves, cfg, eager)
            w = time.time() - t0
            c1 = _cpu_s(sf.pid) if sf.pid else 0.0
            tc0, t0 = _cpu_s(toby.pid), time.time()
            await toby.analyse("calibration", moves, 2000, 2000, 5400, 30, 4000, 4000, deep_wait=15)
            wall = time.time() - t0
            tc1 = _cpu_s(toby.pid)
            if i == 0:
                continue  # warm-up
            sfc.append(c1 - c0)
            sfw.append(w)
            tc.append(tc1 - tc0)
            tw.append(wall)
        costs = {"sf": statistics.mean(sfc), "sf_wall": statistics.mean(sfw), "toby": statistics.mean(tc),
                 "toby_wall": statistics.mean(tw)}
        if vram:
            costs["vram"] = vram
        say("calibration (%s, facts %s), one process each: %s" % (d0["device"], d0["facts"],
                                                                   {k: round(v, 2) for k, v in costs.items()}))
        # 2.-3. the best candidate splits, side by side
        d1 = plan(cfg, costs)
        cands = []
        for c0 in d1["candidates"][:SPLIT_P]:
            for f in SPLIT_S:
                s_ = max(1, round(c0["s"] * f))
                if all((x["p"], x["s"]) != (c0["p"], s_) for x in cands):
                    cands.append(dict(c0, s=s_, model_sf_pm=round(c0["model_sf_pm"] * s_ / c0["s"], 1)))
        if cfg["toby"].get("processes") and cfg["stockfish"].get("instances"):
            cands = [{"p": cfg["toby"]["processes"], "s": cfg["stockfish"]["instances"]}]
        pmax, smax = max(x["p"] for x in cands), max(x["s"] for x in cands)
        while len(tobys) < pmax:
            tobys.append(Toby(run_cfg, 900 + len(tobys)))
        while len(sfs) < smax:
            sfs.append(Stockfish(run_cfg, 900 + len(sfs)))
        await asyncio.gather(*(t.start() for t in tobys[1:]), *(x.start() for x in sfs[1:]))
        best, best_times = None, None
        # every position along the calibration lines, each used once (Toby and Stockfish remember positions they saw)
        positions = _positions()
        for cand in cands:
            done, times = await _split_test(cfg, eager, tobys[:cand["p"]], sfs[:cand["s"]], positions)
            cand.update(toby_pm=round(done["toby"] * 60 / SPLIT_TEST_S, 1), sf_pm=round(done["sf"] * 60 / SPLIT_TEST_S, 1))
            say("split test: %d Toby + %d Stockfish -> %.1f / %.1f positions a minute (model %s / %s)" % (
                cand["p"], cand["s"], cand["toby_pm"], cand["sf_pm"], cand.get("model_toby_pm"), cand.get("model_sf_pm")))
            key = (min(cand["toby_pm"], cand["sf_pm"]), max(cand["toby_pm"], cand["sf_pm"]))
            if best is None or key > (min(best["toby_pm"], best["sf_pm"]), max(best["toby_pm"], best["sf_pm"])):
                best, best_times = cand, times
        if best_times["first"]:
            costs.update(first_p90=_p90(best_times["first"]), deep_p90=_p90(best_times["deep"]) or 0.0, loaded=1)
        return costs, best
    except Exception as e:  # noqa: BLE001
        log.warning("calibration failed (%s): sizing from the stored measurements", e)
        return None, None
    finally:
        await asyncio.gather(*(t.kill() for t in tobys), *(x.close() for x in sfs), return_exceptions=True)


async def _split_test(cfg, eager, tobys, sfs, positions):
    """Run every engine of the split on the calibration positions for SPLIT_TEST_S seconds (after a short warm-up);
    returns ({toby, sf: jobs finished in the window}, {first, deep: Toby's times in the window})."""
    done = {"toby": 0, "sf": 0}
    times = {"first": [], "deep": []}
    t_start = time.time() + 3.0
    t_end = t_start + SPLIT_TEST_S
    n = [0]

    def nxt():
        n[0] += 1
        return n[0], positions[(n[0] + nxt.base) % len(positions)]
    nxt.base = _split_test.used
    _split_test.used += 120  # the next split test starts further down the list

    async def toby_loop(t):
        while time.time() < t_end:
            k, moves = nxt()
            raw = await t.analyse(f"split{k}", moves, 2000, 2000, 5400, 30, 4000, 4000, deep_wait=15)
            now = time.time()
            if t_start <= now <= t_end:
                done["toby"] += 1
                times["first"].append(raw["ms_first"] / 1000)
                if raw.get("deep"):
                    times["deep"].append((raw["ms"] - raw["ms_first"]) / 1000)

    async def sf_loop(sf):
        while time.time() < t_end:
            _, moves = nxt()
            await _sf_job(sf, moves, cfg, eager)
            if t_start <= time.time() <= t_end:
                done["sf"] += 1
    await asyncio.gather(*(toby_loop(t) for t in tobys), *(sf_loop(x) for x in sfs))
    return done, times


_split_test.used = 0


def _positions():
    """About 350 different positions: every position along the calibration lines from move 4, and each of them
    with one of its first five legal moves played (Toby and Stockfish must not see a position twice)."""
    import chess
    out = []
    for line in CALIBRATION[1:]:
        mv = line.split()
        for n in range(8, len(mv) + 1):
            b = chess.Board()
            for u in mv[:n]:
                b.push_uci(u)
            out.append(mv[:n])
            out += [mv[:n] + [m] for m in sorted(x.uci() for x in b.legal_moves)[:4]]
    return out


async def size(cfg):
    """Size the workers and the timers for this machine (cfg["_derived"]): measured at start when
    toby.calibrate is on, else from COSTS. Logs the outcome."""
    costs, chosen = await calibrate(cfg) if cfg["toby"].get("calibrate") else (None, None)
    d = plan(cfg, costs, chosen=chosen)
    d.update(timers(cfg, d))
    cfg["_derived"] = d
    log.info("workers: %d vCPUs (threads per core %s), Toby on %s%s, facts %s: %d Toby process(es) x %d threads, "
             "%d Stockfish (%s); timers: deepened answer awaited %.1f s, backlog relief after %.1f s, marks due "
             "%.1f s after a move%s",
             d["cores"], d.get("smt_hint"), d["device"], f" ({d['gpu']['name']})" if d.get("gpu") else "",
             d["facts"], d["toby_processes"], d["toby_threads"], d["stockfish_instances"],
             "measured" if chosen else "model", d["deep_wait_s"], d["backlog_s"], d["marks_s"],
             f"; {d['note']}" if d.get("note") else "")
    return d