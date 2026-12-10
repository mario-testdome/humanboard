"""The machine: its vCPUs, an NVIDIA GPU (if any), which Toby package to run, and how many processes of each kind.

Rule (Mario, 10. 12. 2026): with an NVIDIA GPU, Toby Full runs its network on the GPU; without one, Toby Light runs on
the CPU. Every position is analysed by Toby only; Stockfish runs only for the AI coach tab, in a small fixed pool.
The numbers per process are in constants.py (TOBY_GPU_MAX, TOBY_CPU_PER, TOBY_VRAM_MB, SF_POOL)."""
import logging
import os
import shutil
import subprocess
from pathlib import Path

from . import constants as C

log = logging.getLogger("hardware")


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


def _installed(package):
    for p in C.TOBY_PATHS[package]:
        q = Path(p).expanduser()
        if q.exists():
            return str(q)
    return None


def find_toby(gpu_list=None):
    """(path of the Toby to run, "gpu" or "cpu"): Full on the GPU when there is an NVIDIA GPU and Full is installed,
    else Light on the CPU (Full on the CPU only when Light is not installed)."""
    gpu_list = gpus() if gpu_list is None else gpu_list
    full, light = _installed("full"), _installed("light")
    if gpu_list and full:
        return full, "gpu"
    return light or full or C.TOBY_PATHS["light"][0], "cpu"


def stockfish_path(toby_path):
    """The Stockfish that ships with Toby (stockfish/stockfish beside the toby program)."""
    return str(Path(toby_path).parent / "stockfish" / "stockfish")


def vcpus() -> int:
    """vCPUs this process may use (its CPU affinity: taskset, a container's cpuset), else all the system has."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 2


def plan(dev, cores=None, gpu_list=None) -> dict:
    """How many processes of each kind: a fixed Stockfish pool for the AI coach (SF_POOL, at a lower priority), and
    Toby processes: on a GPU TOBY_GPU_MAX at most, and no more than the card's free memory holds; on a CPU one per
    TOBY_CPU_PER vCPUs within TOBY_CPU_RANGE. The pools overlap on purpose: positions come in bursts, and the queue
    absorbs a short peak (see constants.py for the measurements)."""
    cores = cores or vcpus()
    sf = C.SF_POOL if cores >= 8 else max(2, C.SF_POOL // 2)
    gpu = None
    if dev == "gpu":
        n = max(1, min(C.TOBY_GPU_MAX, (cores - C.RESERVE_CORES) // C.TOBY_THREADS["gpu"]))
        gpu_list = gpus() if gpu_list is None else gpu_list
        if gpu_list:
            g = gpu_list[0]
            free = g["total_mb"] - g["used_mb"]
            cap = max(1, (free - C.VRAM_SPARE_MB) // C.TOBY_VRAM_MB)
            gpu = {"name": g["name"], "total_mb": g["total_mb"], "free_mb": free,
                   "memory_limited": cap < n}  # other programs (or a crashed run's Toby) hold the card's memory
            n = min(n, cap)
    else:
        lo, hi = C.TOBY_CPU_RANGE
        n = max(lo, min(hi, (cores - C.RESERVE_CORES) // C.TOBY_CPU_PER))
    return {"cores": cores, "device": dev, "gpu": gpu, "toby_processes": n, "toby_threads": C.TOBY_THREADS[dev],
            "stockfish_pool": sf}
