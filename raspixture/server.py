"""Aiohttp web server, authentication middleware, WebSocket live updates, and schedulers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import secrets
import socket
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from . import __version__

from .auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    verify_password,
    verify_session_token,
)
from .cache import PhotoCache
from .config import ConfigStore
from .holidays import COUNTRY_LABELS, RELIGION_LABELS, HolidayService
from .power import DisplayPowerController
from .sync import (
    ApplePhotosClient,
    ApplePhotosSource,
    DemoSource,
    GooglePhotosClient,
    GooglePhotosSource,
    LocalFolderSource,
    NixplayClient,
    NixplaySource,
)
from .system_info import RingBufferLogHandler, SystemMonitor, build_display_info, trigger_host_reboot
from .updater import UpdateManager, trigger_service_restart
from .weather import WeatherService

logger = logging.getLogger("raspixture.server")
RASPIXTURE_APP_KEY: web.AppKey["RasPixtureApp"] = web.AppKey("raspixture", object)  # type: ignore[arg-type]

PUBLIC_EXACT_PATHS = {
    "/display",
    "/touch",
    "/login",
    "/logout",
    "/ws",
    "/api/display/state",
    "/api/touch/session",
}
PUBLIC_PREFIXES = ("/photos/",)
NO_CACHE_HTML_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
}


def detect_lan_ips() -> list[str]:
    """Best-effort detection of non-loopback IPv4 addresses for the setup screen."""
    ips: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass

    return sorted(ips)


@web.middleware
async def auth_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    path = request.path
    if path in PUBLIC_EXACT_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES):
        return await handler(request)

    app_inst: RasPixtureApp = request.app[RASPIXTURE_APP_KEY]
    token = request.cookies.get(SESSION_COOKIE_NAME)
    secret = app_inst.config_store.get_session_secret()
    if token and token not in app_inst.revoked_tokens and verify_session_token(token, secret):
        resp = await handler(request)
        # Slide session expiration forward on active requests, but not background polling
        query = getattr(request, "query", None) or {}
        if query.get("poll") != "1":
            refreshed = create_session_token(secret)
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                refreshed,
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                samesite="Lax",
                path="/",
            )
        return resp

    if path.startswith("/api/"):
        return web.json_response({"error": "Authentication required"}, status=401)
    raise web.HTTPFound("/login")


class RasPixtureApp:
    """Coordinates config, auth, photo sync, display power, HTTP API, and WebSockets."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.static_dir = base_dir / "static"
        self.data_dir = base_dir / "data"
        self.config_store = ConfigStore(self.data_dir / "config.json")
        self.cache = PhotoCache(self.data_dir / "index.db", self.data_dir / "cache")
        self.power = DisplayPowerController()
        self.monitor = SystemMonitor(self.data_dir)
        self.weather = WeatherService(self.data_dir / "weather_cache.json")
        self.holidays = HolidayService(self.data_dir / "holidays_cache.json")
        self.updater = UpdateManager(self.base_dir, self.data_dir)
        self.log_handler = self._attach_log_handler()

        self.websockets: set[web.WebSocketResponse] = set()
        self.revoked_tokens: set[str] = set()
        self.server_boot_id: str = secrets.token_hex(8)
        self.display_client_info: dict[str, Any] = {
            "ui_version": None,
            "outdated": False,
            "last_seen_at": None,
        }
        self.sync_trigger = asyncio.Event()
        self.sync_lock = asyncio.Lock()
        self.weather_trigger = asyncio.Event()
        self.weather_lock = asyncio.Lock()
        self.update_trigger = asyncio.Event()
        self.update_lock = asyncio.Lock()
        self._weather_force_refresh = False
        self.sync_status: dict[str, Any] = {
            "state": "idle",
            "phase": "idle",
            "trigger": "startup",
            "current": 0,
            "total": 0,
            "percent": 0,
            "message": "",
            "last_sync_at": None,
            "last_result": None,
            "last_error": None,
        }
        self.sync_history: deque[dict[str, Any]] = deque(maxlen=25)
        self._next_sync_trigger: str = "startup"
        self.now_playing: dict[str, Any] = {
            "state": "waiting",
            "item": None,
            "updated_at": None,
        }
        self.live_display_info: dict[str, Any] | None = None
        self._lan_ips_cache: tuple[float, list[str]] | None = None
        self._image_sem = asyncio.Semaphore(2)
        self._bg_tasks: list[asyncio.Task[Any]] = []

    def build_web_app(self) -> web.Application:
        app = web.Application(middlewares=[auth_middleware])
        app[RASPIXTURE_APP_KEY] = self

        # Public kiosk & auth routes
        app.router.add_get("/display", self.handle_display_page)
        app.router.add_get("/touch", self.handle_touch_page)
        app.router.add_get("/api/display/state", self.handle_display_state)
        app.router.add_post("/api/touch/session", self.handle_touch_session)
        app.router.add_get("/photos/thumb/{filename}", self.handle_photo_thumb)
        app.router.add_get("/photos/blur/{filename}", self.handle_photo_blur)
        app.router.add_get("/photos/{filename}", self.handle_photo)
        app.router.add_get("/ws", self.handle_ws)
        app.router.add_get("/login", self.handle_login_page)
        app.router.add_post("/login", self.handle_login_submit)
        app.router.add_post("/logout", self.handle_logout)

        # Authenticated remote admin routes
        app.router.add_get("/", self.handle_admin_page)
        app.router.add_get("/api/config", self.handle_get_config)
        app.router.add_put("/api/config", self.handle_put_config)
        app.router.add_get("/api/status", self.handle_get_status)
        app.router.add_get("/api/playlist", self.handle_get_playlist)
        app.router.add_post("/api/sync", self.handle_post_sync)
        app.router.add_post("/api/sync/history/clear", self.handle_clear_sync_history)
        app.router.add_post("/api/power", self.handle_post_power)
        app.router.add_post("/api/display/command", self.handle_display_command)
        app.router.add_post("/api/auth/password", self.handle_change_password)
        app.router.add_post("/api/auth/keepalive", self.handle_keepalive)
        app.router.add_post("/api/nixplay/test", self.handle_test_nixplay)
        app.router.add_post("/api/google-photos/test", self.handle_test_google_photos)
        app.router.add_post("/api/apple-photos/test", self.handle_test_apple_photos)
        app.router.add_get("/api/weather", self.handle_get_weather)
        app.router.add_post("/api/weather/refresh", self.handle_refresh_weather)
        app.router.add_post("/api/weather/test", self.handle_test_weather)
        app.router.add_get("/api/holidays", self.handle_get_holidays)
        app.router.add_get("/api/update/status", self.handle_get_update_status)
        app.router.add_post("/api/update/check", self.handle_check_update)
        app.router.add_post("/api/update/install", self.handle_install_update)
        app.router.add_get("/api/system", self.handle_get_system)
        app.router.add_post("/api/system/reboot", self.handle_reboot)
        app.router.add_post("/api/logs/clear", self.handle_clear_logs)

        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        return app

    def _attach_log_handler(self) -> RingBufferLogHandler:
        rp_logger = logging.getLogger("raspixture")
        for existing in rp_logger.handlers:
            if isinstance(existing, RingBufferLogHandler):
                return existing
        handler = RingBufferLogHandler(maxlen=500)
        handler.setFormatter(logging.Formatter("%(message)s"))
        rp_logger.addHandler(handler)
        if rp_logger.level == logging.NOTSET:
            rp_logger.setLevel(logging.INFO)
        return handler

    async def _on_startup(self, app: web.Application) -> None:
        logger.info("RasPixture starting up (source=%s)", self.config_store.get()["source"]["mode"])
        self.power.apply(self.config_store.get()["display_power"], force=True)
        # Warm host display detection & holiday cache off the event loop so status/WS calls stay instant
        self._bg_tasks.append(asyncio.create_task(asyncio.to_thread(self.monitor.detect_display_info)))
        self._bg_tasks.append(asyncio.create_task(self._warm_holidays_bg()))
        # Start sync in background so the HTTP server binds and serves the Web UI immediately
        self._bg_tasks.append(asyncio.create_task(self._sync_loop()))
        self._bg_tasks.append(asyncio.create_task(self._power_loop()))
        self._bg_tasks.append(asyncio.create_task(self._weather_loop()))
        self._bg_tasks.append(asyncio.create_task(self._updater_loop()))

    async def _on_cleanup(self, app: web.Application) -> None:
        for task in self._bg_tasks:
            task.cancel()
        await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for ws in list(self.websockets):
            await ws.close()
        for svc in (self.weather, self.holidays, self.updater):
            try:
                svc.session.close()
            except Exception:
                pass

    async def _sync_loop(self) -> None:
        await asyncio.sleep(0.05)
        while True:
            self.sync_trigger.clear()
            await self.run_sync_once()
            if self.sync_trigger.is_set():
                continue
            cfg = self.config_store.get()
            interval_secs = max(300, int(cfg["source"]["sync_interval_minutes"]) * 60)
            try:
                await asyncio.wait_for(self.sync_trigger.wait(), timeout=interval_secs)
            except asyncio.TimeoutError:
                self._next_sync_trigger = "scheduled"

    async def _power_loop(self) -> None:
        while True:
            await asyncio.sleep(20)
            dp_cfg = self.config_store.get()["display_power"]
            prev = self.power.current_state
            status = await asyncio.to_thread(self.power.apply, dp_cfg)
            if status["is_on"] != prev:
                await self.broadcast({"type": "power", "power": status})

    def _weather_cache_is_fresh(self, w_cfg: dict[str, Any]) -> bool:
        snap = self.weather.snapshot
        if not snap:
            return False
        if (
            snap.get("provider") != w_cfg.get("provider")
            or str(snap.get("location_query", "")).strip().lower() != str(w_cfg.get("location", "")).strip().lower()
            or snap.get("units") != w_cfg.get("units")
        ):
            return False
        if len(snap.get("forecast") or []) < int(w_cfg.get("forecast_days", 5)) and w_cfg.get("provider") != "wttr":
            return False
        fetched_at = snap.get("fetched_at")
        if not fetched_at:
            return False
        try:
            dt = datetime.fromisoformat(str(fetched_at))
            age_secs = (datetime.now(timezone.utc) - dt).total_seconds()
            interval_secs = max(3600, min(14400, int(w_cfg.get("refresh_interval_hours", 1)) * 3600))
            return age_secs < interval_secs
        except ValueError:
            return False

    async def _weather_loop(self) -> None:
        await asyncio.sleep(0.15)
        while True:
            self.weather_trigger.clear()
            cfg = self.config_store.get()
            w_cfg = cfg["weather"]
            interval_secs = max(3600, min(14400, int(w_cfg.get("refresh_interval_hours", 1)) * 3600))
            if w_cfg.get("enabled") and w_cfg.get("location", "").strip():
                if self._weather_force_refresh or not self._weather_cache_is_fresh(w_cfg):
                    self._weather_force_refresh = False
                    await self.run_weather_refresh_once()
            if self.weather_trigger.is_set():
                continue
            try:
                await asyncio.wait_for(self.weather_trigger.wait(), timeout=interval_secs)
            except asyncio.TimeoutError:
                pass

    async def run_weather_refresh_once(self) -> dict[str, Any]:
        if self.weather_lock.locked():
            return self.weather.state_payload()

        async with self.weather_lock:
            cfg = self.config_store.get()
            w_cfg = cfg["weather"]
            if not (w_cfg.get("enabled") and w_cfg.get("location", "").strip()):
                return self.weather.state_payload()
            try:
                snap = await asyncio.to_thread(self.weather.fetch, w_cfg, True)
                logger.info(
                    "Weather updated (%s, %s): %s%s",
                    snap.get("provider"),
                    snap.get("location_name"),
                    (snap.get("current") or {}).get("temp"),
                    snap.get("temp_unit"),
                )
            except Exception as exc:
                logger.warning("Weather refresh failed: %s", exc)
                self.weather.last_error = str(exc)

            payload = self.weather.state_payload()
            await self.broadcast({"type": "weather", "weather_data": payload})
            return payload

    def current_holidays(self, allow_network: bool = False) -> list[dict[str, Any]]:
        cal = self.config_store.get()["calendar"]
        if not cal.get("holidays_enabled"):
            return []
        countries = cal.get("holiday_countries") or []
        religions = cal.get("holiday_religions") or []
        if not countries and not religions:
            return []
        now_year = datetime.now().year
        years = [now_year, now_year + 1] if datetime.now().month == 12 else [now_year]
        items: list[dict[str, Any]] = []
        for y in years:
            items.extend(
                self.holidays.get_holidays(
                    y, countries=countries, religions=religions, allow_network=allow_network
                )
            )
        return items

    async def _warm_holidays_bg(self) -> None:
        cal = self.config_store.get()["calendar"]
        if not cal.get("holidays_enabled") or not (cal.get("holiday_countries") or []):
            return
        try:
            items = await asyncio.to_thread(self.current_holidays, True)
            await self.broadcast({"type": "holidays", "holidays": items})
        except Exception as exc:
            logger.debug("Holiday warmup skipped: %s", exc)

    async def _updater_loop(self) -> None:
        await asyncio.sleep(3.0)
        while True:
            cfg = self.config_store.get()
            upd_cfg = cfg["updater"]
            interval_secs = max(24 * 3600, min(720 * 3600, int(upd_cfg.get("check_interval_hours", 24)) * 3600))
            if upd_cfg.get("auto_check") and self.updater.effective_repo(upd_cfg):
                res = await self.run_update_check(upd_cfg)
                if upd_cfg.get("auto_update") and res.get("update_available"):
                    sleep_only = bool(upd_cfg.get("auto_update_window_only", False))
                    screen_on = bool(self.power.status(cfg["display_power"]).get("is_on", True))
                    if not sleep_only or not screen_on:
                        logger.info("Auto-update triggered for %s", (res.get("latest") or {}).get("display"))
                        try:
                            await self.run_update_install(upd_cfg)
                        except Exception as exc:
                            logger.warning("Auto-update failed: %s", exc)
            self.update_trigger.clear()
            try:
                await asyncio.wait_for(self.update_trigger.wait(), timeout=interval_secs)
            except asyncio.TimeoutError:
                pass

    async def run_update_check(self, upd_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = upd_cfg or self.config_store.get()["updater"]
        if self.update_lock.locked():
            return self.updater.status_payload(cfg)
        async with self.update_lock:
            res = await asyncio.to_thread(self.updater.check, cfg)
            await self.broadcast({"type": "update", "update": res})
            return res

    async def run_update_install(self, upd_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = upd_cfg or self.config_store.get()["updater"]
        if self.update_lock.locked():
            return {"ok": False, "error": "An update operation is already in progress.", "status": self.updater.status_payload(cfg)}

        loop = asyncio.get_running_loop()

        def _on_progress(snap: dict[str, Any]) -> None:
            loop.call_soon_threadsafe(
                lambda s=dict(snap): asyncio.create_task(self.broadcast({"type": "update", "update": s}))
            )

        async with self.update_lock:
            result = await asyncio.to_thread(self.updater.install, cfg, _on_progress)
            await self.broadcast({"type": "update", "update": result["status"]})

            restarting = False
            restart_msg = "Update installed! Restart RasPixture to load the new version."
            if platform.system() == "Linux":
                self.updater.state["status"] = "restarting"
                self.updater.state["message"] = "Update installed! Restarting RasPixture..."
                await self.broadcast(
                    {
                        "type": "system_updating",
                        "message": "Update installed! Restarting RasPixture...",
                        "update": self.updater.status_payload(cfg),
                    }
                )
                restarting = True
                restart_msg = "Update installed! Restarting RasPixture..."

                async def _delayed_restart() -> None:
                    await asyncio.sleep(0.9)
                    ok, msg = await asyncio.to_thread(trigger_service_restart)
                    if ok and "Exiting cleanly" in msg:
                        os._exit(0)
                    if not ok:
                        logger.warning("Automatic restart after update unavailable: %s", msg)

                asyncio.create_task(_delayed_restart())

            return {
                "ok": True,
                "restarting": restarting,
                "message": restart_msg,
                "installed": result["installed"],
                "deps_updated": result["deps_updated"],
                "status": self.updater.status_payload(cfg),
            }

    async def run_sync_once(self, trigger: str | None = None) -> dict[str, Any]:
        if self.sync_lock.locked():
            return self.sync_status

        async with self.sync_lock:
            eff_trigger = trigger or self._next_sync_trigger or "scheduled"
            self._next_sync_trigger = "scheduled"
            started_mono = time.monotonic()
            cfg = self.config_store.get()
            mode = cfg["source"]["mode"]
            self.sync_status.update(
                {
                    "state": "syncing",
                    "phase": "starting",
                    "trigger": eff_trigger,
                    "current": 0,
                    "total": 0,
                    "percent": 0,
                    "message": f"Starting {mode} sync...",
                    "last_error": None,
                }
            )
            await self.broadcast({"type": "sync", "sync": self.sync_status})

            loop = asyncio.get_running_loop()

            def _on_progress(info: dict[str, Any]) -> None:
                cur = int(info.get("current", 0))
                tot = int(info.get("total", 0))
                pct = int(round((cur / tot) * 100)) if tot > 0 else 0
                self.sync_status.update(
                    {
                        "state": "syncing",
                        "phase": str(info.get("phase", "downloading")),
                        "trigger": eff_trigger,
                        "current": cur,
                        "total": tot,
                        "percent": pct,
                        "message": str(info.get("message", "")),
                    }
                )
                snapshot = dict(self.sync_status)
                loop.call_soon_threadsafe(
                    lambda s=snapshot: asyncio.create_task(self.broadcast({"type": "sync", "sync": s}))
                )

            finished_at = datetime.now(timezone.utc).isoformat()
            try:
                result = await asyncio.to_thread(self._sync_blocking, cfg, mode, _on_progress)
                self.monitor.invalidate_cache_size()
                finished_at = datetime.now(timezone.utc).isoformat()
                elapsed = round(time.monotonic() - started_mono, 2)
                added = int(result.get("added", 0))
                removed = int(result.get("removed", 0))
                total = int(result.get("total", 0))
                added_items = [str(x) for x in (result.get("added_items") or [])[:20]]
                album_name = str(result.get("album") or result.get("folder") or mode)

                if added > 0:
                    noun = "new item" if added == 1 else "new items"
                    rem_part = f", removed {removed}" if removed > 0 else ""
                    summary = f"Downloaded {added} {noun}{rem_part} ({total} total)"
                elif removed > 0:
                    summary = f"No new photos downloaded; removed {removed} ({total} total)"
                else:
                    summary = f"No new photos found — up to date ({total} total)"

                logger.info("Sync completed (%s, trigger=%s): %s", mode, eff_trigger, summary)
                self.sync_history.appendleft(
                    {
                        "timestamp": finished_at,
                        "trigger": eff_trigger,
                        "source": mode,
                        "album": album_name,
                        "status": "ok",
                        "added": added,
                        "removed": removed,
                        "total": total,
                        "added_items": added_items,
                        "duration_seconds": elapsed,
                        "message": summary,
                    }
                )
                self.sync_status.update(
                    {
                        "state": "idle",
                        "phase": "idle",
                        "trigger": eff_trigger,
                        "current": 0,
                        "total": 0,
                        "percent": 100,
                        "message": summary,
                        "last_sync_at": finished_at,
                        "last_result": result,
                        "last_error": None,
                    }
                )
            except Exception as exc:
                logger.exception("Sync failed for mode=%s", mode)
                finished_at = datetime.now(timezone.utc).isoformat()
                elapsed = round(time.monotonic() - started_mono, 2)
                self.sync_history.appendleft(
                    {
                        "timestamp": finished_at,
                        "trigger": eff_trigger,
                        "source": mode,
                        "album": mode,
                        "status": "error",
                        "added": 0,
                        "removed": 0,
                        "total": self.cache.count(mode),
                        "added_items": [],
                        "duration_seconds": elapsed,
                        "message": str(exc),
                    }
                )
                self.sync_status.update(
                    {
                        "state": "error",
                        "phase": "error",
                        "trigger": eff_trigger,
                        "message": str(exc),
                        "last_sync_at": finished_at,
                        "last_error": str(exc),
                    }
                )

            await self.broadcast(
                {
                    "type": "sync",
                    "sync": self.sync_status,
                    "sync_history": list(self.sync_history),
                    "playlist": self.current_playlist(),
                }
            )
            return self.sync_status

    def _sync_blocking(self, cfg: dict[str, Any], mode: str, progress_cb: Any = None) -> dict[str, Any]:
        if mode == "demo":
            return DemoSource().sync(self.cache, cfg)
        if mode == "local":
            return LocalFolderSource(self.base_dir).sync(self.cache, cfg)
        if mode == "nixplay":
            email, password, cookie = self.config_store.get_effective_nixplay_credentials()
            return NixplaySource(email=email, password=password, session_cookie=cookie).sync(
                self.cache, cfg, progress_cb=progress_cb
            )
        if mode == "google_photos":
            return GooglePhotosSource(cfg["source"].get("google_photos_url", "")).sync(
                self.cache, cfg, progress_cb=progress_cb
            )
        if mode == "apple_photos":
            return ApplePhotosSource(cfg["source"].get("apple_photos_url", "")).sync(
                self.cache, cfg, progress_cb=progress_cb
            )
        raise ValueError(f"Unknown source mode: {mode}")

    def current_playlist(self) -> list[dict[str, Any]]:
        cfg = self.config_store.get()
        src = cfg["source"]
        return self.cache.get_playlist(
            source=src["mode"],
            max_photos=src["max_photos"],
            sort_order=src["sort_order"],
            include_videos=cfg["slideshow"].get("include_videos", True),
        )

    def _cached_lan_ips(self) -> list[str]:
        now = time.monotonic()
        if self._lan_ips_cache is not None and (now - self._lan_ips_cache[0]) < 60.0:
            return list(self._lan_ips_cache[1])
        ips = detect_lan_ips()
        self._lan_ips_cache = (now, ips)
        return list(ips)

    def admin_urls(self) -> list[str]:
        cfg = self.config_store.get()
        srv = cfg["server"]
        local_host = srv.get("hostname") or socket.gethostname().split(".")[0]
        port = int(srv["port"])
        urls = [f"http://{local_host}.local:{port}"]
        for ip in self._cached_lan_ips():
            urls.append(f"http://{ip}:{port}")
        return urls

    def display_state_payload(self, include_playlist: bool = True) -> dict[str, Any]:
        """Sanitized state safe for the unauthenticated kiosk display & WebSocket."""
        cfg = self.config_store.get(mask_secrets=True)
        payload: dict[str, Any] = {
            "server_boot_id": self.server_boot_id,
            "app_version": __version__,
            "setup_completed": cfg["setup_completed"],
            "is_default_password": cfg["auth"]["is_default_password"],
            "urls": self.admin_urls(),
            "slideshow": cfg["slideshow"],
            "calendar": cfg["calendar"],
            "holidays": self.current_holidays(allow_network=False),
            "weather_config": cfg["weather"],
            "weather_data": self.weather.state_payload(),
            "power": self.power.status(cfg["display_power"]),
            "sync": self.sync_status,
            "touch": self.monitor.detect_touch_display(),
        }
        if include_playlist:
            payload["playlist"] = self.current_playlist()
        return payload

    def effective_display_info(self) -> dict[str, Any]:
        if self.live_display_info and self.live_display_info.get("detected"):
            return dict(self.live_display_info)
        return self.monitor.detect_display_info()

    def current_status(self) -> dict[str, Any]:
        cfg = self.config_store.get(mask_secrets=True)
        urls = self.admin_urls()
        return {
            "setup_completed": cfg["setup_completed"],
            "is_default_password": cfg["auth"]["is_default_password"],
            "sync": self.sync_status,
            "sync_history": list(self.sync_history),
            "power": self.power.status(cfg["display_power"]),
            "weather": self.weather.state_payload(),
            "update": self.updater.status_payload(cfg["updater"]),
            "now_playing": self.now_playing,
            "touch": self.monitor.detect_touch_display(),
            "display_info": self.effective_display_info(),
            "display_client": dict(self.display_client_info),
            "cached_count": self.cache.count(cfg["source"]["mode"]),
            "playlist_count": self.cache.playlist_count(
                source=cfg["source"]["mode"],
                max_photos=cfg["source"]["max_photos"],
                include_videos=cfg["slideshow"].get("include_videos", True),
            ),
            "mdns_url": urls[0],
            "urls": urls,
        }

    async def broadcast(
        self,
        payload: dict[str, Any],
        exclude: web.WebSocketResponse | None = None,
    ) -> None:
        if not self.websockets:
            return
        targets = [ws for ws in list(self.websockets) if ws is not exclude]
        if not targets:
            return
        msg = json.dumps(payload)
        dead: list[web.WebSocketResponse] = []
        for ws in targets:
            try:
                await ws.send_str(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.websockets.discard(ws)

    # --- Auth & Public Routes ---

    async def handle_login_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "login.html", headers=NO_CACHE_HTML_HEADERS)

    async def handle_login_submit(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            password = str(body.get("password", ""))
        except Exception:
            form = await request.post()
            password = str(form.get("password", ""))

        auth_cfg = self.config_store.get()["auth"]
        if not verify_password(password, auth_cfg["password_hash"]):
            return web.json_response({"ok": False, "error": "Invalid password"}, status=401)

        token = create_session_token(auth_cfg["session_secret"])
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_logout(self, request: web.Request) -> web.Response:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token:
            if len(self.revoked_tokens) > 500:
                self.revoked_tokens.clear()
            self.revoked_tokens.add(token)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def handle_keepalive(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def handle_display_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "display.html", headers=NO_CACHE_HTML_HEADERS)

    async def handle_touch_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "touch.html", headers=NO_CACHE_HTML_HEADERS)

    def _is_direct_loopback(self, request: web.Request) -> bool:
        if any(request.headers.get(h) for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP")):
            return False
        transport = request.transport
        if transport is None:
            return False
        peer = transport.get_extra_info("peername")
        if not isinstance(peer, tuple) or not peer:
            return False
        return str(peer[0]) in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    async def handle_touch_session(self, request: web.Request) -> web.Response:
        """Issue an admin session cookie only for the local kiosk browser on loopback."""
        if not self._is_direct_loopback(request):
            return web.json_response(
                {"ok": False, "error": "Local touch session is restricted to the display host."},
                status=403,
            )
        secret = self.config_store.get_session_secret()
        token = create_session_token(secret)
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_display_state(self, request: web.Request) -> web.Response:
        return web.json_response(self.display_state_payload(), headers=NO_CACHE_HTML_HEADERS)

    async def handle_photo_thumb(self, request: web.Request) -> web.Response:
        filename = Path(request.match_info["filename"]).name
        async with self._image_sem:
            thumb_path = await asyncio.to_thread(self.cache.get_thumbnail_path, filename)
        if thumb_path is None or not thumb_path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            thumb_path,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_photo_blur(self, request: web.Request) -> web.Response:
        filename = Path(request.match_info["filename"]).name
        async with self._image_sem:
            blur_path = await asyncio.to_thread(self.cache.get_blur_bg_path, filename)
        if blur_path is None or not blur_path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            blur_path,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_photo(self, request: web.Request) -> web.Response:
        filename = Path(request.match_info["filename"]).name
        path = self.cache.cache_dir / filename
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            path,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # --- Authenticated Admin Routes ---

    async def handle_admin_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "admin.html", headers=NO_CACHE_HTML_HEADERS)

    async def handle_get_config(self, request: web.Request) -> web.Response:
        return web.json_response(self.config_store.get(mask_secrets=True))

    async def handle_put_config(self, request: web.Request) -> web.Response:
        patch = await request.json()
        prev = self.config_store.get()

        # Automatically exit first-run setup screen once user saves configuration remotely
        if "setup_completed" not in patch:
            patch["setup_completed"] = True

        updated = self.config_store.update(patch)
        power_changed = prev["display_power"] != updated["display_power"]
        power_status = await asyncio.to_thread(
            self.power.apply, updated["display_power"], None, power_changed
        )
        masked = self.config_store.get(mask_secrets=True)

        # If switching to a different Nixplay album/account, clear old album cache so display shows sync progress
        album_switched = (
            updated["source"]["mode"] == "nixplay"
            and (
                prev["source"].get("nixplay_album") != updated["source"].get("nixplay_album")
                or prev["source"].get("nixplay_email") != updated["source"].get("nixplay_email")
            )
        )
        if album_switched:
            self.cache.replace_source_set("nixplay", set())
        if (
            updated["source"]["mode"] == "google_photos"
            and prev["source"].get("google_photos_url") != updated["source"].get("google_photos_url")
        ):
            self.cache.replace_source_set("google_photos", set())
        if (
            updated["source"]["mode"] == "apple_photos"
            and prev["source"].get("apple_photos_url") != updated["source"].get("apple_photos_url")
        ):
            self.cache.replace_source_set("apple_photos", set())

        source_changed = any(
            prev["source"].get(k) != updated["source"].get(k)
            for k in (
                "mode",
                "local_dir",
                "nixplay_email",
                "nixplay_password",
                "nixplay_session_cookie",
                "nixplay_album",
                "google_photos_url",
                "apple_photos_url",
                "max_photos",
            )
        )
        if source_changed:
            mode_now = updated["source"]["mode"]
            if mode_now == "nixplay":
                new_album = updated["source"].get("nixplay_album") or "Nixplay"
            elif mode_now == "google_photos":
                new_album = "Google Photos"
            elif mode_now == "apple_photos":
                new_album = "Apple Photos"
            else:
                new_album = mode_now
            self.sync_status.update(
                {
                    "state": "syncing",
                    "phase": "starting",
                    "current": 0,
                    "total": 0,
                    "percent": 0,
                    "message": f"Preparing sync for '{new_album}'...",
                    "last_error": None,
                }
            )
            self._next_sync_trigger = "config"
            self.sync_trigger.set()

        weather_identity_changed = (
            prev["weather"].get("provider") != updated["weather"].get("provider")
            or str(prev["weather"].get("location", "")).strip().lower()
            != str(updated["weather"].get("location", "")).strip().lower()
            or prev["weather"].get("units") != updated["weather"].get("units")
        )
        if weather_identity_changed or not updated["weather"].get("location", "").strip():
            # Invalidate stale snapshot immediately so /display never shows the old city/units
            self.weather.snapshot = None
            self.weather.last_error = None

        weather_changed = (
            weather_identity_changed
            or prev["weather"].get("enabled") != updated["weather"].get("enabled")
            or prev["weather"].get("forecast_days") != updated["weather"].get("forecast_days")
            or prev["weather"].get("refresh_interval_hours") != updated["weather"].get("refresh_interval_hours")
            or prev["weather"]["current_fields"].get("air_quality") != updated["weather"]["current_fields"].get("air_quality")
            or prev["weather"]["forecast_fields"].get("air_quality") != updated["weather"]["forecast_fields"].get("air_quality")
        )
        if weather_changed and updated["weather"]["enabled"] and updated["weather"]["location"].strip():
            # Force re-fetch if weather parameters changed
            self.weather.last_error = None
            self._weather_force_refresh = True
            self.weather_trigger.set()

        holidays_changed = (
            prev["calendar"].get("holidays_enabled") != updated["calendar"].get("holidays_enabled")
            or prev["calendar"].get("holiday_countries") != updated["calendar"].get("holiday_countries")
            or prev["calendar"].get("holiday_religions") != updated["calendar"].get("holiday_religions")
        )
        if holidays_changed and updated["calendar"].get("holidays_enabled"):
            asyncio.create_task(self._warm_holidays_bg())

        updater_changed = any(
            prev["updater"].get(k) != updated["updater"].get(k)
            for k in ("repo", "channel", "branch", "auto_check", "auto_update", "check_interval_hours")
        )
        if updater_changed and updated["updater"].get("auto_check") and self.updater.effective_repo(updated["updater"]):
            self.update_trigger.set()

        playlist_changed = (
            source_changed
            or prev["source"].get("sort_order") != updated["source"].get("sort_order")
            or prev["slideshow"].get("include_videos") != updated["slideshow"].get("include_videos")
        )

        await self.broadcast(
            {
                "type": "display_update",
                **self.display_state_payload(include_playlist=playlist_changed),
                "power": power_status,
            }
        )
        logger.info(
            "Settings saved & broadcast to %d WS client(s) (calendar=%s, weather=%s, clock=%s, date=%s, playlist_changed=%s)",
            len(self.websockets),
            updated["calendar"]["enabled"],
            updated["weather"]["enabled"],
            updated["slideshow"]["show_clock"],
            updated["slideshow"]["show_date"],
            playlist_changed,
        )

        return web.json_response({"config": masked, "status": self.current_status()})

    async def handle_get_status(self, request: web.Request) -> web.Response:
        return web.json_response(self.current_status())

    async def handle_get_playlist(self, request: web.Request) -> web.Response:
        items = self.current_playlist()
        cfg = self.config_store.get()
        src = cfg["source"]
        ss = cfg["slideshow"]
        mode = src["mode"]
        if mode == "nixplay":
            album_label = src.get("nixplay_album") or "Nixplay"
        elif mode == "google_photos":
            album_label = "Google Photos"
        elif mode == "apple_photos":
            album_label = "Apple Photos"
        elif mode == "local":
            album_label = src.get("local_dir") or "data/local_photos"
        else:
            album_label = "Demo Art"
        photo_count = sum(1 for item in items if item.get("media_type") != "video")
        video_count = sum(1 for item in items if item.get("media_type") == "video")
        return web.json_response(
            {
                "items": items,
                "meta": {
                    "source": mode,
                    "album": album_label,
                    "sort_order": src["sort_order"],
                    "max_photos": src["max_photos"],
                    "include_videos": ss.get("include_videos", True),
                    "total_selected": len(items),
                    "cached_count": self.cache.count(mode),
                    "photo_count": photo_count,
                    "video_count": video_count,
                },
            }
        )

    async def handle_post_sync(self, request: web.Request) -> web.Response:
        already_running = self.sync_lock.locked()
        if not already_running:
            self._next_sync_trigger = "manual"
            self.sync_trigger.set()
        return web.json_response(
            {
                "queued": not already_running,
                "already_running": already_running,
                "status": self.sync_status,
                "sync_history": list(self.sync_history),
            }
        )

    async def handle_clear_sync_history(self, request: web.Request) -> web.Response:
        self.sync_history.clear()
        return web.json_response({"ok": True, "sync_history": []})

    async def handle_post_power(self, request: web.Request) -> web.Response:
        body = await request.json()
        action = body.get("action")  # "on" | "off" | "schedule"
        override = action if action in ("on", "off") else None
        updated = self.config_store.update({"display_power": {"manual_override": override}})
        status = await asyncio.to_thread(self.power.apply, updated["display_power"], None, True)
        await self.broadcast({"type": "power", "power": status})
        return web.json_response(status)

    async def handle_change_password(self, request: web.Request) -> web.Response:
        body = await request.json()
        current = str(body.get("current_password", ""))
        new_pw = str(body.get("new_password", ""))
        auth_cfg = self.config_store.get()["auth"]

        if not verify_password(current, auth_cfg["password_hash"]):
            return web.json_response({"ok": False, "error": "Current password is incorrect."}, status=400)
        if len(new_pw) < 6:
            return web.json_response({"ok": False, "error": "New password must be at least 6 characters."}, status=400)

        self.config_store.set_password(new_pw)
        await self.broadcast({"type": "display_update", **self.display_state_payload()})
        return web.json_response({"ok": True, "is_default_password": False})

    async def handle_test_nixplay(self, request: web.Request) -> web.Response:
        body = await request.json()
        stored_email, stored_pw, stored_cookie = self.config_store.get_effective_nixplay_credentials()
        email = body.get("email") or stored_email
        password = body.get("password")
        if not password or password == "********":
            password = stored_pw
        session_cookie = body.get("session_cookie")
        if not session_cookie or session_cookie == "********":
            session_cookie = stored_cookie

        logger.info("Starting Nixplay connection test (email=%s, has_cookie=%s)", email or "<none>", bool(session_cookie))

        def _probe() -> dict[str, Any]:
            client = NixplayClient()
            try:
                auth = client.login(email, password, session_credential=session_cookie)
                albums = client.list_albums()
                return {"ok": True, "auth": auth, "albums": albums}
            finally:
                if hasattr(client, "close"):
                    client.close()

        try:
            result = await asyncio.to_thread(_probe)
            logger.info("Nixplay connection test succeeded: %d albums found", len(result.get("albums", [])))
            return web.json_response(result)
        except Exception as exc:
            logger.warning("Nixplay connection test failed: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_test_google_photos(self, request: web.Request) -> web.Response:
        body = await request.json()
        url = str(body.get("url") or self.config_store.get()["source"].get("google_photos_url") or "").strip()
        logger.info("Testing Google Photos shared album link")
        def _probe_gp() -> dict[str, Any]:
            client = GooglePhotosClient(request_delay=0)
            try:
                return client.list_album_items(url)
            finally:
                if hasattr(client, "close"):
                    client.close()

        try:
            info = await asyncio.to_thread(_probe_gp)
            items = info["items"]
            video_count = sum(1 for i in items if i.get("media_type") == "video")
            photo_count = len(items) - video_count
            return web.json_response(
                {
                    "ok": True,
                    "album_title": info["album_title"],
                    "total": len(items),
                    "photo_count": photo_count,
                    "video_count": video_count,
                }
            )
        except Exception as exc:
            logger.warning("Google Photos test failed: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_test_apple_photos(self, request: web.Request) -> web.Response:
        body = await request.json()
        url = str(body.get("url") or self.config_store.get()["source"].get("apple_photos_url") or "").strip()
        logger.info("Testing Apple iCloud Shared Album link")
        def _probe_ap() -> dict[str, Any]:
            client = ApplePhotosClient(request_delay=0)
            try:
                return client.list_album_items(url)
            finally:
                if hasattr(client, "close"):
                    client.close()

        try:
            info = await asyncio.to_thread(_probe_ap)
            items = info["items"]
            video_count = sum(1 for i in items if i.get("media_type") == "video")
            photo_count = len(items) - video_count
            return web.json_response(
                {
                    "ok": True,
                    "album_title": info["album_title"],
                    "total": len(items),
                    "photo_count": photo_count,
                    "video_count": video_count,
                }
            )
        except Exception as exc:
            logger.warning("Apple Photos test failed: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_get_weather(self, request: web.Request) -> web.Response:
        return web.json_response(self.weather.state_payload())

    async def handle_refresh_weather(self, request: web.Request) -> web.Response:
        cfg = self.config_store.get()
        if not cfg["weather"]["enabled"]:
            return web.json_response(
                {"ok": False, "error": "Enable Weather first."}, status=400
            )
        if not cfg["weather"]["location"].strip():
            return web.json_response(
                {"ok": False, "error": "Set a weather location before refreshing."}, status=400
            )
        payload = await self.run_weather_refresh_once()
        ok = payload.get("last_error") is None and payload.get("snapshot") is not None
        return web.json_response({"ok": ok, **payload}, status=200 if ok else 400)

    async def handle_get_holidays(self, request: web.Request) -> web.Response:
        cal = self.config_store.get()["calendar"]
        try:
            year = int(request.query.get("year", str(datetime.now().year)))
        except ValueError:
            year = datetime.now().year
        year = max(1970, min(2100, year))

        if "countries" in request.query:
            raw_c = request.query.get("countries", "")
            countries = [c.strip().upper() for c in raw_c.split(",") if c.strip()]
        else:
            countries = list(cal.get("holiday_countries") or [])

        if "religions" in request.query:
            raw_r = request.query.get("religions", "")
            religions = [r.strip().lower() for r in raw_r.split(",") if r.strip()]
        else:
            religions = list(cal.get("holiday_religions") or [])

        items = await asyncio.to_thread(
            self.holidays.get_holidays,
            year,
            countries=countries,
            religions=religions,
            allow_network=request.query.get("offline") != "1",
        )
        return web.json_response(
            {
                "year": year,
                "holidays": items,
                "available_countries": COUNTRY_LABELS,
                "available_religions": RELIGION_LABELS,
            }
        )

    async def handle_get_update_status(self, request: web.Request) -> web.Response:
        upd_cfg = self.config_store.get()["updater"]
        return web.json_response(self.updater.status_payload(upd_cfg))

    async def handle_check_update(self, request: web.Request) -> web.Response:
        cur = self.config_store.get()["updater"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        effective = {
            **cur,
            "repo": str(body.get("repo") if body.get("repo") is not None else cur["repo"]).strip(),
            "channel": str(body.get("channel") or cur["channel"]),
            "branch": str(body.get("branch") or cur["branch"]).strip() or "main",
        }
        res = await self.run_update_check(effective)
        ok = res.get("last_error") is None
        return web.json_response({"ok": ok, **res}, status=200 if ok else 400)

    async def handle_install_update(self, request: web.Request) -> web.Response:
        cur = self.config_store.get()["updater"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        effective = {
            **cur,
            "repo": str(body.get("repo") if body.get("repo") is not None else cur["repo"]).strip(),
            "channel": str(body.get("channel") or cur["channel"]),
            "branch": str(body.get("branch") or cur["branch"]).strip() or "main",
        }
        try:
            res = await self.run_update_install(effective)
            return web.json_response(res, status=200 if res.get("ok") else 409)
        except Exception as exc:
            logger.warning("Software update install failed: %s", exc)
            return web.json_response(
                {"ok": False, "error": str(exc), "status": self.updater.status_payload(effective)},
                status=400,
            )

    async def handle_test_weather(self, request: web.Request) -> web.Response:
        body = await request.json()
        cur_w = self.config_store.get()["weather"]
        test_cfg = {
            "provider": body.get("provider") or cur_w["provider"],
            "location": str(body.get("location") if body.get("location") is not None else cur_w["location"]).strip(),
            "units": body.get("units") or cur_w["units"],
            "forecast_days": int(body.get("forecast_days", cur_w["forecast_days"])),
            "current_fields": body.get("current_fields") or cur_w["current_fields"],
            "forecast_fields": body.get("forecast_fields") or cur_w["forecast_fields"],
        }
        try:
            snap = await asyncio.to_thread(self.weather.fetch, test_cfg, False)
            return web.json_response({"ok": True, "snapshot": snap})
        except Exception as exc:
            logger.warning("Weather test failed: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_get_system(self, request: web.Request) -> web.Response:
        level = request.query.get("level")
        try:
            limit = int(request.query.get("limit", "250"))
        except ValueError:
            limit = 250
        metrics = await asyncio.to_thread(self.monitor.snapshot, self.admin_urls())
        metrics["display"] = self.effective_display_info()
        metrics["display_client"] = dict(self.display_client_info)
        metrics["app_version"] = __version__
        logs = self.log_handler.get_entries(level=level, limit=limit)
        return web.json_response({"metrics": metrics, "logs": logs})

    async def handle_clear_logs(self, request: web.Request) -> web.Response:
        self.log_handler.clear()
        logger.info("Diagnostic log cleared by admin")
        return web.json_response({"ok": True})

    async def handle_reboot(self, request: web.Request) -> web.Response:
        if platform.system() != "Linux":
            ok, msg = trigger_host_reboot()
            if not ok:
                return web.json_response({"ok": False, "error": msg}, status=501)
            return web.json_response({"ok": True, "message": msg})

        logger.warning("Host reboot requested via UI")
        await self.broadcast({"type": "system_rebooting", "message": "Rebooting Raspberry Pi..."})

        async def _delayed_reboot() -> None:
            await asyncio.sleep(0.8)
            ok, msg = await asyncio.to_thread(trigger_host_reboot)
            if not ok:
                logger.error("Host reboot failed: %s", msg)

        asyncio.create_task(_delayed_reboot())
        return web.json_response({"ok": True, "message": "Rebooting Raspberry Pi..."})

    async def handle_display_command(self, request: web.Request) -> web.Response:
        body = await request.json()
        cmd = str(body.get("command", "")).lower().strip()
        if cmd in ("next", "prev", "reload"):
            if cmd == "reload":
                logger.info("Broadcasting remote reload command to %d WS client(s)", len(self.websockets))
            await self.broadcast({"type": "display_command", "command": cmd})
            return web.json_response({"ok": True, "command": cmd})
        if cmd == "jump":
            item_id = str(body.get("item_id", "")).strip()
            if not item_id:
                return web.json_response({"ok": False, "error": "item_id is required"}, status=400)
            await self.broadcast({"type": "display_command", "command": "jump", "item_id": item_id})
            return web.json_response({"ok": True, "command": cmd, "item_id": item_id})
        return web.json_response({"ok": False, "error": "Unsupported command"}, status=400)

    def _update_now_playing(self, payload: dict[str, Any]) -> dict[str, Any]:
        state = str(payload.get("state", "waiting"))
        if state not in ("playing", "setup", "sleep", "empty", "waiting"):
            state = "waiting"
        raw_item = payload.get("item")
        clean_item: dict[str, Any] | None = None
        if isinstance(raw_item, dict) and raw_item.get("url"):
            clean_item = {
                "id": str(raw_item.get("id", "")),
                "title": str(raw_item.get("title", "")),
                "taken_at": str(raw_item.get("taken_at", "")),
                "media_type": str(raw_item.get("media_type", "image")),
                "url": str(raw_item.get("url", "")),
                "index": int(raw_item.get("index", 0)),
                "total": int(raw_item.get("total", 0)),
            }
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.display_client_info.get("ui_version") is None:
            # Older pre-RasPixture display tabs report now_playing without display_info/ui_version
            self.display_client_info = {
                "ui_version": "legacy",
                "outdated": True,
                "last_seen_at": now_iso,
            }
        else:
            self.display_client_info["last_seen_at"] = now_iso
        self.now_playing = {
            "state": state,
            "item": clean_item,
            "updated_at": now_iso,
        }
        return self.now_playing

    def _update_display_info(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        ui_ver = str(payload.get("ui_version") or "").strip()
        if ui_ver:
            self.display_client_info = {
                "ui_version": ui_ver,
                "outdated": ui_ver != __version__,
                "last_seen_at": datetime.now(timezone.utc).isoformat(),
            }
        elif self.display_client_info.get("ui_version") in (None, "legacy"):
            self.display_client_info = {
                "ui_version": "pre-1.1.2",
                "outdated": True,
                "last_seen_at": datetime.now(timezone.utc).isoformat(),
            }
        try:
            w = int(payload.get("width", 0))
            h = int(payload.get("height", 0))
        except (TypeError, ValueError):
            return None
        if w < 200 or h < 200 or w > 16384 or h > 16384:
            return None
        self.live_display_info = build_display_info(w, h, source="display")
        return self.live_display_info

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.websockets.add(ws)
        try:
            await ws.send_str(
                json.dumps(
                    {
                        "type": "init",
                        **self.display_state_payload(),
                        "sync": self.sync_status,
                        "now_playing": self.now_playing,
                        "display_info": self.effective_display_info(),
                    }
                )
            )

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    if msg.data == "ping":
                        await ws.send_str("pong")
                        continue
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(data, dict) and data.get("type") == "now_playing":
                        prev_key = (self.now_playing.get("state"), self.now_playing.get("item"))
                        np = self._update_now_playing(data)
                        if (np.get("state"), np.get("item")) != prev_key:
                            await self.broadcast({"type": "now_playing", "now_playing": np}, exclude=ws)
                    elif isinstance(data, dict) and data.get("type") == "display_info":
                        prev_di = self.live_display_info
                        di = self._update_display_info(data)
                        if di is not None and di != prev_di:
                            await self.broadcast({"type": "display_info", "display_info": di}, exclude=ws)
        finally:
            self.websockets.discard(ws)

        return ws
