"""System load monitoring via Windows native APIs. No third-party deps."""
import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from config_service import ConfigService

kernel32 = ctypes.windll.kernel32

# ---------------------------------------------------------------------------
# CPU sampling via GetSystemTimes
# ---------------------------------------------------------------------------
class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD)]

    def as_ulonglong(self) -> int:
        return (self.dwHighDateTime << 32) | self.dwLowDateTime


def _sample_cpu_times():
    idle = FILETIME()
    kernel = FILETIME()
    user = FILETIME()
    if not kernel32.GetSystemTimes(ctypes.byref(idle),
                                   ctypes.byref(kernel),
                                   ctypes.byref(user)):
        return None
    return (idle.as_ulonglong(),
            kernel.as_ulonglong(),
            user.as_ulonglong())


_last_cpu_sample: Optional[tuple[int, int, int, float]] = None


def get_cpu_percent() -> Optional[float]:
    """Return total CPU usage percent (0-100), or None if sampling fails."""
    global _last_cpu_sample
    now = time.monotonic()
    current = _sample_cpu_times()
    if current is None:
        return None
    idle, kernel, user = current
    prev = _last_cpu_sample
    _last_cpu_sample = (idle, kernel, user, now)
    if prev is None:
        return None
    prev_idle, prev_kernel, prev_user, prev_time = prev
    delta_idle = idle - prev_idle
    delta_total = (kernel + user) - (prev_kernel + prev_user)
    if delta_total == 0:
        return 0.0
    return round(100.0 * (1.0 - delta_idle / delta_total), 1)


# ---------------------------------------------------------------------------
# RAM via GlobalMemoryStatusEx
# ---------------------------------------------------------------------------
class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_available_ram_mb() -> int:
    mem = MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
    return mem.ullAvailPhys // (1024 * 1024)


def get_total_ram_mb() -> int:
    mem = MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
    return mem.ullTotalPhys // (1024 * 1024)


# ---------------------------------------------------------------------------
# GPU via nvidia-smi
# ---------------------------------------------------------------------------
def get_gpu_percent() -> Optional[float]:
    """Return GPU utilization percent (0-100), or None if unavailable."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return float(result.stdout.strip().splitlines()[0].strip())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Scheduler config
# ---------------------------------------------------------------------------
SCHEDULER_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "scheduler.json"

_scheduler_config = None


def _load_scheduler_config():
    global _scheduler_config
    if _scheduler_config is not None:
        return _scheduler_config
    defaults = {
        "max_concurrent_scripts": 2,
        "cpu_threshold": 80,
        "ram_threshold_mb": 4096,
        "gpu_threshold": 90,
        "load_check_interval_sec": 3,
        "timeout_minutes": 10,
        "proxy_start_command": "",
        "proxy_stop_command": "",
        "schedule_time": "",
        "auto_start_all_checked": False,
        "shutdown_after_schedule": False,
        "debug_capture_on_failure": True,
    }
    try:
        defaults.update(ConfigService(SCHEDULER_CONFIG_PATH.parent.parent).load_all()["scheduler"])
    except Exception:
        pass
    _scheduler_config = defaults
    return defaults


def can_start(extra_weight: int = 1) -> tuple[bool, str]:
    """Check whether system load allows starting a new script.
    Returns (ok, reason_string).
    """
    cfg = _load_scheduler_config()
    # Warm up CPU sample
    cpu = get_cpu_percent()
    if cpu is None:
        get_cpu_percent()
        time.sleep(0.6)
        cpu = get_cpu_percent() or 0.0

    if cpu > cfg["cpu_threshold"]:
        return False, f"CPU {cpu}% > {cfg['cpu_threshold']}%"

    avail_ram = get_available_ram_mb()
    if avail_ram < cfg["ram_threshold_mb"]:
        return False, f"可用内存 {avail_ram}MB < {cfg['ram_threshold_mb']}MB"

    gpu = get_gpu_percent()
    if gpu is not None and gpu > cfg["gpu_threshold"]:
        return False, f"GPU {gpu}% > {cfg['gpu_threshold']}%"

    return True, "OK"


def get_scheduler_config():
    return _load_scheduler_config()
