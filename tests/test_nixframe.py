"""Unit and integration tests for NixFrame prototype."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from aiohttp.test_utils import make_mocked_request
from PIL import Image

from nixframe.auth import (
    DEFAULT_ADMIN_PASSWORD,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    hash_password,
    verify_password,
    verify_session_token,
)
from nixframe.cache import CachedPhotoInput, PhotoCache
from nixframe.config import ConfigStore
from nixframe.power import is_schedule_active
from nixframe.server import NixFrameApp, auth_middleware
from nixframe.sync import NixplayClient, NixplaySource, _effective_target_size
from nixframe.system_info import RingBufferLogHandler, SystemMonitor, detect_touch_display


def _make_jpeg(width: int, height: int, color: tuple[int, int, int] = (80, 140, 200)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class AuthTests(unittest.TestCase):
    def test_password_hashing_and_session_tokens(self) -> None:
        hashed = hash_password(DEFAULT_ADMIN_PASSWORD)
        self.assertTrue(verify_password(DEFAULT_ADMIN_PASSWORD, hashed))
        self.assertFalse(verify_password("wrong", hashed))

        secret = "test-secret-key"
        token = create_session_token(secret, ttl_seconds=60, now=1000)
        self.assertTrue(verify_session_token(token, secret, now=1030))
        self.assertFalse(verify_session_token(token, secret, now=1061))
        self.assertFalse(verify_session_token(token + "tamper", secret, now=1030))


class ConfigTests(unittest.TestCase):
    def test_default_password_first_boot_and_secret_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp) / "config.json")
            cfg = store.get(mask_secrets=True)
            self.assertFalse(cfg["setup_completed"])
            self.assertTrue(cfg["auth"]["is_default_password"])

            store.update({"source": {"nixplay_email": "a@b.com", "nixplay_password": "secret"}})
            masked = store.get(mask_secrets=True)
            self.assertEqual(masked["source"]["nixplay_password"], "********")
            self.assertNotIn("password_hash", masked["auth"])

            store.update({"source": {"nixplay_password": "********", "max_photos": 200}})
            self.assertEqual(store.get()["source"]["nixplay_password"], "secret")
            self.assertEqual(store.get()["source"]["max_photos"], 200)

            store.set_password("new-strong-pw")
            self.assertFalse(store.get(mask_secrets=True)["auth"]["is_default_password"])
            self.assertTrue(verify_password("new-strong-pw", store.get()["auth"]["password_hash"]))

            # Orientation validation and portrait target size swap
            store.update({"slideshow": {"orientation": "portrait"}})
            self.assertEqual(store.get()["slideshow"]["orientation"], "90")
            self.assertEqual(_effective_target_size(store.get()), (1080, 1920))
            store.update({"slideshow": {"orientation": "bogus"}})
            self.assertEqual(store.get()["slideshow"]["orientation"], "0")
            self.assertEqual(_effective_target_size(store.get()), (1920, 1080))


class CacheTests(unittest.TestCase):
    def test_resizes_and_limits_most_recent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = PhotoCache(Path(tmp) / "index.db", Path(tmp) / "cache")
            base_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
            raw = _make_jpeg(3000, 2000)

            for i in range(5):
                cache.store_image_bytes(
                    CachedPhotoInput(
                        photo_id=f"p:{i}",
                        source="demo",
                        filename=f"p{i}.jpg",
                        title=f"Photo {i}",
                        taken_at=(base_time + timedelta(days=i)).isoformat(),
                        sort_index=i,
                    ),
                    raw,
                    synced_at=base_time.isoformat(),
                    target_width=1920,
                    target_height=1080,
                )

            playlist = cache.get_playlist("demo", max_photos=2, sort_order="newest")
            self.assertEqual([p["id"] for p in playlist], ["p:4", "p:3"])
            self.assertLessEqual(playlist[0]["width"], 1920)
            self.assertLessEqual(playlist[0]["height"], 1080)

            # Store a video and verify include_videos filtering
            cache.store_video_bytes(
                CachedPhotoInput(
                    photo_id="v:1",
                    source="demo",
                    filename="clip.mp4",
                    title="Clip 1",
                    taken_at=(base_time + timedelta(days=10)).isoformat(),
                    sort_index=5,
                ),
                b"fake-mp4-bytes",
                synced_at=base_time.isoformat(),
                ext=".mp4",
            )
            with_videos = cache.get_playlist("demo", max_photos=5, sort_order="newest", include_videos=True)
            self.assertEqual(with_videos[0]["id"], "v:1")
            self.assertEqual(with_videos[0]["media_type"], "video")
            self.assertTrue(with_videos[0]["url"].endswith(".mp4"))

            without_videos = cache.get_playlist("demo", max_photos=5, sort_order="newest", include_videos=False)
            self.assertTrue(all(item["media_type"] != "video" for item in without_videos))


class SystemMonitorTests(unittest.TestCase):
    def test_ring_buffer_logging_and_metrics_snapshot(self) -> None:
        import logging

        handler = RingBufferLogHandler(maxlen=5)
        test_logger = logging.getLogger("nixframe.test_ring")
        test_logger.setLevel(logging.INFO)
        test_logger.addHandler(handler)
        try:
            test_logger.info("info message")
            test_logger.warning("warn message")
            test_logger.error("error message")

            all_entries = handler.get_entries()
            self.assertEqual(len(all_entries), 3)
            err_entries = handler.get_entries(level="ERROR")
            self.assertEqual(len(err_entries), 1)
            self.assertEqual(err_entries[0]["message"], "error message")

            handler.clear()
            self.assertEqual(handler.get_entries(), [])
        finally:
            test_logger.removeHandler(handler)

        with tempfile.TemporaryDirectory() as tmp:
            snap = SystemMonitor(Path(tmp)).snapshot(["http://nixframe.local:8420"])
            self.assertIn("hardware", snap)
            self.assertGreaterEqual(snap["hardware"]["cores"], 1)
            self.assertIn("usage_percent", snap["cpu"])
            self.assertGreater(snap["storage"]["total_bytes"], 0)
            self.assertEqual(snap["network"]["urls"], ["http://nixframe.local:8420"])


class NixplayClientTests(unittest.TestCase):
    def test_session_credential_and_diagnostic_logging_without_leaking_secrets(self) -> None:
        import logging
        from unittest.mock import MagicMock

        handler = RingBufferLogHandler(maxlen=50)
        sync_logger = logging.getLogger("nixframe.sync")
        sync_logger.setLevel(logging.INFO)
        sync_logger.addHandler(handler)
        try:
            mock_session = MagicMock()
            mock_session.headers = {}
            mock_session.cookies = {}
            get_resp = MagicMock(status_code=200, url="https://app.nixplay.com/", headers={"Content-Type": "text/html"}, text="")
            post_resp = MagicMock(
                status_code=403,
                url="https://api.nixplay.com/www-login/",
                headers={"Content-Type": "text/html", "cf-mitigated": "challenge", "Server": "cloudflare"},
                text="<html>Just a moment...</html>",
                content=b"<html>Just a moment...</html>",
            )
            mock_session.get.return_value = get_resp
            mock_session.post.return_value = post_resp

            client = NixplayClient(session=mock_session, request_delay=0)
            with self.assertRaises(RuntimeError) as ctx:
                client.login("user@example.com", "super-secret-password-999")

            self.assertIn("403", str(ctx.exception))
            entries = handler.get_entries()
            self.assertTrue(any("cf-mitigated=challenge" in e["message"] for e in entries))
            self.assertFalse(any("super-secret-password-999" in e["message"] for e in entries))

            # Fallback session credential injects Bearer/Cookie directly
            client2 = NixplayClient(session=mock_session, request_delay=0)
            res = client2.login("", "", session_credential="Bearer test-jwt-token")
            self.assertEqual(res["endpoint"], "session_credential")
            self.assertEqual(mock_session.headers["Authorization"], "Bearer test-jwt-token")

            # Album listing extracts pk/album_id + hint_urls and photo listing uses hint_urls
            mock_session.get.side_effect = [
                MagicMock(
                    status_code=200,
                    url="https://api.nixplay.com/albums/web/",
                    headers={"Content-Type": "application/json"},
                    json=lambda: [{"album_id": 42, "title": "Family", "pictures_url": "/album/42/items/"}],
                ),
                MagicMock(
                    status_code=200,
                    url="https://api.nixplay.com/album/42/items/",
                    headers={"Content-Type": "application/json"},
                    json=lambda: {"pictures": [{"picture_id": 7, "original_url": "https://cdn.example/7.jpg", "sort_date": "2026-05-01T00:00:00Z"}]},
                ),
            ]
            albums = client2.list_albums()
            self.assertEqual(albums[0]["id"], "42")
            self.assertEqual(albums[0]["hint_urls"], ["/album/42/items/"])
            photos = client2.list_album_photos(albums[0]["id"], hint_urls=albums[0]["hint_urls"])
            self.assertEqual(len(photos), 1)
            self.assertEqual(photos[0]["url"], "https://cdn.example/7.jpg")
            # S3 presigned download uses clean requests.get without session Authorization header
            from unittest.mock import patch

            with patch("nixframe.sync.requests.get") as mock_clean_get:
                mock_clean_get.return_value = MagicMock(status_code=200, headers={}, content=b"jpeg-bytes")
                raw = client2.download_photo("https://nixplay-prod-original.s3.us-west-2.amazonaws.com/x.jpg?AWSAccessKeyId=1")
                self.assertEqual(raw, b"jpeg-bytes")
                passed_headers = mock_clean_get.call_args.kwargs["headers"]
                self.assertNotIn("Authorization", passed_headers)
                self.assertNotIn("Cookie", passed_headers)

            # Video items are included with media_type='video' and prefer MP4 previewUrl; dbDateCreated/mediaItemId are parsed
            mock_session.get.side_effect = None
            mock_session.get.return_value = MagicMock(
                status_code=200,
                url="https://api.nixplay.com/v3/playlists/8226123/slides",
                headers={"Content-Type": "application/json"},
                json=lambda: [
                    {"mediaItemId": 10, "mediaType": "video", "originalUrl": "https://cdn.example/v.mov", "previewUrl": "https://cdn.example/v.mp4"},
                    {"mediaItemId": 11, "mediaType": "image", "originalUrl": "https://cdn.example/11.jpg", "previewUrl": "https://cdn.example/11p.jpg", "dbDateCreated": "2026-06-01T12:00:00Z"},
                ],
            )
            v3_photos = client2.list_album_photos("8226123")
            self.assertEqual(len(v3_photos), 2)
            self.assertEqual(v3_photos[0]["id"], "10")
            self.assertEqual(v3_photos[0]["media_type"], "video")
            self.assertEqual(v3_photos[0]["url"], "https://cdn.example/v.mp4")
            self.assertEqual(v3_photos[1]["id"], "11")
            self.assertEqual(v3_photos[1]["media_type"], "image")
            self.assertEqual(v3_photos[1]["taken_at"], "2026-06-01T12:00:00Z")
            self.assertEqual(v3_photos[1]["fallback_url"], "https://cdn.example/11p.jpg")

            # HTTP 429 aborts immediately without trying remaining candidate endpoints
            mock_session.get.reset_mock()
            mock_session.get.return_value = MagicMock(
                status_code=429,
                url="https://api.nixplay.com/v3/playlists/8226123/slides",
                headers={"Content-Type": "application/json", "Retry-After": "30"},
                text="Too Many Requests",
            )
            with self.assertRaises(RuntimeError) as rl_ctx:
                client2.list_album_photos("8226123")
            self.assertIn("429", str(rl_ctx.exception))
            self.assertEqual(mock_session.get.call_count, 1)

            # Rate limiting calls sleep_fn with configured request_delay
            sleeps: list[float] = []
            rl_client = NixplayClient(session=mock_session, request_delay=2.5, sleep_fn=sleeps.append)
            with patch("nixframe.sync.requests.get") as mock_clean_get:
                mock_clean_get.return_value = MagicMock(status_code=200, headers={}, content=b"a")
                rl_client.download_photo("https://cdn.example/1.jpg")
                rl_client.download_photo("https://cdn.example/2.jpg")
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 2.0)

            # NixplaySource.sync fails fast on first download error without requesting photo #2
            with tempfile.TemporaryDirectory() as tmp, patch("nixframe.sync.NixplayClient") as mock_cls:
                inst = mock_cls.return_value
                inst.list_albums.return_value = [{"id": "1", "name": "Album", "count": 2, "hint_urls": []}]
                inst.list_album_photos.return_value = [
                    {"id": "p1", "url": "https://cdn.example/1.jpg", "fallback_url": "", "filename": "1.jpg", "title": "1", "taken_at": "2026-01-02T00:00:00Z", "sort_index": 0},
                    {"id": "p2", "url": "https://cdn.example/2.jpg", "fallback_url": "", "filename": "2.jpg", "title": "2", "taken_at": "2026-01-01T00:00:00Z", "sort_index": 1},
                ]
                inst.download_photo.side_effect = RuntimeError("HTTP 400")
                cache = PhotoCache(Path(tmp) / "index.db", Path(tmp) / "cache")
                with self.assertRaises(RuntimeError) as sync_err:
                    NixplaySource("a@b.com", "pw").sync(cache, {"source": {"nixplay_album": "Album", "max_photos": 100, "request_delay_seconds": 1.5}, "cache": {"target_width": 1920, "target_height": 1080, "jpeg_quality": 88}})
                self.assertIn("Sync stopped", str(sync_err.exception))
                self.assertEqual(inst.download_photo.call_count, 1)
        finally:
            sync_logger.removeHandler(handler)


class PowerScheduleTests(unittest.TestCase):
    def test_daytime_and_overnight_windows(self) -> None:
        day_cfg = {"schedule_enabled": True, "on_time": "07:00", "off_time": "22:00", "active_days": [0, 1, 2, 3, 4, 5, 6]}
        self.assertTrue(is_schedule_active(day_cfg, datetime(2026, 11, 27, 12, 0)))
        self.assertFalse(is_schedule_active(day_cfg, datetime(2026, 11, 27, 23, 0)))

        night_cfg = {"schedule_enabled": True, "on_time": "20:00", "off_time": "06:00", "active_days": [0, 1, 2, 3, 4, 5, 6]}
        self.assertTrue(is_schedule_active(night_cfg, datetime(2026, 11, 27, 23, 30)))
        self.assertTrue(is_schedule_active(night_cfg, datetime(2026, 11, 27, 3, 0)))
        self.assertFalse(is_schedule_active(night_cfg, datetime(2026, 11, 27, 14, 0)))


class FakeJsonReq:
    def __init__(self, payload: dict, cookies: dict | None = None, app=None, path: str = "/"):
        self._payload = payload
        self.cookies = cookies or {}
        self.app = app
        self.path = path

    async def json(self):
        return self._payload


class ServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = Path(tempfile.mkdtemp())
        shutil.copytree(Path(__file__).resolve().parent.parent / "static", self._tmpdir / "static")
        self.nf = NixFrameApp(self._tmpdir)
        self.app = self.nf.build_web_app()
        await self.nf._on_startup(self.app)
        # Ensure initial background sync finishes before asserting demo playlist contents
        await self.nf.run_sync_once()

    async def asyncTearDown(self):
        await self.nf._on_cleanup(self.app)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    async def test_auth_middleware_and_public_display(self):
        # Unauthenticated API call returns 401
        unauth_req = make_mocked_request("GET", "/api/config", app=self.app)
        unauth_res = await auth_middleware(unauth_req, self.nf.handle_get_config)
        self.assertEqual(unauth_res.status, 401)

        # Public display state works without cookie and leaks no secrets
        disp_req = make_mocked_request("GET", "/api/display/state", app=self.app)
        disp_res = await auth_middleware(disp_req, self.nf.handle_display_state)
        self.assertEqual(disp_res.status, 200)
        disp_data = json.loads(disp_res.text)
        self.assertFalse(disp_data["setup_completed"])
        self.assertTrue(disp_data["is_default_password"])
        self.assertGreaterEqual(len(disp_data["playlist"]), 8)

        # Login with default password issues valid session cookie
        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        self.assertEqual(login_res.status, 200)
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value

        # Authenticated PUT /api/config succeeds and marks setup_completed=True
        authed_req = FakeJsonReq(
            {
                "slideshow": {
                    "transition": "ken-burns",
                    "duration_seconds": 15,
                    "show_clock": True,
                    "show_date": True,
                    "clock_style": "editorial",
                    "clock_position": "bottom-right",
                    "time_format": "24h",
                    "date_format": "long",
                    "include_videos": True,
                    "video_volume": 135,
                    "orientation": "270",
                }
            },
            cookies={SESSION_COOKIE_NAME: cookie_val},
            app=self.app,
            path="/api/config",
        )
        put_res = await auth_middleware(authed_req, self.nf.handle_put_config)  # type: ignore[arg-type]
        self.assertEqual(put_res.status, 200)
        put_data = json.loads(put_res.text)
        self.assertTrue(put_data["config"]["setup_completed"])
        self.assertEqual(put_data["config"]["slideshow"]["transition"], "ken-burns")
        self.assertTrue(put_data["config"]["slideshow"]["show_date"])
        self.assertEqual(put_data["config"]["slideshow"]["clock_style"], "editorial")
        self.assertEqual(put_data["config"]["slideshow"]["clock_position"], "bottom-right")
        self.assertEqual(put_data["config"]["slideshow"]["video_volume"], 100)
        self.assertEqual(put_data["config"]["slideshow"]["orientation"], "270")

        # Change admin password
        pw_res = await self.nf.handle_change_password(
            FakeJsonReq(
                {"current_password": DEFAULT_ADMIN_PASSWORD, "new_password": "custom-pw-123"},
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/auth/password",
            )  # type: ignore[arg-type]
        )
        self.assertEqual(pw_res.status, 200)
        self.assertFalse(json.loads(pw_res.text)["is_default_password"])

        # System status requires auth and returns metrics + logs when authenticated
        unauth_sys = await auth_middleware(
            make_mocked_request("GET", "/api/system", app=self.app),
            self.nf.handle_get_system,
        )
        self.assertEqual(unauth_sys.status, 401)

        sys_req = make_mocked_request(
            "GET",
            "/api/system?limit=50",
            headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
            app=self.app,
        )
        sys_res = await auth_middleware(sys_req, self.nf.handle_get_system)
        self.assertEqual(sys_res.status, 200)
        sys_data = json.loads(sys_res.text)
        self.assertIn("metrics", sys_data)
        self.assertIn("logs", sys_data)
        self.assertGreaterEqual(len(sys_data["logs"]), 1)

        clr_req = make_mocked_request(
            "POST",
            "/api/logs/clear",
            headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
            app=self.app,
        )
        clr_res = await auth_middleware(clr_req, self.nf.handle_clear_logs)
        self.assertEqual(clr_res.status, 200)

        # Failed Nixplay test writes diagnostic entry into Program Log
        np_res = await self.nf.handle_test_nixplay(
            FakeJsonReq({"email": "", "password": ""}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app)  # type: ignore[arg-type]
        )
        self.assertEqual(np_res.status, 400)
        log_msgs = [e["message"] for e in self.nf.log_handler.get_entries()]
        self.assertTrue(any("Nixplay connection test failed" in m for m in log_msgs))

        # Now Playing state updates and remote display commands require auth
        updated_np = self.nf._update_now_playing(
            {
                "state": "playing",
                "item": {
                    "id": "p1",
                    "title": "Beach Sunset",
                    "media_type": "image",
                    "url": "/photos/abc.jpg",
                    "index": 3,
                    "total": 10,
                },
            }
        )
        self.assertEqual(updated_np["state"], "playing")
        self.assertEqual(self.nf.current_status()["now_playing"]["item"]["title"], "Beach Sunset")

        unauth_cmd = await auth_middleware(
            make_mocked_request("POST", "/api/display/command", app=self.app),
            self.nf.handle_display_command,
        )
        self.assertEqual(unauth_cmd.status, 401)

        cmd_res = await auth_middleware(
            FakeJsonReq({"command": "next"}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app, path="/api/display/command"),  # type: ignore[arg-type]
            self.nf.handle_display_command,
        )
        self.assertEqual(cmd_res.status, 200)
        self.assertEqual(json.loads(cmd_res.text)["command"], "next")

        bad_cmd = await auth_middleware(
            FakeJsonReq({"command": "bogus"}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app, path="/api/display/command"),  # type: ignore[arg-type]
            self.nf.handle_display_command,
        )
        self.assertEqual(bad_cmd.status, 400)

    async def test_sync_progress_cb_and_album_switch(self):
        from unittest.mock import AsyncMock, patch

        events: list[dict] = []
        jpg_bytes = _make_jpeg(640, 360, (100, 120, 140))

        # Configure nixplay mode with initial album first, without running real network sync
        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value

        with patch.object(self.nf, "run_sync_once", new=AsyncMock(return_value=None)):
            req1 = FakeJsonReq(
                {
                    "source": {
                        "mode": "nixplay",
                        "nixplay_email": "a@b.com",
                        "nixplay_password": "secret-pw",
                        "nixplay_album": "Summer",
                    }
                },
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/config",
            )
            res1 = await auth_middleware(req1, self.nf.handle_put_config)  # type: ignore[arg-type]
            self.assertEqual(res1.status, 200)

            with patch("nixframe.sync.NixplayClient") as MockClient:
                inst = MockClient.return_value
                inst.list_albums.return_value = [{"id": "alb-1", "name": "Summer"}]
                inst.list_album_photos.return_value = [
                    {
                        "id": "p1",
                        "url": "https://cdn.example/p1.jpg",
                        "filename": "p1.jpg",
                        "title": "Summer 1",
                        "taken_at": "2026-06-01T12:00:00Z",
                        "sort_index": 0,
                        "media_type": "image",
                    },
                ]
                inst.download_photo.return_value = jpg_bytes

                src = NixplaySource("a@b.com", "secret-pw")
                res = src.sync(
                    self.nf.cache,
                    {
                        "source": {"nixplay_album": "Summer", "max_photos": 100, "request_delay_seconds": 0.0},
                        "cache": {"target_width": 640, "target_height": 360, "jpeg_quality": 85},
                    },
                    progress_cb=events.append,
                )

            self.assertEqual(res["total"], 1)
            self.assertEqual(res["added"], 1)
            phases = [e.get("phase") for e in events]
            self.assertIn("connecting", phases)
            self.assertIn("listing", phases)
            self.assertIn("downloading", phases)
            dl_events = [e for e in events if e.get("phase") == "downloading"]
            self.assertEqual(dl_events[-1]["current"], 1)
            self.assertEqual(dl_events[-1]["total"], 1)
            self.assertEqual(len(self.nf.cache.get_playlist("nixplay")), 1)

            # Switch album: old nixplay cache is cleared immediately and display state reports syncing
            req2 = FakeJsonReq(
                {"source": {"nixplay_album": "Winter"}},
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/config",
            )
            res2 = await auth_middleware(req2, self.nf.handle_put_config)  # type: ignore[arg-type]
            self.assertEqual(res2.status, 200)

        self.assertEqual(self.nf.cache.get_playlist("nixplay"), [])
        disp_payload = self.nf.display_state_payload()
        self.assertEqual(disp_payload["playlist"], [])
        self.assertEqual(disp_payload["sync"]["state"], "syncing")
        self.assertIn("Winter", disp_payload["sync"]["message"])

    async def test_touch_detection_session_and_reboot_endpoints(self):
        from unittest.mock import MagicMock, patch

        # Touch display detection against fake sysfs input hierarchy
        with tempfile.TemporaryDirectory() as sys_dir:
            root = Path(sys_dir)
            mouse_cap = root / "input0" / "capabilities"
            mouse_cap.mkdir(parents=True)
            (root / "input0" / "name").write_text("USB Optical Mouse", encoding="utf-8")
            (mouse_cap / "ev").write_text("17\n", encoding="utf-8")
            (mouse_cap / "prop").write_text("0\n", encoding="utf-8")

            pad_cap = root / "input1" / "capabilities"
            pad_cap.mkdir(parents=True)
            (root / "input1" / "name").write_text("SynPS/2 Synaptics TouchPad", encoding="utf-8")
            (pad_cap / "ev").write_text("b\n", encoding="utf-8")
            (pad_cap / "prop").write_text("1\n", encoding="utf-8")

            none_detected = detect_touch_display(root)
            self.assertFalse(none_detected["detected"])

            ts_cap = root / "input2" / "capabilities"
            ts_cap.mkdir(parents=True)
            (root / "input2" / "name").write_text("raspberrypi-ts", encoding="utf-8")
            (ts_cap / "ev").write_text("b\n", encoding="utf-8")
            (ts_cap / "prop").write_text("2\n", encoding="utf-8")

            detected = detect_touch_display(root)
            self.assertTrue(detected["detected"])
            self.assertEqual(detected["devices"], ["raspberrypi-ts"])

        # display_state_payload includes touch info and /touch route is public
        self.assertIn("touch", self.nf.display_state_payload())
        touch_page_req = make_mocked_request("GET", "/touch", app=self.app)
        touch_page_res = await auth_middleware(touch_page_req, self.nf.handle_touch_page)
        self.assertEqual(touch_page_res.status, 200)

        # Remote / transportless / proxied /api/touch/session requests are rejected (403)
        remote_req = make_mocked_request("POST", "/api/touch/session", app=self.app)
        remote_res = await auth_middleware(remote_req, self.nf.handle_touch_session)
        self.assertEqual(remote_res.status, 403)

        proxied_transport = MagicMock()
        proxied_transport.get_extra_info.return_value = ("127.0.0.1", 51234)
        proxied_req = make_mocked_request(
            "POST",
            "/api/touch/session",
            headers={"X-Forwarded-For": "192.168.1.99"},
            transport=proxied_transport,
            app=self.app,
        )
        proxied_res = await auth_middleware(proxied_req, self.nf.handle_touch_session)
        self.assertEqual(proxied_res.status, 403)

        # Genuine local loopback request obtains valid session cookie for /touch settings
        loop_transport = MagicMock()
        loop_transport.get_extra_info.return_value = ("127.0.0.1", 51235)
        loop_req = make_mocked_request("POST", "/api/touch/session", transport=loop_transport, app=self.app)
        loop_res = await auth_middleware(loop_req, self.nf.handle_touch_session)
        self.assertEqual(loop_res.status, 200)
        touch_cookie = loop_res.cookies[SESSION_COOKIE_NAME].value

        cfg_res = await auth_middleware(
            make_mocked_request(
                "GET",
                "/api/config",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={touch_cookie}"},
                app=self.app,
            ),
            self.nf.handle_get_config,
        )
        self.assertEqual(cfg_res.status, 200)

        # Reboot endpoint requires auth
        unauth_reboot = await auth_middleware(
            make_mocked_request("POST", "/api/system/reboot", app=self.app),
            self.nf.handle_reboot,
        )
        self.assertEqual(unauth_reboot.status, 401)

        # Non-Linux reboot returns 501 cleanly without executing shutdown
        with patch("platform.system", return_value="Darwin"):
            darwin_req = make_mocked_request(
                "POST",
                "/api/system/reboot",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={touch_cookie}"},
                app=self.app,
            )
            darwin_res = await auth_middleware(darwin_req, self.nf.handle_reboot)
            self.assertEqual(darwin_res.status, 501)

        # Mocked Linux reboot schedules host reboot cleanly without actually rebooting
        with patch("platform.system", return_value="Linux"), patch(
            "nixframe.server.trigger_host_reboot", return_value=(True, "Rebooting Raspberry Pi...")
        ) as mock_reboot:
            reboot_req = make_mocked_request(
                "POST",
                "/api/system/reboot",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={touch_cookie}"},
                app=self.app,
            )
            reboot_res = await auth_middleware(reboot_req, self.nf.handle_reboot)
            self.assertEqual(reboot_res.status, 200)
            self.assertTrue(json.loads(reboot_res.text)["ok"])
            await asyncio.sleep(0.9)
            self.assertTrue(mock_reboot.called)

    async def test_five_minute_inactivity_and_explicit_logout(self):
        self.assertEqual(SESSION_TTL_SECONDS, 300)

        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        self.assertEqual(login_res.status, 200)
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value
        self.assertEqual(int(login_res.cookies[SESSION_COOKIE_NAME]["max-age"]), 300)

        # Active request (no poll=1) slides the 5-minute cookie forward
        active_res = await auth_middleware(
            make_mocked_request(
                "GET",
                "/api/status",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_get_status,
        )
        self.assertEqual(active_res.status, 200)
        self.assertIn(SESSION_COOKIE_NAME, active_res.cookies)
        self.assertEqual(int(active_res.cookies[SESSION_COOKIE_NAME]["max-age"]), 300)

        # Passive poll request (?poll=1) does NOT refresh/slide the session cookie
        poll_res = await auth_middleware(
            make_mocked_request(
                "GET",
                "/api/status?poll=1",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_get_status,
        )
        self.assertEqual(poll_res.status, 200)
        self.assertNotIn(SESSION_COOKIE_NAME, poll_res.cookies)

        # Keepalive endpoint slides session when authenticated, fails 401 when not
        unauth_ka = await auth_middleware(
            make_mocked_request("POST", "/api/auth/keepalive", app=self.app),
            self.nf.handle_keepalive,
        )
        self.assertEqual(unauth_ka.status, 401)
        ka_res = await auth_middleware(
            make_mocked_request(
                "POST",
                "/api/auth/keepalive",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_keepalive,
        )
        self.assertEqual(ka_res.status, 200)
        self.assertIn(SESSION_COOKIE_NAME, ka_res.cookies)

        # Explicit logout deletes cookie and revokes token immediately server-side
        logout_res = await auth_middleware(
            make_mocked_request(
                "POST",
                "/logout",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_logout,
        )
        self.assertEqual(logout_res.status, 200)
        after_logout = await auth_middleware(
            make_mocked_request(
                "GET",
                "/api/config",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_get_config,
        )
        self.assertEqual(after_logout.status, 401)


if __name__ == "__main__":
    unittest.main()
