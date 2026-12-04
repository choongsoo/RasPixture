"""Aiohttp web server, authentication middleware, WebSocket live updates, and schedulers."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from .auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    verify_password,
    verify_session_token,
)
from .cache import PhotoCache
from .config import ConfigStore
from .power import DisplayPowerController
from .sync import (
    DemoSource,
    LocalFolderSource,
    NixplayClient,
    NixplaySource,
)
from .system_info import RingBufferLogHandler, SystemMonitor, trigger_host_reboot

logger = logging.getLogger("nixframe.server")
NIXFRAME_APP_KEY: web.AppKey["NixFrameApp"] = web.AppKey("nixframe", object)  # type: ignore[arg-type]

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

    nf: NixFrameApp = request.app[NIXFRAME_APP_KEY]
    token = request.cookies.get(SESSION_COOKIE_NAME)
    secret = nf.config_store.get()["auth"]["session_secret"]
    if token and token not in nf.revoked_tokens and verify_session_token(token, secret):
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


class NixFrameApp:
    """Coordinates config, auth, photo sync, display power, HTTP API, and WebSockets."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.static_dir = base_dir / "static"
        self.data_dir = base_dir / "data"
        self.config_store = ConfigStore(self.data_dir / "config.json")
        self.cache = PhotoCache(self.data_dir / "index.db", self.data_dir / "cache")
        self.power = DisplayPowerController()
        self.monitor = SystemMonitor(self.data_dir)
        self.log_handler = self._attach_log_handler()

        self.websockets: set[web.WebSocketResponse] = set()
        self.revoked_tokens: set[str] = set()
        self.sync_trigger = asyncio.Event()
        self.sync_lock = asyncio.Lock()
        self.sync_status: dict[str, Any] = {
            "state": "idle",
            "phase": "idle",
            "current": 0,
            "total": 0,
            "percent": 0,
            "message": "",
            "last_sync_at": None,
            "last_result": None,
            "last_error": None,
        }
        self.now_playing: dict[str, Any] = {
            "state": "waiting",
            "item": None,
            "updated_at": None,
        }
        self._bg_tasks: list[asyncio.Task[Any]] = []

    def build_web_app(self) -> web.Application:
        app = web.Application(middlewares=[auth_middleware])
        app[NIXFRAME_APP_KEY] = self

        # Public kiosk & auth routes
        app.router.add_get("/display", self.handle_display_page)
        app.router.add_get("/touch", self.handle_touch_page)
        app.router.add_get("/api/display/state", self.handle_display_state)
        app.router.add_post("/api/touch/session", self.handle_touch_session)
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
        app.router.add_post("/api/power", self.handle_post_power)
        app.router.add_post("/api/display/command", self.handle_display_command)
        app.router.add_post("/api/auth/password", self.handle_change_password)
        app.router.add_post("/api/auth/keepalive", self.handle_keepalive)
        app.router.add_post("/api/nixplay/test", self.handle_test_nixplay)
        app.router.add_get("/api/system", self.handle_get_system)
        app.router.add_post("/api/system/reboot", self.handle_reboot)
        app.router.add_post("/api/logs/clear", self.handle_clear_logs)

        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        return app

    def _attach_log_handler(self) -> RingBufferLogHandler:
        nf_logger = logging.getLogger("nixframe")
        for existing in nf_logger.handlers:
            if isinstance(existing, RingBufferLogHandler):
                return existing
        handler = RingBufferLogHandler(maxlen=500)
        handler.setFormatter(logging.Formatter("%(message)s"))
        nf_logger.addHandler(handler)
        if nf_logger.level == logging.NOTSET:
            nf_logger.setLevel(logging.INFO)
        return handler

    async def _on_startup(self, app: web.Application) -> None:
        logger.info("NixFrame starting up (source=%s)", self.config_store.get()["source"]["mode"])
        self.power.apply(self.config_store.get()["display_power"], force=True)
        # Start sync in background so the HTTP server binds and serves the Web UI immediately
        self._bg_tasks.append(asyncio.create_task(self._sync_loop()))
        self._bg_tasks.append(asyncio.create_task(self._power_loop()))

    async def _on_cleanup(self, app: web.Application) -> None:
        for task in self._bg_tasks:
            task.cancel()
        await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for ws in list(self.websockets):
            await ws.close()

    async def _sync_loop(self) -> None:
        await asyncio.sleep(0.05)
        while True:
            await self.run_sync_once()
            cfg = self.config_store.get()
            interval_secs = max(300, int(cfg["source"]["sync_interval_minutes"]) * 60)
            self.sync_trigger.clear()
            try:
                await asyncio.wait_for(self.sync_trigger.wait(), timeout=interval_secs)
            except asyncio.TimeoutError:
                pass

    async def _power_loop(self) -> None:
        while True:
            await asyncio.sleep(20)
            dp_cfg = self.config_store.get()["display_power"]
            prev = self.power.current_state
            status = self.power.apply(dp_cfg)
            if status["is_on"] != prev:
                await self.broadcast({"type": "power", "power": status})

    async def run_sync_once(self) -> dict[str, Any]:
        if self.sync_lock.locked():
            return self.sync_status

        async with self.sync_lock:
            cfg = self.config_store.get()
            mode = cfg["source"]["mode"]
            self.sync_status.update(
                {
                    "state": "syncing",
                    "phase": "starting",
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

            try:
                result = await asyncio.to_thread(self._sync_blocking, cfg, mode, _on_progress)
                logger.info("Sync completed (%s): %s", mode, result)
                self.sync_status.update(
                    {
                        "state": "idle",
                        "phase": "idle",
                        "current": 0,
                        "total": 0,
                        "percent": 100,
                        "message": "",
                        "last_sync_at": datetime.now(timezone.utc).isoformat(),
                        "last_result": result,
                        "last_error": None,
                    }
                )
            except Exception as exc:
                logger.exception("Sync failed for mode=%s", mode)
                self.sync_status.update(
                    {
                        "state": "error",
                        "phase": "error",
                        "message": str(exc),
                        "last_sync_at": datetime.now(timezone.utc).isoformat(),
                        "last_error": str(exc),
                    }
                )

            await self.broadcast(
                {
                    "type": "sync",
                    "sync": self.sync_status,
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

    def admin_urls(self) -> list[str]:
        cfg = self.config_store.get()
        srv = cfg["server"]
        local_host = srv.get("hostname") or socket.gethostname().split(".")[0]
        port = int(srv["port"])
        urls = [f"http://{local_host}.local:{port}"]
        for ip in detect_lan_ips():
            urls.append(f"http://{ip}:{port}")
        return urls

    def display_state_payload(self) -> dict[str, Any]:
        """Sanitized state safe for the unauthenticated kiosk display & WebSocket."""
        cfg = self.config_store.get(mask_secrets=True)
        return {
            "setup_completed": cfg["setup_completed"],
            "is_default_password": cfg["auth"]["is_default_password"],
            "urls": self.admin_urls(),
            "slideshow": cfg["slideshow"],
            "power": self.power.status(cfg["display_power"]),
            "sync": self.sync_status,
            "touch": self.monitor.detect_touch_display(),
            "playlist": self.current_playlist(),
        }

    def current_status(self) -> dict[str, Any]:
        cfg = self.config_store.get(mask_secrets=True)
        urls = self.admin_urls()
        return {
            "setup_completed": cfg["setup_completed"],
            "is_default_password": cfg["auth"]["is_default_password"],
            "sync": self.sync_status,
            "power": self.power.status(cfg["display_power"]),
            "now_playing": self.now_playing,
            "touch": self.monitor.detect_touch_display(),
            "cached_count": self.cache.count(cfg["source"]["mode"]),
            "playlist_count": len(self.current_playlist()),
            "mdns_url": urls[0],
            "urls": urls,
        }

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self.websockets:
            return
        msg = json.dumps(payload)
        dead: list[web.WebSocketResponse] = []
        for ws in list(self.websockets):
            try:
                await ws.send_str(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.websockets.discard(ws)

    # --- Auth & Public Routes ---

    async def handle_login_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "login.html")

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
        return web.FileResponse(self.static_dir / "display.html")

    async def handle_touch_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.static_dir / "touch.html")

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
        secret = self.config_store.get()["auth"]["session_secret"]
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
        return web.json_response(self.display_state_payload())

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
        return web.FileResponse(self.static_dir / "admin.html")

    async def handle_get_config(self, request: web.Request) -> web.Response:
        return web.json_response(self.config_store.get(mask_secrets=True))

    async def handle_put_config(self, request: web.Request) -> web.Response:
        patch = await request.json()
        prev = self.config_store.get()

        # Automatically exit first-run setup screen once user saves configuration remotely
        if "setup_completed" not in patch:
            patch["setup_completed"] = True

        updated = self.config_store.update(patch)
        power_status = self.power.apply(updated["display_power"], force=True)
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

        source_changed = any(
            prev["source"].get(k) != updated["source"].get(k)
            for k in (
                "mode",
                "local_dir",
                "nixplay_email",
                "nixplay_password",
                "nixplay_session_cookie",
                "nixplay_album",
                "max_photos",
            )
        )
        if source_changed:
            new_album = updated["source"].get("nixplay_album") or updated["source"]["mode"]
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
            self.sync_trigger.set()

        await self.broadcast(
            {
                "type": "display_update",
                **self.display_state_payload(),
                "power": power_status,
            }
        )

        return web.json_response({"config": masked, "status": self.current_status()})

    async def handle_get_status(self, request: web.Request) -> web.Response:
        return web.json_response(self.current_status())

    async def handle_get_playlist(self, request: web.Request) -> web.Response:
        return web.json_response({"items": self.current_playlist()})

    async def handle_post_sync(self, request: web.Request) -> web.Response:
        self.sync_trigger.set()
        return web.json_response({"queued": True, "status": self.sync_status})

    async def handle_post_power(self, request: web.Request) -> web.Response:
        body = await request.json()
        action = body.get("action")  # "on" | "off" | "schedule"
        override = action if action in ("on", "off") else None
        updated = self.config_store.update({"display_power": {"manual_override": override}})
        status = self.power.apply(updated["display_power"], force=True)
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
            auth = client.login(email, password, session_credential=session_cookie)
            albums = client.list_albums()
            return {"ok": True, "auth": auth, "albums": albums}

        try:
            result = await asyncio.to_thread(_probe)
            logger.info("Nixplay connection test succeeded: %d albums found", len(result.get("albums", [])))
            return web.json_response(result)
        except Exception as exc:
            logger.warning("Nixplay connection test failed: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_get_system(self, request: web.Request) -> web.Response:
        level = request.query.get("level")
        try:
            limit = int(request.query.get("limit", "250"))
        except ValueError:
            limit = 250
        metrics = await asyncio.to_thread(self.monitor.snapshot, self.admin_urls())
        logs = self.log_handler.get_entries(level=level, limit=limit)
        return web.json_response({"metrics": metrics, "logs": logs})

    async def handle_clear_logs(self, request: web.Request) -> web.Response:
        self.log_handler.clear()
        logger.info("Diagnostic log cleared by admin")
        return web.json_response({"ok": True})

    async def handle_reboot(self, request: web.Request) -> web.Response:
        import platform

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
        if cmd not in ("next", "prev"):
            return web.json_response({"ok": False, "error": "Unsupported command"}, status=400)
        await self.broadcast({"type": "display_command", "command": cmd})
        return web.json_response({"ok": True, "command": cmd})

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
        self.now_playing = {
            "state": state,
            "item": clean_item,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.now_playing

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.websockets.add(ws)

        await ws.send_str(
            json.dumps(
                {
                    "type": "init",
                    **self.display_state_payload(),
                    "sync": self.sync_status,
                    "now_playing": self.now_playing,
                }
            )
        )

        try:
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
                        np = self._update_now_playing(data)
                        await self.broadcast({"type": "now_playing", "now_playing": np})
        finally:
            self.websockets.discard(ws)

        return ws
