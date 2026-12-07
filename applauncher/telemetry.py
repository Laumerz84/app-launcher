"""Pure-stdlib live system telemetry sampler for the Launchpad mini-panel.

Prefers a local LibreHardwareMonitor HTTP endpoint (``http://127.0.0.1:8085/data.json``)
when running, giving CPU/GPU temperature, load, package power, VRAM, and RAM metrics.
Falls back cleanly to Windows ``ctypes`` APIs (``GetSystemTimes`` + ``GlobalMemoryStatusEx``)
and ``shutil.disk_usage`` so nothing blocks or breaks when LHM is closed.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Optional

IS_WINDOWS = sys.platform == "win32"
DEFAULT_LHM_URL = "http://127.0.0.1:8085/data.json"
DEFAULT_TIMEOUT_S = 0.65
LHM_RETRY_BACKOFF_S = 15.0
DISK_REFRESH_S = 30.0
HISTORY_LEN = 26

_NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


@dataclass(frozen=True)
class TelemetrySnapshot:
    cpu_pct: Optional[float] = None
    cpu_temp_c: Optional[float] = None
    cpu_watts: Optional[float] = None
    cpu_short: str = ""
    gpu_name: str = ""
    gpu_short: str = ""
    gpu_pct: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_watts: Optional[float] = None
    gpu_vram_used_gb: Optional[float] = None
    gpu_vram_total_gb: Optional[float] = None
    ram_pct: Optional[float] = None
    ram_used_gb: Optional[float] = None
    ram_total_gb: Optional[float] = None
    disks: tuple[tuple[str, float, float], ...] = ()   # (label, free_gb, total_gb)
    cpu_hist: tuple[float, ...] = ()
    gpu_hist: tuple[float, ...] = ()
    source: str = ""                                   # "lhm" | "sys" | ""
    ts: float = 0.0


def parse_lhm_number(value: Any) -> Optional[float]:
    """Parse a formatted LHM sensor string such as ``'80.4 °C'`` or ``'4478.0 MB'``."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    m = _NUM_RE.search(value.strip())
    if not m:
        return None
    token = m.group(0).replace(",", ".")
    try:
        return float(token)
    except ValueError:
        return None


def short_gpu_name(name: str) -> str:
    """Shorten a GPU hardware label for a compact telemetry header."""
    cleaned = " ".join(name.replace("(TM)", "").replace("(R)", "").split())
    for prefix in (
        "NVIDIA GeForce ",
        "AMD Radeon ",
        "Intel Arc ",
        "Intel UHD ",
        "Intel Iris ",
        "NVIDIA ",
        "AMD ",
        "Intel ",
    ):
        if cleaned.lower().startswith(prefix.lower()):
            cleaned = cleaned[len(prefix):].strip()
            break
    if cleaned.lower().startswith("graphics") or not cleaned:
        return "GPU"
    return cleaned[:15]


def short_cpu_name(name: str) -> str:
    """Shorten a CPU hardware label (e.g. 'AMD Ryzen 7 7800X3D' -> '7800X3D')."""
    cleaned = " ".join(name.replace("(TM)", "").replace("(R)", "").split())
    cleaned = re.sub(r"\b\d+-Core Processor\b", "", cleaned, flags=re.IGNORECASE).strip()
    m = re.search(r"\b(\d{4,5}[A-Z0-9]*|i[3579]-\d{4,5}[A-Z]*|Ultra \d \d{3}[A-Z]*)\b", cleaned)
    if m:
        return m.group(1)[:12]
    return "CPU"


def _to_gb(value: float, raw: str) -> float:
    low = raw.lower()
    if "tb" in low:
        return value * 1024.0
    if "mb" in low:
        return value / 1024.0
    if "kb" in low:
        return value / (1024.0 * 1024.0)
    return value


def _walk_sensors(node: dict[str, Any], path: list[str], out: list[tuple[list[str], str, str]]) -> None:
    text = str(node.get("Text") or "").strip()
    children = node.get("Children") or []
    cur = path + [text] if text else path
    if not children:
        val = str(node.get("Value") or "").strip()
        sid = str(node.get("SensorId") or "").strip().lower()
        if val and sid:
            out.append((cur, val, sid))
        return
    for child in children:
        if isinstance(child, dict):
            _walk_sensors(child, cur, out)


def _pick_first(candidates: dict[str, float], priority: tuple[str, ...]) -> Optional[float]:
    for key in priority:
        if key in candidates:
            return candidates[key]
    for key in priority:
        for name, val in candidates.items():
            if key in name:
                return val
    return None


def parse_lhm_tree(tree: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized CPU, discrete GPU, and RAM fields from an LHM ``data.json`` dict."""
    leaves: list[tuple[list[str], str, str]] = []
    _walk_sensors(tree, [], leaves)

    cpu_name = ""
    cpu_loads: dict[str, float] = {}
    cpu_temps: dict[str, float] = {}
    cpu_powers: dict[str, float] = {}

    ram_load: Optional[float] = None
    ram_used_gb: Optional[float] = None
    ram_avail_gb: Optional[float] = None

    gpus: dict[str, dict[str, Any]] = {}

    for path, raw_val, sid in leaves:
        num = parse_lhm_number(raw_val)
        if num is None:
            continue
        sensor = path[-1].lower() if path else ""
        category = path[-2].lower() if len(path) >= 2 else ""
        hw_name = path[-3] if len(path) >= 3 else ""

        # CPU
        if sid.startswith(("/amdcpu/", "/intelcpu/", "/cpu/")):
            if hw_name and not cpu_name:
                cpu_name = hw_name
            if category == "load":
                cpu_loads[sensor] = num
            elif category == "temperatures":
                cpu_temps[sensor] = num
            elif category == "powers":
                cpu_powers[sensor] = num
            continue

        # Physical RAM (skip Virtual Memory)
        if sid.startswith("/ram/") and "virtual" not in hw_name.lower() and "virtual" not in sensor:
            if category == "load" and sensor == "memory":
                ram_load = num
            elif category == "data" and sensor == "memory used":
                ram_used_gb = _to_gb(num, raw_val)
            elif category == "data" and sensor == "memory available":
                ram_avail_gb = _to_gb(num, raw_val)
            continue

        # GPUs (group by prefix like /gpu-amd/5/)
        if sid.startswith(("/gpu-amd/", "/gpu-nvidia/", "/gpu-intel/")):
            parts = sid.split("/")
            gpu_key = "/".join(parts[:3]) if len(parts) >= 3 else sid
            bucket = gpus.setdefault(gpu_key, {
                "name": hw_name,
                "loads": {},
                "temps": {},
                "powers": {},
                "vram_used_gb": None,
                "vram_total_gb": None,
            })
            if hw_name and not bucket["name"]:
                bucket["name"] = hw_name
            if category == "load":
                bucket["loads"][sensor] = num
            elif category == "temperatures":
                bucket["temps"][sensor] = num
            elif category == "powers":
                bucket["powers"][sensor] = num
            elif category == "data":
                if sensor == "gpu memory total":
                    bucket["vram_total_gb"] = _to_gb(num, raw_val)
                elif sensor == "gpu memory used":
                    bucket["vram_used_gb"] = _to_gb(num, raw_val)
                elif sensor == "d3d dedicated memory used" and bucket["vram_used_gb"] is None:
                    bucket["vram_used_gb"] = _to_gb(num, raw_val)

    best_gpu: Optional[dict[str, Any]] = None
    if gpus:
        def _gpu_rank(g: dict[str, Any]) -> tuple[float, int, float, float]:
            vram = g["vram_total_gb"] or 0.0
            nm = (g["name"] or "").lower()
            looks_integrated = any(tok in nm for tok in ("(tm) graphics", "uhd graphics", "iris", "integrated"))
            pwr = _pick_first(g["powers"], ("gpu package", "gpu core", "gpu power")) or 0.0
            load = _pick_first(g["loads"], ("gpu core", "d3d 3d")) or 0.0
            return (vram, 0 if looks_integrated else 1, pwr, load)

        best_gpu = max(gpus.values(), key=_gpu_rank)

    ram_total_gb = (ram_used_gb + ram_avail_gb) if (ram_used_gb is not None and ram_avail_gb is not None) else None
    if ram_load is None and ram_used_gb is not None and ram_total_gb and ram_total_gb > 0:
        ram_load = (ram_used_gb / ram_total_gb) * 100.0

    out: dict[str, Any] = {
        "cpu_short": short_cpu_name(cpu_name) if cpu_name else "CPU",
        "cpu_pct": _pick_first(cpu_loads, ("cpu total", "total")),
        "cpu_temp_c": _pick_first(cpu_temps, ("core (tctl/tdie)", "cpu package", "package", "core average", "core max")),
        "cpu_watts": _pick_first(cpu_powers, ("package", "cpu package", "package power")),
        "ram_pct": ram_load,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
        "gpu_name": "",
        "gpu_short": "",
        "gpu_pct": None,
        "gpu_temp_c": None,
        "gpu_watts": None,
        "gpu_vram_used_gb": None,
        "gpu_vram_total_gb": None,
    }
    if best_gpu is not None:
        out["gpu_name"] = best_gpu["name"]
        out["gpu_short"] = short_gpu_name(best_gpu["name"])
        out["gpu_pct"] = _pick_first(best_gpu["loads"], ("gpu core", "d3d 3d"))
        out["gpu_temp_c"] = _pick_first(best_gpu["temps"], ("gpu core", "gpu hot spot", "gpu memory", "gpu vr soc"))
        out["gpu_watts"] = _pick_first(best_gpu["powers"], ("gpu package", "gpu core", "gpu power"))
        out["gpu_vram_used_gb"] = best_gpu["vram_used_gb"]
        out["gpu_vram_total_gb"] = best_gpu["vram_total_gb"]
    return out


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _default_drives() -> tuple[str, ...]:
    if not IS_WINDOWS:
        return ("/",)
    sys_drv = os.path.splitdrive(os.environ.get("SystemRoot", "C:\\"))[0].upper() or "C:"
    out: list[str] = []
    # Check primary fast drives without touching slow secondary HDDs or tiny reserved partitions.
    for cand in ("G:", sys_drv):
        if cand and cand not in out and os.path.exists(cand + "\\"):
            out.append(cand)
    return tuple(out) if out else (sys_drv,)


class TelemetrySampler:
    """Stateful non-blocking sampler with LHM backoff and sparkline ring buffers."""

    def __init__(self, lhm_url: str = DEFAULT_LHM_URL, *, timeout: float = DEFAULT_TIMEOUT_S,
                 drives: Optional[tuple[str, ...]] = None, history_len: int = HISTORY_LEN) -> None:
        self.lhm_url = lhm_url
        self.timeout = timeout
        self._drives = drives
        self._cpu_hist: deque[float] = deque(maxlen=history_len)
        self._gpu_hist: deque[float] = deque(maxlen=history_len)
        self._prev_times: Optional[tuple[int, int, int]] = None
        self._lhm_next_try: float = 0.0
        self._disks_cache: tuple[tuple[str, float, float], ...] = ()
        self._disks_next: float = 0.0

    def _win_cpu_pct(self) -> Optional[float]:
        if not IS_WINDOWS:
            return None
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None
            cur = (_ft_int(idle), _ft_int(kernel), _ft_int(user))
            prev = self._prev_times
            self._prev_times = cur
            if prev is None:
                return None
            di = cur[0] - prev[0]
            dk = cur[1] - prev[1]
            du = cur[2] - prev[2]
            total = dk + du
            if total <= 0:
                return None
            busy = max(0.0, min(100.0, (total - di) * 100.0 / total))
            return busy
        except Exception:
            return None

    @staticmethod
    def _win_ram() -> tuple[Optional[float], Optional[float], Optional[float]]:
        if not IS_WINDOWS:
            return None, None, None
        try:
            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return None, None, None
            gib = 1024.0 ** 3
            total = st.ullTotalPhys / gib
            avail = st.ullAvailPhys / gib
            used = max(0.0, total - avail)
            pct = float(st.dwMemoryLoad) if total <= 0 else (used / total) * 100.0
            return pct, used, total
        except Exception:
            return None, None, None

    def _read_disks(self, now: float) -> tuple[tuple[str, float, float], ...]:
        if now < self._disks_next and self._disks_cache:
            return self._disks_cache
        drives = self._drives if self._drives is not None else _default_drives()
        items: list[tuple[str, float, float]] = []
        gib = 1024.0 ** 3
        for label in drives:
            path = label + "\\" if (IS_WINDOWS and len(label) == 2 and label[1] == ":") else label
            try:
                usage = shutil.disk_usage(path)
                if usage.total >= 2 * gib:
                    items.append((label, usage.free / gib, usage.total / gib))
            except OSError:
                continue
        self._disks_cache = tuple(items)
        self._disks_next = now + DISK_REFRESH_S
        return self._disks_cache

    def _fetch_lhm(self, now: float) -> Optional[dict[str, Any]]:
        if not self.lhm_url or now < self._lhm_next_try:
            return None
        try:
            req = urllib.request.Request(self.lhm_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    self._lhm_next_try = now + LHM_RETRY_BACKOFF_S
                    return None
                raw = resp.read()
            tree = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(tree, dict):
                return parse_lhm_tree(tree)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            self._lhm_next_try = now + LHM_RETRY_BACKOFF_S
        return None

    def sample(self) -> TelemetrySnapshot:
        """Collect one snapshot (safe to call from a daemon thread)."""
        now = time.monotonic()
        lhm = self._fetch_lhm(now)
        disks = self._read_disks(now)

        if lhm is not None:
            cpu_pct = lhm["cpu_pct"]
            ram_pct, ram_used, ram_total = lhm["ram_pct"], lhm["ram_used_gb"], lhm["ram_total_gb"]
            if ram_pct is None or ram_total is None:
                w_pct, w_used, w_total = self._win_ram()
                ram_pct = w_pct if ram_pct is None else ram_pct
                ram_used = w_used if ram_used is None else ram_used
                ram_total = w_total if ram_total is None else ram_total
            if cpu_pct is None:
                cpu_pct = self._win_cpu_pct()
            else:
                self._win_cpu_pct()  # prime delta baseline cleanly
            if cpu_pct is not None:
                self._cpu_hist.append(max(0.0, min(100.0, cpu_pct)))
            gpu_pct = lhm["gpu_pct"]
            if gpu_pct is not None:
                self._gpu_hist.append(max(0.0, min(100.0, gpu_pct)))
            return TelemetrySnapshot(
                cpu_pct=cpu_pct,
                cpu_temp_c=lhm["cpu_temp_c"],
                cpu_watts=lhm["cpu_watts"],
                cpu_short=lhm["cpu_short"],
                gpu_name=lhm["gpu_name"],
                gpu_short=lhm["gpu_short"],
                gpu_pct=gpu_pct,
                gpu_temp_c=lhm["gpu_temp_c"],
                gpu_watts=lhm["gpu_watts"],
                gpu_vram_used_gb=lhm["gpu_vram_used_gb"],
                gpu_vram_total_gb=lhm["gpu_vram_total_gb"],
                ram_pct=ram_pct,
                ram_used_gb=ram_used,
                ram_total_gb=ram_total,
                disks=disks,
                cpu_hist=tuple(self._cpu_hist),
                gpu_hist=tuple(self._gpu_hist),
                source="lhm",
                ts=now,
            )

        cpu_pct = self._win_cpu_pct()
        ram_pct, ram_used, ram_total = self._win_ram()
        if cpu_pct is not None:
            self._cpu_hist.append(max(0.0, min(100.0, cpu_pct)))
        return TelemetrySnapshot(
            cpu_pct=cpu_pct,
            cpu_short="CPU",
            ram_pct=ram_pct,
            ram_used_gb=ram_used,
            ram_total_gb=ram_total,
            disks=disks,
            cpu_hist=tuple(self._cpu_hist),
            gpu_hist=tuple(self._gpu_hist),
            source="sys" if (cpu_pct is not None or ram_pct is not None or disks) else "",
            ts=now,
        )
