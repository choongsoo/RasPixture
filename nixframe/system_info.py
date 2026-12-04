"""Real-time hardware telemetry and in-memory diagnostic log buffer."""

from __future__ import annotations

import logging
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
    forced = os.environ.get("NIXFRAME_FORCE_TOUCH", "").strip().lower()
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
        self._lock = threading.Lock()

    def detect_touch_display(self) -> dict[str, Any]:
        return detect_touch_display()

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
        cache_bytes = self._dir_size(self.data_dir / "cache")
        db_path = self.data_dir / "index.db"
        if db_path.is_file():
            cache_bytes += db_path.stat().st_size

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
        for p in path.iterdir():
            if p.is_file():
                total += p.stat().st_size
        return total
