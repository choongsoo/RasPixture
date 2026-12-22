"""Real-time hardware telemetry and in-memory diagnostic log buffer."""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class RingBufferLogHandler(logging.Handler):
    """Stores recent log records in memory for the Web UI diagnostic viewer."""

    def __init__(self, maxlen: int = 500) -> None:
        super().__init__()
        self._records: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
            entry = {
                "seq": self._next_seq(),
                "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            with self._lock:
                self._records.append(entry)
        except Exception:
            pass

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def get_entries(self, level: str | None = None, limit: int = 250) -> list[dict[str, Any]]:
        lvl = (level or "").upper()
        with self._lock:
            items = list(self._records)
        if lvl in ("WARNING", "WARN"):
            items = [e for e in items if e["level"] in ("WARNING", "ERROR", "CRITICAL")]
        elif lvl == "ERROR":
            items = [e for e in items if e["level"] in ("ERROR", "CRITICAL")]
        elif lvl == "DEBUG":
            pass
        return items[-max(1, min(1000, limit)) :]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


_TOUCH_NAME_HINTS = (
    "touchscreen",
    "touch screen",
    "ft5406",
    "edt-ft5",
    "goodix",
    "ilitek",
    "ads7846",
    "egalax",
    "waveshare",
    "raspberrypi-ts",
)


def _last_hex_word(raw: str) -> int:
    parts = raw.strip().split()
    if not parts:
        return 0
    try:
        return int(parts[-1], 16)
    except ValueError:
        return 0


def detect_touch_display(sys_input_dir: Path | None = None) -> dict[str, Any]:
    """Detect whether a direct touch screen input device is connected on Linux/Pi."""
    forced = os.environ.get("RASPIXTURE_FORCE_TOUCH", "").strip().lower()
    if forced in ("1", "true", "yes"):
        return {"detected": True, "devices": ["Simulated Touch Display"]}

    if sys_input_dir is None:
        if platform.system() != "Linux":
            return {"detected": False, "devices": []}
        sys_input_dir = Path("/sys/class/input")

    if not sys_input_dir.exists():
        return {"detected": False, "devices": []}

    devices: list[str] = []
    seen: set[str] = set()
    for entry in sorted(sys_input_dir.iterdir()):
        if not entry.name.startswith("input"):
            continue
        cap_dir = entry / "capabilities"
        if not cap_dir.is_dir():
            continue
        try:
            name = (entry / "name").read_text(encoding="utf-8", errors="ignore").strip()
            ev_mask = _last_hex_word((cap_dir / "ev").read_text(encoding="utf-8", errors="ignore"))
            prop_mask = _last_hex_word((cap_dir / "prop").read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue

        has_abs = (ev_mask & 0x08) != 0  # EV_ABS
        is_direct = (prop_mask & 0x02) != 0  # INPUT_PROP_DIRECT
        low_name = name.lower()
        name_is_touch = (
            any(hint in low_name for hint in _TOUCH_NAME_HINTS)
            or ("touch" in low_name and "touchpad" not in low_name and "trackpad" not in low_name)
        )
        if has_abs and (is_direct or name_is_touch):
            label = name or entry.name
            if label not in seen:
                seen.add(label)
                devices.append(label)

    return {"detected": len(devices) > 0, "devices": devices}


STANDARD_DISPLAY_RATIOS = (
    ("16:9", 16.0 / 9.0),
    ("16:10", 16.0 / 10.0),
    ("4:3", 4.0 / 3.0),
    ("3:2", 3.0 / 2.0),
    ("5:4", 5.0 / 4.0),
    ("21:9", 21.0 / 9.0),
    ("1:1", 1.0),
)


def build_display_info(width: int, height: int, source: str = "host") -> dict[str, Any]:
    """Build normalized display resolution and aspect-ratio metadata."""
    w = max(1, int(width))
    h = max(1, int(height))
    g = math.gcd(w, h)
    rw, rh = w // g, h // g
    long_side, short_side = max(w, h), min(w, h)
    norm_aspect = long_side / short_side

    best_name: str | None = None
    best_err = float("inf")
    for name, target in STANDARD_DISPLAY_RATIOS:
        err = abs(norm_aspect - target) / target
        if err < best_err:
            best_err = err
            best_name = name
    matched_ratio = best_name if best_err <= 0.045 else None

    lg = math.gcd(long_side, short_side)
    compact_ratio = f"{long_side // lg}:{short_side // lg}"
    if (long_side // lg) > 32:
        compact_ratio = f"{norm_aspect:.2f}:1"

    return {
        "detected": True,
        "width": w,
        "height": h,
        "ratio": matched_ratio or compact_ratio,
        "matched_ratio": matched_ratio,
        "exact_ratio": f"{rw}:{rh}",
        "aspect": round(w / h, 4),
        "orientation": "portrait" if h > w else "landscape",
        "source": source,
    }


def detect_display_info(sys_drm_dir: Path | None = None) -> dict[str, Any]:
    """Detect the connected display's resolution and aspect ratio on Linux/Pi or macOS."""
    fallback = {
        "detected": False,
        "width": 0,
        "height": 0,
        "ratio": "16:9",
        "matched_ratio": "16:9",
        "exact_ratio": "16:9",
        "aspect": round(16.0 / 9.0, 4),
        "orientation": "landscape",
        "source": "default",
    }

    # 1. Linux / Raspberry Pi DRM sysfs (works headless without WAYLAND_DISPLAY)
    drm_root = sys_drm_dir if sys_drm_dir is not None else (Path("/sys/class/drm") if platform.system() == "Linux" else None)
    if drm_root is not None and drm_root.exists():
        for entry in sorted(drm_root.iterdir()):
            status_file = entry / "status"
            modes_file = entry / "modes"
            if not status_file.is_file() or not modes_file.is_file():
                continue
            try:
                status = status_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
                if status != "connected":
                    continue
                for line in modes_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m = re.match(r"^\s*(\d+)x(\d+)", line)
                    if m:
                        w, h = int(m.group(1)), int(m.group(2))
                        if w >= 200 and h >= 200:
                            return build_display_info(w, h, source="drm")
            except OSError:
                continue

    if sys_drm_dir is not None:
        return fallback

    sys_name = platform.system()
    if sys_name == "Linux":
        # 2. Wayland wlr-randr fallback
        if shutil.which("wlr-randr"):
            try:
                out = subprocess.check_output(["wlr-randr"], text=True, timeout=2, stderr=subprocess.DEVNULL)
                m = re.search(r"(\d+)x(\d+)\s+px[^\n]*\(current\)", out)
                if m:
                    return build_display_info(int(m.group(1)), int(m.group(2)), source="wlr-randr")
            except Exception:
                pass
        # 3. Linux framebuffer virtual_size fallback
        fb_path = Path("/sys/class/graphics/fb0/virtual_size")
        if fb_path.is_file():
            try:
                raw = fb_path.read_text(encoding="utf-8", errors="ignore").strip()
                m = re.match(r"^(\d+),(\d+)$", raw)
                if m:
                    w, h = int(m.group(1)), int(m.group(2))
                    if w >= 200 and h >= 200:
                        return build_display_info(w, h, source="fb0")
            except OSError:
                pass
    elif sys_name == "Darwin":
        # macOS display detection via system_profiler
        try:
            out = subprocess.check_output(
                ["system_profiler", "SPDisplaysDataType", "-json"],
                text=True,
                timeout=3,
                stderr=subprocess.DEVNULL,
            )
            data = json.loads(out)
            displays: list[dict[str, Any]] = []
            for gpu in data.get("SPDisplaysDataType") or []:
                for ndrv in gpu.get("spdisplays_ndrvs") or []:
                    if isinstance(ndrv, dict):
                        displays.append(ndrv)
            # Prefer main display
            displays.sort(key=lambda d: 0 if d.get("spdisplays_main") == "spdisplays_yes" else 1)
            for disp in displays:
                for key in ("_spdisplays_pixels", "_spdisplays_resolution", "spdisplays_resolution"):
                    val = str(disp.get(key) or "")
                    m = re.search(r"(\d+)\s*x\s*(\d+)", val)
                    if m:
                        w, h = int(m.group(1)), int(m.group(2))
                        if w >= 200 and h >= 200:
                            return build_display_info(w, h, source="macos")
        except Exception:
            pass

    return fallback


def trigger_host_reboot() -> tuple[bool, str]:
    """Initiate a host OS reboot cleanly on Linux/Raspberry Pi."""
    if platform.system() != "Linux":
        return (False, "Host reboot is only available when running on Raspberry Pi / Linux.")

    candidates: list[list[str]] = []
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        if shutil.which("systemctl"):
            candidates.append(["systemctl", "reboot"])
        if shutil.which("reboot"):
            candidates.append(["reboot"])
    else:
        if shutil.which("sudo"):
            if shutil.which("systemctl"):
                candidates.append(["sudo", "-n", "systemctl", "reboot"])
            if shutil.which("reboot"):
                candidates.append(["sudo", "-n", "reboot"])
        if shutil.which("systemctl"):
            candidates.append(["systemctl", "reboot"])

    errors: list[str] = []
    for cmd in candidates:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                return (True, "Rebooting Raspberry Pi...")
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            errors.append(f"{' '.join(cmd)}: {err}")
        except Exception as exc:
            errors.append(f"{' '.join(cmd)}: {exc}")

    return (False, "; ".join(errors) or "No reboot command available.")


class SystemMonitor:
    """Collects CPU, RAM, temperature, storage, and uptime metrics (Linux/Pi + macOS)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.started_at = time.time()
        self._prev_cpu: tuple[int, int] | None = None
        self._cached_display: dict[str, Any] | None = None
        self._cached_touch: tuple[float, dict[str, Any]] | None = None
        self._cached_cache_bytes: tuple[float, int] | None = None
        self._lock = threading.Lock()

    def detect_touch_display(self, refresh: bool = False) -> dict[str, Any]:
        forced = os.environ.get("RASPIXTURE_FORCE_TOUCH", "").strip().lower()
        if forced in ("1", "true", "yes"):
            return {"detected": True, "devices": ["Simulated Touch Display"]}
        now = time.monotonic()
        if not refresh and self._cached_touch is not None and (now - self._cached_touch[0]) < 60.0:
            return dict(self._cached_touch[1])
        info = detect_touch_display()
        self._cached_touch = (now, info)
        return dict(info)

    def invalidate_cache_size(self) -> None:
        self._cached_cache_bytes = None

    def _cached_media_bytes(self) -> int:
        now = time.monotonic()
        if self._cached_cache_bytes is not None and (now - self._cached_cache_bytes[0]) < 30.0:
            return self._cached_cache_bytes[1]
        size = self._dir_size(self.data_dir / "cache")
        db_path = self.data_dir / "index.db"
        if db_path.is_file():
            size += db_path.stat().st_size
        self._cached_cache_bytes = (now, size)
        return size

    def detect_display_info(self, refresh: bool = False) -> dict[str, Any]:
        if self._cached_display is None or refresh:
            self._cached_display = detect_display_info()
        return dict(self._cached_display)

    def snapshot(self, lan_urls: list[str] | None = None) -> dict[str, Any]:
        sys_name = platform.system()
        cores = os.cpu_count() or 1
        load_1, load_5, load_15 = self._load_avg()

        if sys_name == "Linux":
            cpu_pct = self._linux_cpu_percent()
            mem = self._linux_meminfo()
            temp_c = self._linux_temp_c()
            os_uptime = self._linux_uptime()
            hw_model = self._linux_model()
        else:
            cpu_pct = self._fallback_cpu_percent(load_1, cores)
            mem = self._macos_meminfo()
            temp_c = None
            os_uptime = self._macos_uptime()
            hw_model = self._macos_model()

        disk = shutil.disk_usage(self.data_dir if self.data_dir.exists() else Path("/"))
        cache_bytes = self._cached_media_bytes()

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "hardware": {
                "model": hw_model,
                "os": f"{sys_name} {platform.release()}",
                "arch": platform.machine(),
                "python": platform.python_version(),
                "cores": cores,
                "os_uptime_seconds": os_uptime,
                "app_uptime_seconds": int(time.time() - self.started_at),
            },
            "cpu": {
                "usage_percent": round(cpu_pct, 1),
                "load_1m": round(load_1, 2),
                "load_5m": round(load_5, 2),
                "load_15m": round(load_15, 2),
                "temperature_c": round(temp_c, 1) if temp_c is not None else None,
            },
            "memory": mem,
            "storage": {
                "total_bytes": disk.total,
                "used_bytes": disk.used,
                "free_bytes": disk.free,
                "percent": round((disk.used / disk.total) * 100, 1) if disk.total else 0.0,
                "cache_bytes": cache_bytes,
            },
            "network": {
                "urls": lan_urls or [],
            },
            "touch": self.detect_touch_display(),
            "display": self.detect_display_info(),
        }

    def _load_avg(self) -> tuple[float, float, float]:
        try:
            return os.getloadavg()
        except OSError:
            return (0.0, 0.0, 0.0)

    def _fallback_cpu_percent(self, load_1: float, cores: int) -> float:
        return max(0.0, min(100.0, (load_1 / max(1, cores)) * 100.0))

    def _linux_cpu_percent(self) -> float:
        try:
            line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            parts = [int(x) for x in line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            with self._lock:
                prev = self._prev_cpu
                self._prev_cpu = (total, idle)
            if prev is None:
                return self._fallback_cpu_percent(self._load_avg()[0], os.cpu_count() or 1)
            dt = total - prev[0]
            di = idle - prev[1]
            if dt <= 0:
                return 0.0
            return max(0.0, min(100.0, ((dt - di) / dt) * 100.0))
        except Exception:
            return 0.0

    def _linux_meminfo(self) -> dict[str, Any]:
        info: dict[str, int] = {}
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                num = rest.strip().split()[0]
                if num.isdigit():
                    info[k] = int(num) * 1024
        except Exception:
            pass
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = max(0, total - avail)
        pct = round((used / total) * 100, 1) if total else 0.0
        return {"total_bytes": total, "used_bytes": used, "available_bytes": avail, "percent": pct}

    def _linux_temp_c(self) -> float | None:
        try:
            raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="utf-8").strip()
            return int(raw) / 1000.0
        except Exception:
            return None

    def _linux_uptime(self) -> int | None:
        try:
            raw = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
            return int(float(raw))
        except Exception:
            return None

    def _linux_model(self) -> str:
        model_path = Path("/proc/device-tree/model")
        if model_path.exists():
            try:
                return model_path.read_text(encoding="utf-8", errors="ignore").rstrip("\x00\n ")
            except Exception:
                pass
        return platform.node() or "Linux Host"

    def _macos_model(self) -> str:
        try:
            out = subprocess.check_output(["sysctl", "-n", "hw.model"], text=True, timeout=2).strip()
            return out or "macOS"
        except Exception:
            return "macOS"

    def _macos_uptime(self) -> int | None:
        try:
            out = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True, timeout=2)
            m = re.search(r"sec\s*=\s*(\d+)", out)
            if m:
                return max(0, int(time.time()) - int(m.group(1)))
        except Exception:
            pass
        return None

    def _macos_meminfo(self) -> dict[str, Any]:
        total = 0
        used = 0
        try:
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2).strip())
            vm = subprocess.check_output(["vm_stat"], text=True, timeout=2)
            ps_match = re.search(r"page size of (\d+) bytes", vm)
            page_size = int(ps_match.group(1)) if ps_match else 16384
            pages: dict[str, int] = {}
            for line in vm.splitlines():
                m = re.match(r"^([^:]+):\s+(\d+)\.", line)
                if m:
                    pages[m.group(1).strip()] = int(m.group(2))
            used_pages = (
                pages.get("Pages active", 0)
                + pages.get("Pages wired down", 0)
                + pages.get("Pages occupied by compressor", 0)
            )
            used = min(total, used_pages * page_size)
        except Exception:
            pass
        avail = max(0, total - used)
        pct = round((used / total) * 100, 1) if total else 0.0
        return {"total_bytes": total, "used_bytes": used, "available_bytes": avail, "percent": pct}

    def _dir_size(self, path: Path) -> int:
        if not path.exists():
            return 0
        total = 0
        for p in path.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
        return total
