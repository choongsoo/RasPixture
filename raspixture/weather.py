"""Free/open-source weather and air quality fetcher with disk caching."""

from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger("raspixture.weather")

USER_AGENT = "RasPixture/1.0 (Raspberry Pi Photo Frame; +https://github.com/choongsoo/RasPixture)"

PROVIDER_LABELS = {
    "open-meteo": "Open-Meteo",
    "met-no": "MET Norway",
    "nws": "NOAA / NWS",
    "wttr": "wttr.in",
}

US_STATES = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas",
    "ca": "california", "co": "colorado", "ct": "connecticut", "de": "delaware",
    "dc": "district of columbia", "fl": "florida", "ga": "georgia", "hi": "hawaii",
    "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa",
    "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine",
    "md": "maryland", "ma": "massachusetts", "mi": "michigan", "mn": "minnesota",
    "ms": "mississippi", "mo": "missouri", "mt": "montana", "ne": "nebraska",
    "nv": "nevada", "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico",
    "ny": "new york", "nc": "north carolina", "nd": "north dakota", "oh": "ohio",
    "ok": "oklahoma", "or": "oregon", "pa": "pennsylvania", "ri": "rhode island",
    "sc": "south carolina", "sd": "south dakota", "tn": "tennessee", "tx": "texas",
    "ut": "utah", "vt": "vermont", "va": "virginia", "wa": "washington",
    "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming",
}


def classify_us_aqi(aqi: int | float | None) -> tuple[str, str]:
    """Return (label, css_level) for a US AQI value."""
    if aqi is None:
        return ("", "")
    v = int(round(float(aqi)))
    if v <= 50:
        return ("Good", "good")
    if v <= 100:
        return ("Moderate", "moderate")
    if v <= 150:
        return ("Sensitive", "usg")
    if v <= 200:
        return ("Unhealthy", "unhealthy")
    if v <= 300:
        return ("Very Unhealthy", "very-unhealthy")
    return ("Hazardous", "hazardous")


def map_wmo_code(code: int | None, is_day: bool = True) -> tuple[str, str]:
    """Map WMO weather interpretation code to (canonical_icon, condition_text)."""
    c = int(code) if code is not None else -1
    if c == 0:
        return ("clear-day" if is_day else "clear-night", "Clear")
    if c == 1:
        return ("clear-day" if is_day else "clear-night", "Mostly Clear")
    if c == 2:
        return ("partly-cloudy-day" if is_day else "partly-cloudy-night", "Partly Cloudy")
    if c == 3:
        return ("cloudy", "Overcast")
    if c in (45, 48):
        return ("fog", "Foggy")
    if c in (51, 53, 55, 56, 57):
        return ("drizzle", "Drizzle")
    if c in (61, 63, 65, 66, 67, 80, 81, 82):
        label = "Heavy Rain" if c in (65, 82) else "Light Rain" if c in (61, 80) else "Rain"
        return ("rain", label)
    if c in (71, 73, 75, 77, 85, 86):
        label = "Heavy Snow" if c in (75, 86) else "Snow"
        return ("snow", label)
    if c in (95, 96, 99):
        return ("thunderstorm", "Thunderstorm")
    return ("partly-cloudy-day" if is_day else "partly-cloudy-night", "Cloudy")


def map_metno_symbol(symbol: str | None) -> tuple[str, str]:
    """Map MET Norway symbol_code to (canonical_icon, condition_text)."""
    s = (symbol or "").lower()
    is_night = s.endswith("_night")
    base = re.sub(r"_(day|night|polartwilight)$", "", s)
    if "thunder" in base:
        return ("thunderstorm", "Thunderstorm")
    if "snow" in base or "sleet" in base:
        return ("snow", "Snow" if "snow" in base else "Sleet")
    if "rain" in base:
        if "light" in base:
            return ("drizzle", "Light Rain")
        if "heavy" in base:
            return ("rain", "Heavy Rain")
        return ("rain", "Rain")
    if "fog" in base:
        return ("fog", "Foggy")
    if base == "cloudy":
        return ("cloudy", "Cloudy")
    if base in ("partlycloudy", "fair"):
        return (
            "partly-cloudy-night" if is_night else "partly-cloudy-day",
            "Partly Cloudy" if base == "partlycloudy" else "Fair",
        )
    if base == "clearsky":
        return ("clear-night" if is_night else "clear-day", "Clear")
    return ("cloudy", base.replace("_", " ").title() or "Cloudy")


def map_text_condition(text: str | None, is_day: bool = True) -> str:
    """Map free-text weather description (e.g. NOAA/NWS or wttr) to a canonical icon."""
    t = (text or "").lower()
    if any(k in t for k in ("thunder", "t-storm", "lightning", "storm")):
        return "thunderstorm"
    if any(k in t for k in ("snow", "blizzard", "flurr", "sleet", "ice", "freezing")):
        return "snow"
    if any(k in t for k in ("drizzle", "sprinkle")):
        return "drizzle"
    if any(k in t for k in ("rain", "shower", "downpour")):
        return "rain"
    if any(k in t for k in ("fog", "mist", "haze", "smoke")):
        return "fog"
    if any(k in t for k in ("overcast", "mostly cloudy", "cloudy")):
        if "partly" in t:
            return "partly-cloudy-day" if is_day else "partly-cloudy-night"
        return "cloudy"
    if any(k in t for k in ("partly", "few clouds", "scattered")):
        return "partly-cloudy-day" if is_day else "partly-cloudy-night"
    if any(k in t for k in ("sunny", "clear", "fair")):
        return "clear-day" if is_day else "clear-night"
    return "partly-cloudy-day" if is_day else "partly-cloudy-night"


def _c_to_f(val: float) -> float:
    return (val * 9.0 / 5.0) + 32.0


def _f_to_c(val: float) -> float:
    return (val - 32.0) * 5.0 / 9.0


def _ms_to_mph(val: float) -> float:
    return val * 2.236936


def _ms_to_kmh(val: float) -> float:
    return val * 3.6


def _mph_to_kmh(val: float) -> float:
    return val * 1.609344


def _round_opt(val: float | int | None) -> int | None:
    if val is None:
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _parse_nws_wind_mph(wind_str: str | None) -> float | None:
    if not wind_str:
        return None
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", str(wind_str))]
    if not nums:
        return None
    return max(nums)


class WeatherService:
    """Fetches, normalizes, and caches weather + air quality from free open-source APIs."""

    def __init__(
        self,
        cache_path: Path,
        session: requests.Session | None = None,
        timeout: int = 15,
    ) -> None:
        self.cache_path = cache_path
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.session.headers.setdefault("Accept", "application/json")
        self._lock = threading.Lock()
        self._geo_cache: dict[str, dict[str, Any]] = {}
        self.last_error: str | None = None
        self.snapshot: dict[str, Any] | None = self._load_cache()

    def _load_cache(self) -> dict[str, Any] | None:
        if not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "current" in data:
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return None

    def _save_cache(self, data: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(self.cache_path)

    def state_payload(self) -> dict[str, Any]:
        return {
            "snapshot": self.snapshot,
            "last_error": self.last_error,
        }

    def geocode_location(self, query: str) -> dict[str, Any]:
        """Resolve a city/ZIP/lat,lon string into {name, latitude, longitude}."""
        raw = (query or "").strip()
        if not raw:
            raise ValueError("Weather location is required.")

        coord_match = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", raw)
        if coord_match:
            lat = float(coord_match.group(1))
            lon = float(coord_match.group(2))
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                raise ValueError("Coordinates out of range (latitude -90..90, longitude -180..180).")
            return {
                "name": f"{lat:.2f}, {lon:.2f}",
                "latitude": lat,
                "longitude": lon,
            }

        cache_key = raw.lower()
        with self._lock:
            cached_geo = self._geo_cache.get(cache_key)
        if cached_geo is not None:
            return dict(cached_geo)

        def _query_open_meteo_geo(name: str, count: int = 8) -> list[dict[str, Any]]:
            resp = self.session.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": name, "count": count, "language": "en", "format": "json"},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results") if isinstance(payload, dict) else None
            return results if isinstance(results, list) else []

        results = _query_open_meteo_geo(raw, count=5)
        qualifier = ""
        if not results and "," in raw:
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            if parts:
                results = _query_open_meteo_geo(parts[0], count=10)
                if len(parts) > 1:
                    qualifier = parts[1].lower()

        if not results:
            raise ValueError(f"Could not find location '{raw}'. Try 'City, State', 'City, Country', or 'lat,lon'.")

        chosen = results[0]
        if qualifier:
            expanded = US_STATES.get(qualifier, qualifier)
            for cand in results:
                admin1 = str(cand.get("admin1") or "").lower()
                country = str(cand.get("country") or "").lower()
                cc = str(cand.get("country_code") or "").lower()
                if qualifier in (admin1, country, cc) or expanded == admin1 or expanded == country:
                    chosen = cand
                    break

        display_parts = [str(chosen.get("name") or raw)]
        if chosen.get("admin1") and str(chosen["admin1"]).lower() != display_parts[0].lower():
            display_parts.append(str(chosen["admin1"]))
        elif chosen.get("country"):
            display_parts.append(str(chosen["country"]))

        resolved = {
            "name": ", ".join(display_parts),
            "latitude": float(chosen["latitude"]),
            "longitude": float(chosen["longitude"]),
        }
        with self._lock:
            self._geo_cache[cache_key] = resolved
        return dict(resolved)

    def _fetch_air_quality(self, lat: float, lon: float) -> tuple[int | None, dict[str, int]]:
        """Fetch current US AQI and up to 5 days of daily max US AQI from Open-Meteo Air Quality."""
        try:
            resp = self.session.get(
                "https://air-quality-api.open-meteo.com/v1/air-quality",
                params={
                    "latitude": f"{lat:.4f}",
                    "longitude": f"{lon:.4f}",
                    "current": "us_aqi",
                    "hourly": "us_aqi",
                    "forecast_days": 5,
                    "timezone": "auto",
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            cur_aqi = _round_opt((data.get("current") or {}).get("us_aqi"))
            daily_buckets: dict[str, list[float]] = defaultdict(list)
            hourly = data.get("hourly") or {}
            times = hourly.get("time") or []
            values = hourly.get("us_aqi") or []
            for t_str, val in zip(times, values):
                if val is None or not isinstance(t_str, str) or len(t_str) < 10:
                    continue
                daily_buckets[t_str[:10]].append(float(val))
            daily_max = {day: int(round(max(vals))) for day, vals in daily_buckets.items() if vals}
            return cur_aqi, daily_max
        except Exception as exc:
            logger.warning("Air quality lookup failed (continuing without AQI): %s", exc)
            return None, {}

    def _fetch_open_meteo(
        self, lat: float, lon: float, units: str, forecast_days: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        is_imp = units == "imperial"
        resp = self.session.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,is_day",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,wind_speed_10m_max,relative_humidity_2m_mean",
                "temperature_unit": "fahrenheit" if is_imp else "celsius",
                "wind_speed_unit": "mph" if is_imp else "kmh",
                "forecast_days": min(8, max(2, forecast_days + 1)),
                "timezone": "auto",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()

        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        dates = daily.get("time") or []
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        codes = daily.get("weather_code") or []
        winds = daily.get("wind_speed_10m_max") or []
        humids = daily.get("relative_humidity_2m_mean") or []

        is_day = bool(cur.get("is_day", 1))
        cur_icon, cur_cond = map_wmo_code(cur.get("weather_code"), is_day=is_day)
        current_obj = {
            "temp": _round_opt(cur.get("temperature_2m")),
            "high": _round_opt(highs[0]) if highs else None,
            "low": _round_opt(lows[0]) if lows else None,
            "condition": cur_cond,
            "icon": cur_icon,
            "wind_speed": _round_opt(cur.get("wind_speed_10m")),
            "humidity": _round_opt(cur.get("relative_humidity_2m")),
            "aqi": None,
            "aqi_category": "",
            "aqi_level": "",
        }

        forecast_list: list[dict[str, Any]] = []
        for idx in range(1, min(len(dates), forecast_days + 1)):
            f_icon, f_cond = map_wmo_code(codes[idx] if idx < len(codes) else None, is_day=True)
            forecast_list.append(
                {
                    "date": str(dates[idx]),
                    "high": _round_opt(highs[idx]) if idx < len(highs) else None,
                    "low": _round_opt(lows[idx]) if idx < len(lows) else None,
                    "condition": f_cond,
                    "icon": f_icon,
                    "wind_speed": _round_opt(winds[idx]) if idx < len(winds) else None,
                    "humidity": _round_opt(humids[idx]) if idx < len(humids) else None,
                    "aqi": None,
                    "aqi_category": "",
                    "aqi_level": "",
                }
            )
        return current_obj, forecast_list

    def _fetch_met_no(
        self, lat: float, lon: float, units: str, forecast_days: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        is_imp = units == "imperial"
        resp = self.session.get(
            "https://api.met.no/weatherapi/locationforecast/2.0/compact",
            params={"lat": f"{lat:.4f}", "lon": f"{lon:.4f}"},
            headers={"User-Agent": USER_AGENT},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        series = (data.get("properties") or {}).get("timeseries") or []
        if not series:
            raise RuntimeError("MET Norway returned an empty forecast timeseries.")

        def _conv_temp(c_val: float | None) -> int | None:
            if c_val is None:
                return None
            return _round_opt(_c_to_f(c_val) if is_imp else c_val)

        def _conv_wind(ms_val: float | None) -> int | None:
            if ms_val is None:
                return None
            return _round_opt(_ms_to_mph(ms_val) if is_imp else _ms_to_kmh(ms_val))

        first = series[0]
        f_data = first.get("data") or {}
        inst = (f_data.get("instant") or {}).get("details") or {}
        cur_sym = (
            ((f_data.get("next_1_hours") or {}).get("summary") or {}).get("symbol_code")
            or ((f_data.get("next_6_hours") or {}).get("summary") or {}).get("symbol_code")
            or ((f_data.get("next_12_hours") or {}).get("summary") or {}).get("symbol_code")
        )
        cur_icon, cur_cond = map_metno_symbol(cur_sym)

        by_day: dict[str, dict[str, list[Any]]] = defaultdict(
            lambda: {"temps": [], "winds": [], "humids": [], "symbols": []}
        )
        for entry in series:
            t_str = str(entry.get("time") or "")
            if len(t_str) < 10:
                continue
            day = t_str[:10]
            ed = entry.get("data") or {}
            det = (ed.get("instant") or {}).get("details") or {}
            if det.get("air_temperature") is not None:
                by_day[day]["temps"].append(float(det["air_temperature"]))
            if det.get("wind_speed") is not None:
                by_day[day]["winds"].append(float(det["wind_speed"]))
            if det.get("relative_humidity") is not None:
                by_day[day]["humids"].append(float(det["relative_humidity"]))
            sym = (
                ((ed.get("next_6_hours") or {}).get("summary") or {}).get("symbol_code")
                or ((ed.get("next_1_hours") or {}).get("summary") or {}).get("symbol_code")
                or ((ed.get("next_12_hours") or {}).get("summary") or {}).get("symbol_code")
            )
            if sym:
                by_day[day]["symbols"].append(str(sym))

        sorted_days = sorted(by_day.keys())
        today_key = sorted_days[0]
        today_temps = by_day[today_key]["temps"]

        current_obj = {
            "temp": _conv_temp(inst.get("air_temperature")),
            "high": _conv_temp(max(today_temps)) if today_temps else None,
            "low": _conv_temp(min(today_temps)) if today_temps else None,
            "condition": cur_cond,
            "icon": cur_icon,
            "wind_speed": _conv_wind(inst.get("wind_speed")),
            "humidity": _round_opt(inst.get("relative_humidity")),
            "aqi": None,
            "aqi_category": "",
            "aqi_level": "",
        }

        forecast_list: list[dict[str, Any]] = []
        for day in sorted_days[1 : 1 + forecast_days]:
            bucket = by_day[day]
            syms = [re.sub(r"_(day|night|polartwilight)$", "", s) for s in bucket["symbols"]]
            dominant_sym = Counter(syms).most_common(1)[0][0] if syms else "cloudy"
            f_icon, f_cond = map_metno_symbol(f"{dominant_sym}_day")
            forecast_list.append(
                {
                    "date": day,
                    "high": _conv_temp(max(bucket["temps"])) if bucket["temps"] else None,
                    "low": _conv_temp(min(bucket["temps"])) if bucket["temps"] else None,
                    "condition": f_cond,
                    "icon": f_icon,
                    "wind_speed": _conv_wind(max(bucket["winds"])) if bucket["winds"] else None,
                    "humidity": _round_opt(sum(bucket["humids"]) / len(bucket["humids"])) if bucket["humids"] else None,
                    "aqi": None,
                    "aqi_category": "",
                    "aqi_level": "",
                }
            )
        return current_obj, forecast_list

    def _fetch_nws(
        self, lat: float, lon: float, units: str, forecast_days: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        is_imp = units == "imperial"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
        pt_resp = self.session.get(
            f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}",
            headers=headers,
            timeout=self.timeout,
        )
        if pt_resp.status_code == 404:
            raise ValueError(
                "NOAA / NWS only covers United States locations. Choose Open-Meteo or MET Norway for international locations."
            )
        pt_resp.raise_for_status()
        props = (pt_resp.json() or {}).get("properties") or {}
        fc_url = props.get("forecast")
        hr_url = props.get("forecastHourly")
        if not fc_url:
            raise RuntimeError("NOAA / NWS did not return a forecast URL for this location.")

        def _conv_f(val: float | int | None) -> int | None:
            if val is None:
                return None
            return _round_opt(float(val) if is_imp else _f_to_c(float(val)))

        def _conv_mph(val: float | None) -> int | None:
            if val is None:
                return None
            return _round_opt(val if is_imp else _mph_to_kmh(val))

        fc_resp = self.session.get(fc_url, headers=headers, timeout=self.timeout)
        fc_resp.raise_for_status()
        periods = ((fc_resp.json() or {}).get("properties") or {}).get("periods") or []

        cur_period: dict[str, Any] = periods[0] if periods else {}
        if hr_url:
            try:
                hr_resp = self.session.get(hr_url, headers=headers, timeout=self.timeout)
                if hr_resp.status_code == 200:
                    hr_periods = ((hr_resp.json() or {}).get("properties") or {}).get("periods") or []
                    if hr_periods:
                        cur_period = hr_periods[0]
            except Exception:
                pass

        by_day: dict[str, dict[str, Any]] = {}
        for p in periods:
            day = str(p.get("startTime") or "")[:10]
            if len(day) != 10:
                continue
            entry = by_day.setdefault(
                day,
                {"temps": [], "winds": [], "humids": [], "day_cond": None, "any_cond": None},
            )
            temp_val = p.get("temperature")
            if temp_val is not None:
                temp_f = float(temp_val) if str(p.get("temperatureUnit", "F")).upper() == "F" else _c_to_f(float(temp_val))
                entry["temps"].append(temp_f)
            w_mph = _parse_nws_wind_mph(p.get("windSpeed"))
            if w_mph is not None:
                entry["winds"].append(w_mph)
            rh = (p.get("relativeHumidity") or {}).get("value")
            if rh is not None:
                entry["humids"].append(float(rh))
            sf = str(p.get("shortForecast") or "").strip()
            if sf:
                if p.get("isDaytime") and not entry["day_cond"]:
                    entry["day_cond"] = sf
                if not entry["any_cond"]:
                    entry["any_cond"] = sf

        sorted_days = sorted(by_day.keys())
        today_bucket = by_day[sorted_days[0]] if sorted_days else {"temps": []}
        cur_temp_raw = cur_period.get("temperature")
        if cur_temp_raw is not None:
            cur_temp_f = float(cur_temp_raw) if str(cur_period.get("temperatureUnit", "F")).upper() == "F" else _c_to_f(float(cur_temp_raw))
        else:
            cur_temp_f = None
        cur_cond = str(cur_period.get("shortForecast") or "Clear").strip()
        cur_is_day = bool(cur_period.get("isDaytime", True))
        cur_rh = (cur_period.get("relativeHumidity") or {}).get("value")
        cur_wind_mph = _parse_nws_wind_mph(cur_period.get("windSpeed"))

        current_obj = {
            "temp": _conv_f(cur_temp_f),
            "high": _conv_f(max(today_bucket["temps"])) if today_bucket["temps"] else None,
            "low": _conv_f(min(today_bucket["temps"])) if today_bucket["temps"] else None,
            "condition": cur_cond,
            "icon": map_text_condition(cur_cond, is_day=cur_is_day),
            "wind_speed": _conv_mph(cur_wind_mph),
            "humidity": _round_opt(cur_rh),
            "aqi": None,
            "aqi_category": "",
            "aqi_level": "",
        }

        forecast_list: list[dict[str, Any]] = []
        for day in sorted_days[1 : 1 + forecast_days]:
            bucket = by_day[day]
            cond = bucket["day_cond"] or bucket["any_cond"] or "Clear"
            forecast_list.append(
                {
                    "date": day,
                    "high": _conv_f(max(bucket["temps"])) if bucket["temps"] else None,
                    "low": _conv_f(min(bucket["temps"])) if bucket["temps"] else None,
                    "condition": cond,
                    "icon": map_text_condition(cond, is_day=True),
                    "wind_speed": _conv_mph(max(bucket["winds"])) if bucket["winds"] else None,
                    "humidity": _round_opt(sum(bucket["humids"]) / len(bucket["humids"])) if bucket["humids"] else None,
                    "aqi": None,
                    "aqi_category": "",
                    "aqi_level": "",
                }
            )
        return current_obj, forecast_list

    def _fetch_wttr(
        self, lat: float, lon: float, units: str, forecast_days: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        is_imp = units == "imperial"
        target = f"{lat:.4f},{lon:.4f}"
        resp = self.session.get(
            f"https://wttr.in/{target}",
            params={"format": "j1"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        cur_list = data.get("current_condition") or []
        days_list = data.get("weather") or []
        if not cur_list:
            raise RuntimeError("wttr.in returned empty weather data.")

        c0 = cur_list[0]
        desc_list = c0.get("weatherDesc") or []
        cur_cond = str((desc_list[0] if desc_list else {}).get("value") or "Clear").strip()
        today_w = days_list[0] if days_list else {}

        current_obj = {
            "temp": _round_opt(c0.get("temp_F" if is_imp else "temp_C")),
            "high": _round_opt(today_w.get("maxtempF" if is_imp else "maxtempC")),
            "low": _round_opt(today_w.get("mintempF" if is_imp else "mintempC")),
            "condition": cur_cond,
            "icon": map_text_condition(cur_cond, is_day=True),
            "wind_speed": _round_opt(c0.get("windspeedMiles" if is_imp else "windspeedKmph")),
            "humidity": _round_opt(c0.get("humidity")),
            "aqi": None,
            "aqi_category": "",
            "aqi_level": "",
        }

        forecast_list: list[dict[str, Any]] = []
        for day_obj in days_list[1 : 1 + forecast_days]:
            hourly = day_obj.get("hourly") or []
            mid = hourly[len(hourly) // 2] if hourly else {}
            h_desc = mid.get("weatherDesc") or []
            cond = str((h_desc[0] if h_desc else {}).get("value") or "Clear").strip()
            winds = [
                float(h.get("windspeedMiles" if is_imp else "windspeedKmph"))
                for h in hourly
                if h.get("windspeedMiles" if is_imp else "windspeedKmph") is not None
            ]
            humids = [float(h["humidity"]) for h in hourly if h.get("humidity") is not None]
            forecast_list.append(
                {
                    "date": str(day_obj.get("date") or ""),
                    "high": _round_opt(day_obj.get("maxtempF" if is_imp else "maxtempC")),
                    "low": _round_opt(day_obj.get("mintempF" if is_imp else "mintempC")),
                    "condition": cond,
                    "icon": map_text_condition(cond, is_day=True),
                    "wind_speed": _round_opt(max(winds)) if winds else None,
                    "humidity": _round_opt(sum(humids) / len(humids)) if humids else None,
                    "aqi": None,
                    "aqi_category": "",
                    "aqi_level": "",
                }
            )
        return current_obj, forecast_list

    def fetch(self, weather_cfg: dict[str, Any], save: bool = True) -> dict[str, Any]:
        """Fetch live weather for the given weather config block and optionally persist it."""
        provider = str(weather_cfg.get("provider") or "open-meteo")
        location = str(weather_cfg.get("location") or "").strip()
        units = str(weather_cfg.get("units") or "imperial")
        forecast_days = max(1, min(7, int(weather_cfg.get("forecast_days", 5))))
        cur_fields = weather_cfg.get("current_fields") or {}
        fc_fields = weather_cfg.get("forecast_fields") or {}
        need_aqi = bool(cur_fields.get("air_quality", True) or fc_fields.get("air_quality", False))

        geo = self.geocode_location(location)
        lat = geo["latitude"]
        lon = geo["longitude"]

        if provider == "open-meteo":
            current_obj, forecast_list = self._fetch_open_meteo(lat, lon, units, forecast_days)
        elif provider == "met-no":
            current_obj, forecast_list = self._fetch_met_no(lat, lon, units, forecast_days)
        elif provider == "nws":
            current_obj, forecast_list = self._fetch_nws(lat, lon, units, forecast_days)
        elif provider == "wttr":
            current_obj, forecast_list = self._fetch_wttr(lat, lon, units, forecast_days)
        else:
            raise ValueError(f"Unsupported weather provider: {provider}")

        if need_aqi:
            cur_aqi, daily_aqi = self._fetch_air_quality(lat, lon)
            if cur_aqi is not None:
                cat, lvl = classify_us_aqi(cur_aqi)
                current_obj["aqi"] = cur_aqi
                current_obj["aqi_category"] = cat
                current_obj["aqi_level"] = lvl
            for day_item in forecast_list:
                d_aqi = daily_aqi.get(day_item["date"])
                if d_aqi is not None:
                    cat, lvl = classify_us_aqi(d_aqi)
                    day_item["aqi"] = d_aqi
                    day_item["aqi_category"] = cat
                    day_item["aqi_level"] = lvl

        snapshot = {
            "provider": provider,
            "provider_label": PROVIDER_LABELS.get(provider, provider),
            "location_query": location,
            "location_name": geo["name"],
            "latitude": lat,
            "longitude": lon,
            "units": units,
            "temp_unit": "°F" if units == "imperial" else "°C",
            "wind_unit": "mph" if units == "imperial" else "km/h",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "current": current_obj,
            "forecast": forecast_list,
        }

        if save:
            self.snapshot = snapshot
            self.last_error = None
            self._save_cache(snapshot)

        return snapshot
