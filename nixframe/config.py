"""Configuration management for NixFrame."""

from __future__ import annotations

import copy
import json
import os
import secrets
from pathlib import Path
from typing import Any

from .auth import DEFAULT_ADMIN_PASSWORD, hash_password

DEFAULT_CONFIG: dict[str, Any] = {
    "setup_completed": False,
    "server": {
        "host": "0.0.0.0",
        "port": 8420,
        "hostname": "",  # Empty = automatically use the OS hostname (<hostname>.local)
    },
    "auth": {
        "password_hash": "",
        "is_default_password": True,
        "session_secret": "",
    },
    "source": {
        "mode": "demo",  # "demo" | "local" | "nixplay"
        "local_dir": "data/local_photos",
        "nixplay_email": "",
        "nixplay_password": "",
        "nixplay_session_cookie": "",
        "nixplay_album": "",
        "sync_interval_minutes": 60,
        "request_delay_seconds": 1.5,
        "max_photos": 100,  # 0 means all
        "sort_order": "newest",  # "newest" | "oldest" | "shuffle" | "album"
    },
    "slideshow": {
        "duration_seconds": 10,
        "transition": "crossfade",
        "transition_ms": 900,
        "fit_mode": "blur-fill",  # "blur-fill" | "contain" | "cover"
        "orientation": "0",  # "0" | "90" | "180" | "270"
        "background_color": "#000000",
        "show_clock": False,
        "show_date": False,
        "clock_style": "minimal",  # "minimal" | "pill" | "editorial" | "bold"
        "clock_position": "top-right",  # "top-left" | "top-right" | "bottom-left" | "bottom-right" | "center"
        "time_format": "12h",  # "12h" | "24h"
        "date_format": "medium",  # "short" | "medium" | "long" | "numeric"
        "show_caption": True,
        "include_videos": True,
        "video_volume": 50,  # 0 (muted) .. 100
    },
    "display_power": {
        "schedule_enabled": True,
        "on_time": "07:00",
        "off_time": "22:30",
        "active_days": [0, 1, 2, 3, 4, 5, 6],  # 0=Mon .. 6=Sun
        "backend": "auto",  # "auto" | "wlr-randr" | "ddcutil" | "cec" | "software"
        "output_name": "HDMI-A-1",
        "manual_override": None,  # None | "on" | "off"
    },
    "cache": {
        "target_width": 1920,
        "target_height": 1080,
        "jpeg_quality": 88,
    },
}

VALID_SOURCE_MODES = {"demo", "local", "nixplay"}
VALID_SORT_ORDERS = {"newest", "oldest", "shuffle", "album"}
VALID_TRANSITIONS = {
    "crossfade",
    "slide-left",
    "slide-right",
    "slide-up",
    "zoom-in",
    "zoom-out",
    "ken-burns",
    "blur",
    "flip",
    "random",
}
VALID_FIT_MODES = {"blur-fill", "contain", "cover"}
VALID_ORIENTATIONS = {"0", "90", "180", "270"}
VALID_CLOCK_STYLES = {"minimal", "pill", "editorial", "bold"}
VALID_CLOCK_POSITIONS = {"top-left", "top-right", "bottom-left", "bottom-right", "center"}
VALID_TIME_FORMATS = {"12h", "24h"}
VALID_DATE_FORMATS = {"short", "medium", "long", "numeric"}
VALID_POWER_BACKENDS = {"auto", "wlr-randr", "ddcutil", "cec", "software"}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _validate_hhmm(value: str, fallback: str) -> str:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return fallback
    hh, mm = value[:2], value[3:]
    if hh.isdigit() and mm.isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59:
        return value
    return fallback


def sanitize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Merge with defaults and clamp/validate fields."""
    merged = _deep_merge(DEFAULT_CONFIG, cfg)
    merged["setup_completed"] = bool(merged.get("setup_completed", False))

    auth = merged["auth"]
    if not auth.get("password_hash"):
        auth["password_hash"] = hash_password(DEFAULT_ADMIN_PASSWORD)
        auth["is_default_password"] = True
    else:
        auth["is_default_password"] = bool(auth.get("is_default_password", False))
    if not auth.get("session_secret"):
        auth["session_secret"] = secrets.token_hex(32)

    src = merged["source"]
    if src["mode"] not in VALID_SOURCE_MODES:
        src["mode"] = "demo"
    if src["sort_order"] not in VALID_SORT_ORDERS:
        src["sort_order"] = "newest"
    src["sync_interval_minutes"] = max(5, min(10080, int(src.get("sync_interval_minutes", 60))))
    src["request_delay_seconds"] = max(0.0, min(30.0, float(src.get("request_delay_seconds", 1.5))))
    src["max_photos"] = max(0, min(10000, int(src.get("max_photos", 100))))

    ss = merged["slideshow"]
    ss["duration_seconds"] = max(2, min(3600, int(ss.get("duration_seconds", 10))))
    ss["transition_ms"] = max(150, min(5000, int(ss.get("transition_ms", 900))))
    if ss["transition"] not in VALID_TRANSITIONS:
        ss["transition"] = "crossfade"
    if ss["fit_mode"] not in VALID_FIT_MODES:
        ss["fit_mode"] = "blur-fill"
    raw_orient = str(ss.get("orientation", "0")).lower().strip()
    if raw_orient == "landscape":
        raw_orient = "0"
    elif raw_orient == "portrait":
        raw_orient = "90"
    ss["orientation"] = raw_orient if raw_orient in VALID_ORIENTATIONS else "0"
    ss["show_clock"] = bool(ss.get("show_clock", False))
    ss["show_date"] = bool(ss.get("show_date", False))
    if ss.get("clock_style") not in VALID_CLOCK_STYLES:
        ss["clock_style"] = "minimal"
    if ss.get("clock_position") not in VALID_CLOCK_POSITIONS:
        ss["clock_position"] = "top-right"
    if ss.get("time_format") not in VALID_TIME_FORMATS:
        ss["time_format"] = "12h"
    if ss.get("date_format") not in VALID_DATE_FORMATS:
        ss["date_format"] = "medium"
    ss["show_caption"] = bool(ss.get("show_caption", True))
    ss["include_videos"] = bool(ss.get("include_videos", True))
    ss["video_volume"] = max(0, min(100, int(ss.get("video_volume", 50))))

    dp = merged["display_power"]
    dp["schedule_enabled"] = bool(dp.get("schedule_enabled", True))
    dp["on_time"] = _validate_hhmm(dp.get("on_time", "07:00"), "07:00")
    dp["off_time"] = _validate_hhmm(dp.get("off_time", "22:30"), "22:30")
    days = dp.get("active_days", [0, 1, 2, 3, 4, 5, 6])
    dp["active_days"] = sorted({int(d) for d in days if isinstance(d, int) and 0 <= d <= 6})
    if dp["backend"] not in VALID_POWER_BACKENDS:
        dp["backend"] = "auto"
    if dp.get("manual_override") not in (None, "on", "off"):
        dp["manual_override"] = None

    cache = merged["cache"]
    cache["target_width"] = max(320, min(3840, int(cache.get("target_width", 1920))))
    cache["target_height"] = max(240, min(2160, int(cache.get("target_height", 1080))))
    cache["jpeg_quality"] = max(50, min(98, int(cache.get("jpeg_quality", 88))))

    return merged


class ConfigStore:
    """Thread/async-friendly JSON config persistence."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._config = self._load()

    def _load(self) -> dict[str, Any]:
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                cfg = sanitize_config(raw)
                # Persist newly generated auth defaults if upgrading an older config
                if not raw.get("auth", {}).get("password_hash") or not raw.get("auth", {}).get("session_secret"):
                    self._save(cfg)
                return cfg
            except (json.JSONDecodeError, OSError):
                pass
        cfg = sanitize_config({})
        self._save(cfg)
        return cfg

    def _save(self, cfg: dict[str, Any]) -> None:
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    def get(self, mask_secrets: bool = False) -> dict[str, Any]:
        cfg = copy.deepcopy(self._config)
        if mask_secrets:
            if cfg["source"].get("nixplay_password"):
                cfg["source"]["nixplay_password"] = "********"
            if cfg["source"].get("nixplay_session_cookie"):
                cfg["source"]["nixplay_session_cookie"] = "********"
            cfg["auth"] = {
                "is_default_password": bool(cfg["auth"].get("is_default_password", False)),
            }
        return cfg

    def get_effective_nixplay_credentials(self) -> tuple[str, str, str]:
        email = os.environ.get("NIXPLAY_USERNAME") or self._config["source"].get("nixplay_email", "")
        password = os.environ.get("NIXPLAY_PASSWORD") or self._config["source"].get("nixplay_password", "")
        cookie = os.environ.get("NIXPLAY_COOKIE") or self._config["source"].get("nixplay_session_cookie", "")
        return email, password, cookie

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        patch = copy.deepcopy(patch)
        # Never allow external config PATCH/PUT to overwrite auth hashes directly
        patch.pop("auth", None)
        if isinstance(patch.get("source"), dict):
            if patch["source"].get("nixplay_password") == "********":
                patch["source"]["nixplay_password"] = self._config["source"].get("nixplay_password", "")
            if patch["source"].get("nixplay_session_cookie") == "********":
                patch["source"]["nixplay_session_cookie"] = self._config["source"].get("nixplay_session_cookie", "")
        updated = sanitize_config(_deep_merge(self._config, patch))
        self._config = updated
        self._save(updated)
        return self.get()

    def set_password(self, new_password: str) -> None:
        self._config["auth"]["password_hash"] = hash_password(new_password)
        self._config["auth"]["is_default_password"] = False
        self._save(self._config)
