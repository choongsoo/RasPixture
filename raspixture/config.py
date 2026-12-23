"""Configuration management for RasPixture."""

from __future__ import annotations

import copy
import json
import os
import secrets
import threading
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
        "mode": "demo",  # "demo" | "local" | "nixplay" | "google_photos" | "apple_photos"
        "local_dir": "data/local_photos",
        "nixplay_email": "",
        "nixplay_password": "",
        "nixplay_session_cookie": "",
        "nixplay_album": "",
        "google_photos_url": "",
        "apple_photos_url": "",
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
    "calendar": {
        "enabled": False,
        "size_percent": 30,  # 15..50 (% of width in landscape, height in portrait)
        "landscape_position": "right",  # "left" | "right"
        "portrait_position": "bottom",  # "top" | "bottom"
        "week_start": "sunday",  # "sunday" | "monday"
        "font_family": "sans",  # "sans" | "serif" | "editorial" | "rounded" | "mono"
        "font_size": 100,  # 70..150 (% scale)
        "font_weight": "normal",  # "light" | "normal" | "semibold" | "bold"
        "font_style": "normal",  # "normal" | "italic"
        "text_color": "#f0f4fa",
        "accent_color": "#4f8cff",
        "background_color": "#0e131c",
        "background_opacity": 95,  # 30..100
        "show_week_numbers": False,
        "show_adjacent_days": True,
        "highlight_weekends": True,
        "panel_show_time": False,
        "panel_show_date": False,
        "holidays_enabled": False,
        "holiday_countries": ["US"],
        "holiday_religions": [],
        "holiday_color": "#f59e0b",
        "show_holiday_names": True,
    },
    "weather": {
        "enabled": False,
        "provider": "open-meteo",  # "open-meteo" | "met-no" | "nws" | "wttr"
        "location": "",
        "units": "imperial",  # "imperial" | "metric"
        "refresh_interval_hours": 1,  # 1..4
        "show_forecast": True,
        "forecast_days": 5,  # 1..7
        "current_fields": {
            "icon": True,
            "condition": True,
            "current_temp": True,
            "high_low": True,
            "wind": True,
            "humidity": True,
            "air_quality": True,
        },
        "forecast_fields": {
            "icon": True,
            "condition": False,
            "high_low": True,
            "wind": False,
            "humidity": False,
            "air_quality": False,
        },
    },
    "updater": {
        "repo": "choongsoo/RasPixture",
        "channel": "branch",  # "branch" | "releases"
        "branch": "main",
        "auto_check": True,
        "auto_update": False,
        "check_interval_hours": 24,  # 24 (Daily) | 168 (Weekly) | 720 (Monthly)
        "auto_update_window_only": False,  # True = only auto-install while screen is asleep
    },
}

VALID_SOURCE_MODES = {"demo", "local", "nixplay", "google_photos", "apple_photos"}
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
VALID_CAL_LANDSCAPE_POS = {"left", "right"}
VALID_CAL_PORTRAIT_POS = {"top", "bottom"}
VALID_WEEK_STARTS = {"sunday", "monday"}
VALID_CAL_FONTS = {"sans", "serif", "editorial", "rounded", "mono"}
VALID_CAL_FONT_WEIGHTS = {"light", "normal", "semibold", "bold"}
VALID_CAL_FONT_STYLES = {"normal", "italic"}
VALID_WEATHER_PROVIDERS = {"open-meteo", "met-no", "nws", "wttr"}
VALID_WEATHER_UNITS = {"imperial", "metric"}
VALID_HOLIDAY_COUNTRIES = {
    "US", "CA", "GB", "AU", "NZ", "IE", "DE", "FR", "ES", "IT", "NL", "SE", "NO",
    "JP", "KR", "CN", "TW", "IN", "SG", "PH", "MX", "BR", "IL",
}
VALID_HOLIDAY_RELIGIONS = {"christian", "islamic", "jewish", "hindu", "buddhist", "lunar"}
VALID_UPDATE_CHANNELS = {"branch", "releases"}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in base.items():
        if key in override and isinstance(override[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(value, override[key])
        elif key not in override:
            result[key] = copy.deepcopy(value)
    for key, value in override.items():
        if key not in result:
            result[key] = copy.deepcopy(value)
    return result


def _validate_hhmm(value: str, fallback: str) -> str:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return fallback
    hh, mm = value[:2], value[3:]
    if hh.isdigit() and mm.isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59:
        return value
    return fallback


def _validate_hex_color(value: Any, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    s = value.strip()
    if len(s) == 7 and s.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in s[1:]):
        return s.lower()
    return fallback


def _safe_int(value: Any, default: int, lo: int, hi: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _safe_float(value: Any, default: float, lo: float, hi: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN guard
        return default
    return max(lo, min(hi, num))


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
    src["sync_interval_minutes"] = _safe_int(src.get("sync_interval_minutes"), 60, 5, 10080)
    src["request_delay_seconds"] = _safe_float(src.get("request_delay_seconds"), 1.5, 0.0, 30.0)
    src["max_photos"] = _safe_int(src.get("max_photos"), 100, 0, 10000)
    src["google_photos_url"] = str(src.get("google_photos_url", "")).strip()[:500]
    src["apple_photos_url"] = str(src.get("apple_photos_url", "")).strip()[:500]

    ss = merged["slideshow"]
    ss["duration_seconds"] = _safe_int(ss.get("duration_seconds"), 10, 2, 3600)
    ss["transition_ms"] = _safe_int(ss.get("transition_ms"), 900, 150, 5000)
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
    ss["video_volume"] = _safe_int(ss.get("video_volume"), 50, 0, 100)

    dp = merged["display_power"]
    dp["schedule_enabled"] = bool(dp.get("schedule_enabled", True))
    dp["on_time"] = _validate_hhmm(dp.get("on_time", "07:00"), "07:00")
    dp["off_time"] = _validate_hhmm(dp.get("off_time", "22:30"), "22:30")
    days = dp.get("active_days", [0, 1, 2, 3, 4, 5, 6])
    if not isinstance(days, list):
        days = [0, 1, 2, 3, 4, 5, 6]
    dp["active_days"] = sorted({int(d) for d in days if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6})
    if dp["backend"] not in VALID_POWER_BACKENDS:
        dp["backend"] = "auto"
    if dp.get("manual_override") not in (None, "on", "off"):
        dp["manual_override"] = None

    cache = merged["cache"]
    cache["target_width"] = _safe_int(cache.get("target_width"), 1920, 320, 3840)
    cache["target_height"] = _safe_int(cache.get("target_height"), 1080, 240, 2160)
    cache["jpeg_quality"] = _safe_int(cache.get("jpeg_quality"), 88, 50, 98)

    cal = merged["calendar"]
    cal["enabled"] = bool(cal.get("enabled", False))
    cal["size_percent"] = _safe_int(cal.get("size_percent"), 30, 15, 50)
    if cal.get("landscape_position") not in VALID_CAL_LANDSCAPE_POS:
        cal["landscape_position"] = "right"
    if cal.get("portrait_position") not in VALID_CAL_PORTRAIT_POS:
        cal["portrait_position"] = "bottom"
    if cal.get("week_start") not in VALID_WEEK_STARTS:
        cal["week_start"] = "sunday"
    if cal.get("font_family") not in VALID_CAL_FONTS:
        cal["font_family"] = "sans"
    cal["font_size"] = _safe_int(cal.get("font_size"), 100, 70, 150)
    if cal.get("font_weight") not in VALID_CAL_FONT_WEIGHTS:
        cal["font_weight"] = "normal"
    if cal.get("font_style") not in VALID_CAL_FONT_STYLES:
        cal["font_style"] = "normal"
    cal["text_color"] = _validate_hex_color(cal.get("text_color"), "#f0f4fa")
    cal["accent_color"] = _validate_hex_color(cal.get("accent_color"), "#4f8cff")
    cal["background_color"] = _validate_hex_color(cal.get("background_color"), "#0e131c")
    cal["background_opacity"] = _safe_int(cal.get("background_opacity"), 95, 30, 100)
    cal["show_week_numbers"] = bool(cal.get("show_week_numbers", False))
    cal["show_adjacent_days"] = bool(cal.get("show_adjacent_days", True))
    cal["highlight_weekends"] = bool(cal.get("highlight_weekends", True))
    cal["panel_show_time"] = bool(cal.get("panel_show_time", False))
    cal["panel_show_date"] = bool(cal.get("panel_show_date", False))
    cal["holidays_enabled"] = bool(cal.get("holidays_enabled", False))
    raw_countries = cal.get("holiday_countries")
    if isinstance(raw_countries, list):
        cal["holiday_countries"] = sorted(
            {str(c).upper().strip() for c in raw_countries if str(c).upper().strip() in VALID_HOLIDAY_COUNTRIES}
        )
    else:
        cal["holiday_countries"] = ["US"]
    raw_religions = cal.get("holiday_religions")
    if isinstance(raw_religions, list):
        cal["holiday_religions"] = sorted(
            {str(r).lower().strip() for r in raw_religions if str(r).lower().strip() in VALID_HOLIDAY_RELIGIONS}
        )
    else:
        cal["holiday_religions"] = []
    cal["holiday_color"] = _validate_hex_color(cal.get("holiday_color"), "#f59e0b")
    cal["show_holiday_names"] = bool(cal.get("show_holiday_names", True))

    w = merged["weather"]
    w["enabled"] = bool(w.get("enabled", False))
    if w.get("provider") not in VALID_WEATHER_PROVIDERS:
        w["provider"] = "open-meteo"
    w["location"] = str(w.get("location", "")).strip()[:160]
    if w.get("units") not in VALID_WEATHER_UNITS:
        w["units"] = "imperial"
    w["refresh_interval_hours"] = _safe_int(w.get("refresh_interval_hours"), 1, 1, 4)
    w["show_forecast"] = bool(w.get("show_forecast", True))
    w["forecast_days"] = _safe_int(w.get("forecast_days"), 5, 1, 7)

    cur_f = w.get("current_fields") if isinstance(w.get("current_fields"), dict) else {}
    w["current_fields"] = {
        k: bool(cur_f.get(k, DEFAULT_CONFIG["weather"]["current_fields"][k]))
        for k in DEFAULT_CONFIG["weather"]["current_fields"]
    }
    fc_f = w.get("forecast_fields") if isinstance(w.get("forecast_fields"), dict) else {}
    w["forecast_fields"] = {
        k: bool(fc_f.get(k, DEFAULT_CONFIG["weather"]["forecast_fields"][k]))
        for k in DEFAULT_CONFIG["weather"]["forecast_fields"]
    }

    upd = merged["updater"]
    upd["repo"] = str(upd.get("repo", "")).strip()[:200] or DEFAULT_CONFIG["updater"]["repo"]
    if upd.get("channel") not in VALID_UPDATE_CHANNELS:
        upd["channel"] = "branch"
    branch_clean = str(upd.get("branch", "main")).strip()[:100]
    upd["branch"] = branch_clean if branch_clean and ".." not in branch_clean else "main"
    upd["auto_check"] = bool(upd.get("auto_check", True))
    upd["auto_update"] = bool(upd.get("auto_update", False))
    raw_upd_hours = _safe_int(upd.get("check_interval_hours"), 24, 1, 720)
    if raw_upd_hours <= 48:
        upd["check_interval_hours"] = 24
    elif raw_upd_hours <= 336:
        upd["check_interval_hours"] = 168
    else:
        upd["check_interval_hours"] = 720
    upd["auto_update_window_only"] = bool(upd.get("auto_update_window_only", False))

    return merged


class ConfigStore:
    """Thread/async-friendly JSON config persistence."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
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

    def get_session_secret(self) -> str:
        """Fast lock-protected read of the session secret without deep-copying config."""
        with self._lock:
            return str(self._config["auth"]["session_secret"])

    def get(self, mask_secrets: bool = False) -> dict[str, Any]:
        with self._lock:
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
        with self._lock:
            src = self._config["source"]
            email = os.environ.get("NIXPLAY_USERNAME") or src.get("nixplay_email", "")
            password = os.environ.get("NIXPLAY_PASSWORD") or src.get("nixplay_password", "")
            cookie = os.environ.get("NIXPLAY_COOKIE") or src.get("nixplay_session_cookie", "")
        return email, password, cookie

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        patch = copy.deepcopy(patch)
        # Never allow external config PATCH/PUT to overwrite auth hashes directly
        patch.pop("auth", None)
        with self._lock:
            if isinstance(patch.get("source"), dict):
                if patch["source"].get("nixplay_password") == "********":
                    patch["source"]["nixplay_password"] = self._config["source"].get("nixplay_password", "")
                if patch["source"].get("nixplay_session_cookie") == "********":
                    patch["source"]["nixplay_session_cookie"] = self._config["source"].get("nixplay_session_cookie", "")
            updated = sanitize_config(_deep_merge(self._config, patch))
            self._config = updated
            self._save(updated)
            return copy.deepcopy(self._config)

    def set_password(self, new_password: str) -> None:
        pw_hash = hash_password(new_password)
        with self._lock:
            self._config["auth"]["password_hash"] = pw_hash
            self._config["auth"]["is_default_password"] = False
            self._save(self._config)
