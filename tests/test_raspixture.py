"""Unit and integration tests for RasPixture."""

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

from raspixture.auth import (
    DEFAULT_ADMIN_PASSWORD,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    hash_password,
    verify_password,
    verify_session_token,
)
from raspixture.cache import CachedPhotoInput, PhotoCache
from raspixture.config import ConfigStore
from raspixture.holidays import HolidayService, compute_offline_country_holidays, compute_religious_holidays
from raspixture.power import is_schedule_active
from raspixture.server import RasPixtureApp, auth_middleware
from raspixture.sync import (
    ApplePhotosClient,
    ApplePhotosSource,
    GooglePhotosClient,
    GooglePhotosSource,
    NixplayClient,
    NixplaySource,
    _effective_target_size,
    extract_icloud_shared_token,
)
from raspixture.system_info import RingBufferLogHandler, SystemMonitor, build_display_info, detect_display_info, detect_touch_display
from raspixture.updater import UpdateManager, is_newer_version, normalize_github_repo, parse_changelog_markdown
from raspixture.weather import WeatherService, classify_us_aqi, map_metno_symbol, map_wmo_code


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

            # Calendar & Weather sanitization and clamping
            store.update(
                {
                    "calendar": {
                        "enabled": True,
                        "size_percent": 90,
                        "landscape_position": "left",
                        "portrait_position": "top",
                        "week_start": "monday",
                        "font_family": "editorial",
                        "font_size": 200,
                        "font_weight": "bold",
                        "font_style": "italic",
                        "text_color": "#ABCDEF",
                        "accent_color": "not-a-color",
                        "background_color": "#112233",
                        "background_opacity": 10,
                        "show_week_numbers": True,
                        "panel_show_time": True,
                        "panel_show_date": True,
                        "holidays_enabled": True,
                        "holiday_countries": ["us", "CA", "ZZ"],
                        "holiday_religions": ["Christian", "jewish", "invalid"],
                        "holiday_color": "#ff8800",
                        "show_holiday_names": True,
                    },
                    "weather": {
                        "enabled": True,
                        "provider": "met-no",
                        "location": "  Seattle, WA  ",
                        "units": "metric",
                        "refresh_interval_hours": 12,
                        "show_forecast": True,
                        "forecast_days": 14,
                        "current_fields": {"air_quality": False, "wind": True},
                        "forecast_fields": {"humidity": True, "air_quality": True},
                    },
                }
            )
            cw = store.get()
            self.assertTrue(cw["calendar"]["enabled"])
            self.assertEqual(cw["calendar"]["size_percent"], 50)
            self.assertEqual(cw["calendar"]["landscape_position"], "left")
            self.assertEqual(cw["calendar"]["portrait_position"], "top")
            self.assertEqual(cw["calendar"]["week_start"], "monday")
            self.assertEqual(cw["calendar"]["font_family"], "editorial")
            self.assertEqual(cw["calendar"]["font_size"], 150)
            self.assertEqual(cw["calendar"]["text_color"], "#abcdef")
            self.assertEqual(cw["calendar"]["accent_color"], "#4f8cff")
            self.assertEqual(cw["calendar"]["background_opacity"], 30)
            self.assertTrue(cw["calendar"]["show_week_numbers"])
            self.assertTrue(cw["calendar"]["panel_show_time"])
            self.assertTrue(cw["calendar"]["panel_show_date"])
            self.assertTrue(cw["calendar"]["holidays_enabled"])
            self.assertEqual(cw["calendar"]["holiday_countries"], ["CA", "US"])
            self.assertEqual(cw["calendar"]["holiday_religions"], ["christian", "jewish"])
            self.assertEqual(cw["calendar"]["holiday_color"], "#ff8800")

            self.assertTrue(cw["weather"]["enabled"])
            self.assertEqual(cw["weather"]["provider"], "met-no")
            self.assertEqual(cw["weather"]["location"], "Seattle, WA")
            self.assertEqual(cw["weather"]["units"], "metric")
            self.assertEqual(cw["weather"]["refresh_interval_hours"], 4)
            self.assertEqual(cw["weather"]["forecast_days"], 7)
            self.assertFalse(cw["weather"]["current_fields"]["air_quality"])
            self.assertTrue(cw["weather"]["forecast_fields"]["humidity"])
            self.assertTrue(cw["weather"]["forecast_fields"]["air_quality"])

            # Updater config sanitization and clamping
            store.update(
                {
                    "updater": {
                        "repo": "  owner/raspixture  ",
                        "channel": "releases",
                        "branch": "../bad",
                        "auto_check": True,
                        "auto_update": True,
                        "check_interval_hours": 500,
                        "auto_update_window_only": True,
                    }
                }
            )
            upd = store.get()["updater"]
            self.assertEqual(upd["repo"], "owner/raspixture")
            self.assertEqual(upd["channel"], "releases")
            self.assertEqual(upd["branch"], "main")
            self.assertEqual(upd["check_interval_hours"], 720)
            self.assertTrue(upd["auto_update"])
            self.assertTrue(upd["auto_update_window_only"])

            # Check frequency snaps to Daily (24), Weekly (168), Monthly (720)
            store.update({"updater": {"check_interval_hours": 6}})
            self.assertEqual(store.get()["updater"]["check_interval_hours"], 24)
            store.update({"updater": {"check_interval_hours": 168}})
            self.assertEqual(store.get()["updater"]["check_interval_hours"], 168)

            # Single exclusive source mode supports google_photos and apple_photos
            store.update({"source": {"mode": "google_photos", "google_photos_url": "https://photos.app.goo.gl/abc123"}})
            self.assertEqual(store.get()["source"]["mode"], "google_photos")
            self.assertEqual(store.get()["source"]["google_photos_url"], "https://photos.app.goo.gl/abc123")
            store.update({"source": {"mode": "apple_photos", "apple_photos_url": "https://www.icloud.com/sharedalbum/#B0z123456789"}})
            self.assertEqual(store.get()["source"]["mode"], "apple_photos")
            self.assertEqual(store.get()["source"]["apple_photos_url"], "https://www.icloud.com/sharedalbum/#B0z123456789")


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

            # Thumbnail generation, caching, invalidation, and cleanup
            img_item = without_videos[0]
            self.assertIsNotNone(img_item["thumb_url"])
            self.assertIsNone(with_videos[0]["thumb_url"])
            cached_name = Path(img_item["url"]).name
            thumb_path = cache.get_thumbnail_path(cached_name, max_size=300)
            self.assertIsNotNone(thumb_path)
            assert thumb_path is not None
            self.assertTrue(thumb_path.is_file())
            with Image.open(thumb_path) as thumb_img:
                self.assertLessEqual(thumb_img.width, 300)
                self.assertLessEqual(thumb_img.height, 300)

            # Video and missing files return None for thumbnails
            video_name = Path(with_videos[0]["url"]).name
            self.assertIsNone(cache.get_thumbnail_path(video_name))
            self.assertIsNone(cache.get_thumbnail_path("does-not-exist.jpg"))

            # Deleting photo via replace_source_set also removes its thumbnail
            cache.replace_source_set("demo", set())
            self.assertFalse(thumb_path.exists())


class SystemMonitorTests(unittest.TestCase):
    def test_ring_buffer_logging_and_metrics_snapshot(self) -> None:
        import logging

        handler = RingBufferLogHandler(maxlen=5)
        test_logger = logging.getLogger("raspixture.test_ring")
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
            snap = SystemMonitor(Path(tmp)).snapshot(["http://raspixture.local:8420"])
            self.assertIn("hardware", snap)
            self.assertGreaterEqual(snap["hardware"]["cores"], 1)
            self.assertIn("usage_percent", snap["cpu"])
            self.assertGreater(snap["storage"]["total_bytes"], 0)
            self.assertEqual(snap["network"]["urls"], ["http://raspixture.local:8420"])
            self.assertIn("display", snap)

        # Display aspect ratio detection & reduction
        r169 = build_display_info(1920, 1080, source="drm")
        self.assertEqual(r169["ratio"], "16:9")
        self.assertEqual(r169["orientation"], "landscape")
        r43 = build_display_info(1024, 768, source="drm")
        self.assertEqual(r43["ratio"], "4:3")
        r1610_port = build_display_info(1200, 1920, source="display")
        self.assertEqual(r1610_port["ratio"], "16:10")
        self.assertEqual(r1610_port["orientation"], "portrait")
        r_ultra = build_display_info(3440, 1440, source="display")
        self.assertEqual(r_ultra["ratio"], "21:9")

        # Linux DRM sysfs detection
        with tempfile.TemporaryDirectory() as drm_tmp:
            root = Path(drm_tmp)
            disc = root / "card0-HDMI-A-1"
            disc.mkdir()
            (disc / "status").write_text("disconnected\n", encoding="utf-8")
            (disc / "modes").write_text("1920x1080\n", encoding="utf-8")

            conn = root / "card0-HDMI-A-2"
            conn.mkdir()
            (conn / "status").write_text("connected\n", encoding="utf-8")
            (conn / "modes").write_text("1680x1050\n1280x720\n", encoding="utf-8")

            det = detect_display_info(root)
            self.assertTrue(det["detected"])
            self.assertEqual(det["width"], 1680)
            self.assertEqual(det["height"], 1050)
            self.assertEqual(det["ratio"], "16:10")
            self.assertEqual(det["source"], "drm")


class NixplayClientTests(unittest.TestCase):
    def test_session_credential_and_diagnostic_logging_without_leaking_secrets(self) -> None:
        import logging
        from unittest.mock import MagicMock

        handler = RingBufferLogHandler(maxlen=50)
        sync_logger = logging.getLogger("raspixture.sync")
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

            with patch("raspixture.sync.requests.get") as mock_clean_get:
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
            with patch("raspixture.sync.requests.get") as mock_clean_get:
                mock_clean_get.return_value = MagicMock(status_code=200, headers={}, content=b"a")
                rl_client.download_photo("https://cdn.example/1.jpg")
                rl_client.download_photo("https://cdn.example/2.jpg")
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 2.0)

            # NixplaySource.sync fails fast on first download error without requesting photo #2
            with tempfile.TemporaryDirectory() as tmp, patch("raspixture.sync.NixplayClient") as mock_cls:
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


class WeatherServiceTests(unittest.TestCase):
    def test_aqi_and_condition_mappers(self) -> None:
        self.assertEqual(classify_us_aqi(25), ("Good", "good"))
        self.assertEqual(classify_us_aqi(85), ("Moderate", "moderate"))
        self.assertEqual(classify_us_aqi(130), ("Sensitive", "usg"))
        self.assertEqual(classify_us_aqi(175), ("Unhealthy", "unhealthy"))
        self.assertEqual(classify_us_aqi(250), ("Very Unhealthy", "very-unhealthy"))
        self.assertEqual(classify_us_aqi(350), ("Hazardous", "hazardous"))

        self.assertEqual(map_wmo_code(0, is_day=True), ("clear-day", "Clear"))
        self.assertEqual(map_wmo_code(0, is_day=False), ("clear-night", "Clear"))
        self.assertEqual(map_wmo_code(63, is_day=True)[0], "rain")
        self.assertEqual(map_wmo_code(95, is_day=True)[0], "thunderstorm")
        self.assertEqual(map_metno_symbol("partlycloudy_night"), ("partly-cloudy-night", "Partly Cloudy"))
        self.assertEqual(map_metno_symbol("heavyrain"), ("rain", "Heavy Rain"))

    def test_open_meteo_with_aqi_geocoding_and_cache(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            mock_session = MagicMock()
            mock_session.headers = {}

            def _fake_get(url, params=None, headers=None, timeout=15):
                resp = MagicMock(status_code=200)
                if "geocoding-api.open-meteo.com" in url:
                    if params and params.get("name") == "Austin, TX":
                        resp.json.return_value = {}
                    else:
                        resp.json.return_value = {
                            "results": [
                                {"name": "Austin", "admin1": "Minnesota", "country": "United States", "country_code": "US", "latitude": 43.66, "longitude": -92.97},
                                {"name": "Austin", "admin1": "Texas", "country": "United States", "country_code": "US", "latitude": 30.27, "longitude": -97.74},
                            ]
                        }
                elif "air-quality-api.open-meteo.com" in url:
                    resp.json.return_value = {
                        "current": {"us_aqi": 34},
                        "hourly": {
                            "time": ["2026-12-22T12:00", "2026-12-23T12:00", "2026-12-23T15:00", "2026-12-24T12:00"],
                            "us_aqi": [34, 42, 61, 29],
                        },
                    }
                elif "api.open-meteo.com" in url:
                    resp.json.return_value = {
                        "current": {
                            "temperature_2m": 72.4,
                            "relative_humidity_2m": 45,
                            "weather_code": 2,
                            "wind_speed_10m": 8.6,
                            "is_day": 1,
                        },
                        "daily": {
                            "time": ["2026-12-22", "2026-12-23", "2026-12-24"],
                            "weather_code": [2, 61, 0],
                            "temperature_2m_max": [76.2, 68.1, 71.0],
                            "temperature_2m_min": [55.4, 51.0, 49.5],
                            "wind_speed_10m_max": [11.2, 14.8, 7.1],
                            "relative_humidity_2m_mean": [50, 82, 40],
                        },
                    }
                return resp

            mock_session.get.side_effect = _fake_get
            cache_file = Path(tmp) / "weather_cache.json"
            svc = WeatherService(cache_file, session=mock_session)
            snap = svc.fetch(
                {
                    "provider": "open-meteo",
                    "location": "Austin, TX",
                    "units": "imperial",
                    "forecast_days": 2,
                    "current_fields": {"air_quality": True},
                    "forecast_fields": {"air_quality": True},
                },
                save=True,
            )

            self.assertEqual(snap["location_name"], "Austin, Texas")
            self.assertEqual(snap["current"]["temp"], 72)
            self.assertEqual(snap["current"]["high"], 76)
            self.assertEqual(snap["current"]["low"], 55)
            self.assertEqual(snap["current"]["icon"], "partly-cloudy-day")
            self.assertEqual(snap["current"]["aqi"], 34)
            self.assertEqual(snap["current"]["aqi_category"], "Good")
            self.assertEqual(len(snap["forecast"]), 2)
            self.assertEqual(snap["forecast"][0]["date"], "2026-12-23")
            self.assertEqual(snap["forecast"][0]["aqi"], 61)
            self.assertEqual(snap["forecast"][0]["aqi_level"], "moderate")
            self.assertTrue(cache_file.is_file())

            # Reloading from disk preserves cached snapshot
            svc2 = WeatherService(cache_file, session=mock_session)
            self.assertIsNotNone(svc2.snapshot)
            assert svc2.snapshot is not None
            self.assertEqual(svc2.snapshot["location_name"], "Austin, Texas")

    def test_met_no_nws_and_wttr_providers(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            mock_session = MagicMock()
            mock_session.headers = {}

            def _fake_get(url, params=None, headers=None, timeout=15):
                resp = MagicMock(status_code=200)
                if "api.met.no" in url:
                    resp.json.return_value = {
                        "properties": {
                            "timeseries": [
                                {
                                    "time": "2026-12-22T12:00:00Z",
                                    "data": {
                                        "instant": {"details": {"air_temperature": 10.0, "relative_humidity": 70.0, "wind_speed": 5.0}},
                                        "next_1_hours": {"summary": {"symbol_code": "clearsky_day"}},
                                    },
                                },
                                {
                                    "time": "2026-12-23T12:00:00Z",
                                    "data": {
                                        "instant": {"details": {"air_temperature": 15.0, "relative_humidity": 80.0, "wind_speed": 6.0}},
                                        "next_6_hours": {"summary": {"symbol_code": "rain"}},
                                    },
                                },
                            ]
                        }
                    }
                elif "api.weather.gov/points/" in url:
                    resp.json.return_value = {
                        "properties": {
                            "forecast": "https://api.weather.gov/gridpoints/SEW/1,1/forecast",
                            "forecastHourly": "https://api.weather.gov/gridpoints/SEW/1,1/forecast/hourly",
                        }
                    }
                elif "forecast/hourly" in url:
                    resp.json.return_value = {
                        "properties": {
                            "periods": [
                                {"temperature": 50, "temperatureUnit": "F", "windSpeed": "10 mph", "relativeHumidity": {"value": 65}, "shortForecast": "Sunny", "isDaytime": True}
                            ]
                        }
                    }
                elif "gridpoints/SEW/1,1/forecast" in url:
                    resp.json.return_value = {
                        "properties": {
                            "periods": [
                                {"startTime": "2026-12-22T08:00:00-08:00", "temperature": 52, "temperatureUnit": "F", "windSpeed": "8 to 12 mph", "relativeHumidity": {"value": 60}, "shortForecast": "Sunny", "isDaytime": True},
                                {"startTime": "2026-12-22T20:00:00-08:00", "temperature": 38, "temperatureUnit": "F", "windSpeed": "5 mph", "relativeHumidity": {"value": 80}, "shortForecast": "Clear", "isDaytime": False},
                                {"startTime": "2026-12-23T08:00:00-08:00", "temperature": 48, "temperatureUnit": "F", "windSpeed": "15 mph", "relativeHumidity": {"value": 85}, "shortForecast": "Light Rain", "isDaytime": True},
                            ]
                        }
                    }
                elif "wttr.in" in url:
                    resp.json.return_value = {
                        "current_condition": [
                            {"temp_F": "60", "temp_C": "16", "windspeedMiles": "7", "windspeedKmph": "11", "humidity": "55", "weatherDesc": [{"value": "Partly cloudy"}]}
                        ],
                        "weather": [
                            {"date": "2026-12-22", "maxtempF": "64", "mintempF": "48", "maxtempC": "18", "mintempC": "9", "hourly": []},
                            {"date": "2026-12-23", "maxtempF": "62", "mintempF": "46", "maxtempC": "17", "mintempC": "8", "hourly": [{"windspeedMiles": "9", "humidity": "60", "weatherDesc": [{"value": "Light rain"}]}]},
                        ],
                    }
                return resp

            mock_session.get.side_effect = _fake_get
            svc = WeatherService(Path(tmp) / "w.json", session=mock_session)

            # MET Norway (10C -> 50F)
            met_snap = svc.fetch(
                {"provider": "met-no", "location": "47.61, -122.33", "units": "imperial", "forecast_days": 3, "current_fields": {"air_quality": False}, "forecast_fields": {"air_quality": False}},
                save=False,
            )
            self.assertEqual(met_snap["current"]["temp"], 50)
            self.assertEqual(met_snap["current"]["icon"], "clear-day")
            self.assertEqual(met_snap["forecast"][0]["icon"], "rain")

            # NOAA / NWS (metric conversion: 50F -> 10C)
            nws_snap = svc.fetch(
                {"provider": "nws", "location": "47.61, -122.33", "units": "metric", "forecast_days": 3, "current_fields": {"air_quality": False}, "forecast_fields": {"air_quality": False}},
                save=False,
            )
            self.assertEqual(nws_snap["current"]["temp"], 10)
            self.assertEqual(nws_snap["forecast"][0]["icon"], "rain")

            # wttr.in
            wttr_snap = svc.fetch(
                {"provider": "wttr", "location": "47.61, -122.33", "units": "imperial", "forecast_days": 3, "current_fields": {"air_quality": False}, "forecast_fields": {"air_quality": False}},
                save=False,
            )
            self.assertEqual(wttr_snap["current"]["temp"], 60)
            self.assertEqual(wttr_snap["forecast"][0]["high"], 62)


class HolidayServiceTests(unittest.TestCase):
    def test_countries_religions_dedup_and_nager_cache(self) -> None:
        from unittest.mock import MagicMock

        # Offline country holidays (2026)
        us_2026 = compute_offline_country_holidays(2026, "US")
        us_dates = {h["name"]: h["date"] for h in us_2026}
        self.assertEqual(us_dates["Independence Day"], "2026-07-04")
        self.assertEqual(us_dates["Thanksgiving Day"], "2026-11-26")
        self.assertEqual(us_dates["Christmas Day"], "2026-12-25")

        # Religious holidays across all 6 traditions
        chr_2026 = {h["name"]: h["date"] for h in compute_religious_holidays(2026, "christian")}
        self.assertEqual(chr_2026["Easter Sunday"], "2026-04-05")
        self.assertEqual(chr_2026["Good Friday"], "2026-04-03")

        jew_2026 = {h["name"]: h["date"] for h in compute_religious_holidays(2026, "jewish")}
        self.assertIn("Passover (Pesach)", jew_2026)
        self.assertIn("Rosh Hashanah", jew_2026)
        self.assertIn("Yom Kippur", jew_2026)
        self.assertIn("Hanukkah", jew_2026)

        isl_2026 = {h["name"] for h in compute_religious_holidays(2026, "islamic")}
        self.assertIn("Eid al-Fitr", isl_2026)
        self.assertIn("Eid al-Adha", isl_2026)

        hin_2026 = {h["name"]: h["date"] for h in compute_religious_holidays(2026, "hindu")}
        self.assertEqual(hin_2026["Diwali"], "2026-11-08")

        bud_2026 = {h["name"]: h["date"] for h in compute_religious_holidays(2026, "buddhist")}
        self.assertEqual(bud_2026["Vesak (Buddha's Birthday)"], "2026-05-31")

        lun_2026 = {h["name"]: h["date"] for h in compute_religious_holidays(2026, "lunar")}
        self.assertEqual(lun_2026["Lunar New Year"], "2026-02-17")

        # Multi-country + multi-religion merge deduplicates shared holidays (e.g. Christmas Day)
        with tempfile.TemporaryDirectory() as tmp:
            mock_session = MagicMock()
            mock_session.get.return_value = MagicMock(
                status_code=200,
                json=lambda: [
                    {"date": "2026-12-25", "name": "Christmas Day", "global": True},
                    {"date": "2026-07-04", "name": "Independence Day", "global": True},
                ],
            )
            svc = HolidayService(Path(tmp) / "holidays_cache.json", session=mock_session)
            merged = svc.get_holidays(2026, countries=["US"], religions=["christian", "jewish"], allow_network=True)
            xmas = [h for h in merged if h["date"] == "2026-12-25" and h["name"] == "Christmas Day"]
            self.assertEqual(len(xmas), 1)
            self.assertEqual(xmas[0]["kind"], "both")
            self.assertIn("United States", xmas[0]["sources"])
            self.assertIn("Christian", xmas[0]["sources"])

            # Subsequent call hits disk cache without re-querying Nager.Date
            self.assertEqual(mock_session.get.call_count, 1)
            svc2 = HolidayService(Path(tmp) / "holidays_cache.json", session=mock_session)
            svc2.get_holidays(2026, countries=["US"], religions=[], allow_network=True)
            self.assertEqual(mock_session.get.call_count, 1)


class UpdaterTests(unittest.TestCase):
    def _build_tar_bytes(self, files: dict[str, bytes]) -> bytes:
        import tarfile

        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, data in files.items():
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                tf.addfile(info, BytesIO(data))
        return buf.getvalue()

    def test_repo_normalization_and_semver(self) -> None:
        self.assertEqual(normalize_github_repo("alice/raspixture"), "alice/raspixture")
        self.assertEqual(normalize_github_repo("https://github.com/alice/raspixture.git"), "alice/raspixture")
        self.assertEqual(normalize_github_repo("git@github.com:alice/raspixture.git"), "alice/raspixture")
        self.assertEqual(normalize_github_repo("not-a-repo"), "")

        self.assertTrue(is_newer_version("v1.10.0", "v1.2.0"))
        self.assertFalse(is_newer_version("v1.2.0", "1.2.0"))
        self.assertFalse(is_newer_version("v1.1.9", "v1.2.0"))

        parsed = parse_changelog_markdown(
            "# Changelog\n\n## v1.2.0 — 2026-12-25\n- Lower CPU usage\n- Added sync log\n\n## v1.1.0 — 2026-12-20\n- Initial\n"
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["version"], "v1.2.0")
        self.assertEqual(parsed[0]["date"], "2026-12-25")
        self.assertEqual(parsed[0]["items"], ["Lower CPU usage", "Added sync log"])

    def test_github_check_install_preserve_data_and_rollback(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "app"
            data_dir = base / "data"
            (base / "raspixture").mkdir(parents=True)
            (base / "static").mkdir(parents=True)
            (base / "deploy").mkdir(parents=True)
            data_dir.mkdir(parents=True)

            (base / "main.py").write_text("# old main\n", encoding="utf-8")
            (base / "requirements.txt").write_text("aiohttp>=3.9,<4\n", encoding="utf-8")
            (base / "raspixture" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
            (base / "raspixture" / "server.py").write_text("VERSION = 'old'\n", encoding="utf-8")
            (base / "static" / "admin.html").write_text("<html>old</html>", encoding="utf-8")
            (base / "deploy" / "launch_kiosk.sh").write_text("#!/bin/bash\necho custom-kiosk\n", encoding="utf-8")
            (data_dir / "config.json").write_text('{"keep": true}', encoding="utf-8")

            good_tar = self._build_tar_bytes(
                {
                    "alice-raspixture-abc1234/main.py": b"# new main\n",
                    "alice-raspixture-abc1234/requirements.txt": b"aiohttp>=3.9,<4\n",
                    "alice-raspixture-abc1234/CHANGELOG.md": (
                        b"# Changelog\n\n"
                        b"## v1.1.0 \xe2\x80\x94 2026-12-22\n- Added sync log\n\n"
                        b"## v1.0.0 \xe2\x80\x94 2026-12-01\n- Initial release\n"
                    ),
                    "alice-raspixture-abc1234/raspixture/__init__.py": b'__version__ = "1.1.0"\n',
                    "alice-raspixture-abc1234/raspixture/server.py": b"VERSION = 'new'\n",
                    "alice-raspixture-abc1234/static/admin.html": b"<html>new</html>",
                    "alice-raspixture-abc1234/deploy/setup_pi.sh": b"#!/bin/bash\n",
                }
            )
            bad_tar = self._build_tar_bytes(
                {
                    "alice-raspixture-bad9999/main.py": b"# broken\n",
                    "alice-raspixture-bad9999/requirements.txt": b"aiohttp>=3.9,<4\n",
                    "alice-raspixture-bad9999/raspixture/__init__.py": b"",
                    "alice-raspixture-bad9999/raspixture/server.py": b"raise RuntimeError('broken import')\n",
                    "alice-raspixture-bad9999/static/admin.html": b"<html>broken</html>",
                }
            )
            traversal_tar = self._build_tar_bytes({"../escape.txt": b"nope"})

            mock_session = MagicMock()
            mock_session.headers = {}
            active_tar = {"bytes": good_tar}

            def _fake_get(url, stream=False, timeout=20, headers=None):
                resp = MagicMock(status_code=200, headers={})
                if "/commits/main" in url:
                    resp.json.return_value = {
                        "sha": "abc1234567890abcdef1234567890abcdef12345",
                        "html_url": "https://github.com/alice/raspixture/commit/abc1234",
                        "commit": {
                            "message": "Add awesome feature\nMore details",
                            "committer": {"date": "2026-12-22T10:00:00Z"},
                        },
                    }
                elif "/releases/latest" in url:
                    resp.json.return_value = {
                        "tag_name": "v1.2.0",
                        "name": "v1.2.0 Release",
                        "body": "- Feature A\n- Fix B",
                        "published_at": "2026-12-22T10:00:00Z",
                        "html_url": "https://github.com/alice/raspixture/releases/tag/v1.2.0",
                        "tarball_url": "https://api.github.com/repos/alice/raspixture/tarball/v1.2.0",
                    }
                elif "/contents/CHANGELOG.md" in url:
                    resp.text = (
                        "# Changelog\n\n"
                        "## v1.2.0 — 2026-12-22\n- Major speed boost\n- New changelog viewer\n\n"
                        "## v1.1.0 — 2026-12-20\n- Added sync log\n\n"
                        "## v1.0.0 — 2026-12-01\n- Initial release\n"
                    )
                elif "/tarball/" in url:
                    resp.iter_content.return_value = [active_tar["bytes"]]
                return resp

            mock_session.get.side_effect = _fake_get
            (base / "CHANGELOG.md").write_text("## v1.0.0 — 2026-12-01\n- Initial release\n", encoding="utf-8")
            mgr = UpdateManager(base, data_dir, session=mock_session)

            # Branch channel check pulls remote CHANGELOG.md highlights and includes local release_notes
            chk = mgr.check({"repo": "alice/raspixture", "channel": "branch", "branch": "main"})
            self.assertTrue(chk["update_available"])
            self.assertEqual(chk["latest"]["commit_short"], "abc1234")
            self.assertEqual(chk["latest"]["title"], "Add awesome feature")
            self.assertIsNotNone(chk["latest_changes"])
            self.assertEqual(chk["latest_changes"]["version"], "v1.2.0")
            self.assertIn("Major speed boost", chk["latest_changes"]["items"])
            # Pending changes include only versions newer than local v1.0.0 (v1.2.0 and v1.1.0, not v1.0.0)
            self.assertEqual([e["version"] for e in chk["pending_changes"]], ["v1.2.0", "v1.1.0"])
            self.assertEqual(chk["changelog_url"], "https://github.com/alice/raspixture/blob/main/CHANGELOG.md")
            self.assertEqual(len(chk["release_notes"]), 1)
            self.assertEqual(chk["release_notes"][0]["version"], "v1.0.0")

            # Releases channel check
            rel_chk = mgr.check({"repo": "alice/raspixture", "channel": "releases", "branch": "main"})
            self.assertTrue(rel_chk["update_available"])
            self.assertEqual(rel_chk["latest"]["tag"], "v1.2.0")

            # Install succeeds, preserves data/config.json and deploy/launch_kiosk.sh, writes version.json
            inst = mgr.install(
                {"repo": "alice/raspixture", "channel": "branch", "branch": "main"},
                run_pip=False,
                run_smoke_check=True,
            )
            self.assertTrue(inst["ok"])
            self.assertEqual((base / "raspixture" / "server.py").read_text(encoding="utf-8"), "VERSION = 'new'\n")
            self.assertEqual((data_dir / "config.json").read_text(encoding="utf-8"), '{"keep": true}')
            self.assertIn("custom-kiosk", (base / "deploy" / "launch_kiosk.sh").read_text(encoding="utf-8"))
            self.assertTrue((data_dir / "version.json").is_file())
            ver_json = json.loads((data_dir / "version.json").read_text(encoding="utf-8"))
            self.assertEqual(ver_json["version"], "1.1.0")
            self.assertEqual(ver_json["previous_version"], "1.0.0")
            self.assertEqual(inst["installed"]["version"], "1.1.0")
            self.assertEqual(mgr.get_local_version(refresh=True)["version"], "1.1.0")
            # recent_release_notes only includes entries since previous_version (v1.1.0), while release_notes has full log
            post_status = mgr.status_payload({"repo": "alice/raspixture", "channel": "branch", "branch": "main"})
            self.assertEqual([e["version"] for e in post_status["recent_release_notes"]], ["v1.1.0"])
            self.assertEqual([e["version"] for e in post_status["release_notes"]], ["v1.1.0", "v1.0.0"])
            # Even if version.json has a stale previous version, get_local_version reports the installed package version
            ver_json["version"] = "1.0.0"
            (data_dir / "version.json").write_text(json.dumps(ver_json), encoding="utf-8")
            self.assertEqual(mgr.get_local_version(refresh=True)["version"], "1.1.0")
            self.assertFalse(mgr.check({"repo": "alice/raspixture", "channel": "branch", "branch": "main"})["update_available"])

            # Path traversal archive is rejected without modifying code
            active_tar["bytes"] = traversal_tar
            with self.assertRaises(RuntimeError) as trav_ctx:
                mgr.install({"repo": "alice/raspixture", "channel": "releases"}, run_pip=False, run_smoke_check=True)
            self.assertIn("Unsafe path", str(trav_ctx.exception))

            # Broken code fails smoke check and automatically rolls back to previous working code
            active_tar["bytes"] = bad_tar
            with self.assertRaises(RuntimeError) as bad_ctx:
                mgr.install({"repo": "alice/raspixture", "channel": "releases"}, run_pip=False, run_smoke_check=True)
            self.assertIn("health check failed", str(bad_ctx.exception))
            self.assertEqual((base / "raspixture" / "server.py").read_text(encoding="utf-8"), "VERSION = 'new'\n")


class GoogleAndAppleSourcesTests(unittest.TestCase):
    def test_google_photos_client_and_sync(self) -> None:
        from unittest.mock import MagicMock, patch

        # Rejects non-Google URLs
        with self.assertRaises(ValueError):
            GooglePhotosClient(request_delay=0).list_album_items("https://example.com/album")

        jpg_bytes = _make_jpeg(800, 600, (90, 150, 210))
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        af_payload = json.dumps(
            [
                None,
                [
                    [
                        "AF1QipPhotoItemId00001",
                        ["https://lh3.googleusercontent.com/pw/photo-one", 1920, 1080],
                        1766000000000,
                    ],
                    [
                        "AF1QipVideoItemId00002",
                        ["https://lh3.googleusercontent.com/pw/video-two", 1280, 720, None, None, None, None, None, None, None, None, {"76647426": [15000]}],
                        1766100000000,
                    ],
                ],
            ]
        )
        fake_html = (
            '<html><head><meta property="og:title" content="Family Trip - Google Photos"></head>'
            f'<body><script>AF_initDataCallback({{key: "ds:1", hash: "1", data:{af_payload}, sideChannel: {{}}}});</script></body></html>'
        )

        mock_session = MagicMock()
        mock_session.headers = {}

        def _fake_get(url, allow_redirects=True, timeout=25):
            if "photos.app.goo.gl" in url:
                return MagicMock(status_code=200, url="https://photos.google.com/share/abc", text=fake_html, headers={"Content-Type": "text/html"})
            if "=m22" in url:
                return MagicMock(status_code=200, content=mp4_bytes, headers={"Content-Type": "video/mp4"})
            return MagicMock(status_code=200, content=jpg_bytes, headers={"Content-Type": "image/jpeg"})

        mock_session.get.side_effect = _fake_get
        client = GooglePhotosClient(session=mock_session, request_delay=0)
        info = client.list_album_items("https://photos.app.goo.gl/TestAlbum123")
        self.assertEqual(info["album_title"], "Family Trip")
        self.assertEqual(len(info["items"]), 2)
        self.assertEqual(info["items"][0]["media_type"], "image")
        self.assertEqual(info["items"][1]["media_type"], "video")

        with tempfile.TemporaryDirectory() as tmp, patch("raspixture.sync.GooglePhotosClient", return_value=client):
            cache = PhotoCache(Path(tmp) / "index.db", Path(tmp) / "cache")
            res = GooglePhotosSource("https://photos.app.goo.gl/TestAlbum123").sync(
                cache,
                {
                    "source": {"google_photos_url": "https://photos.app.goo.gl/TestAlbum123", "max_photos": 100, "request_delay_seconds": 0},
                    "slideshow": {"include_videos": True},
                    "cache": {"target_width": 800, "target_height": 600, "jpeg_quality": 85},
                },
            )
            self.assertEqual(res["source"], "google_photos")
            self.assertEqual(res["album"], "Family Trip")
            self.assertEqual(res["added"], 2)
            pl = cache.get_playlist("google_photos", max_photos=10, sort_order="newest", include_videos=True)
            self.assertEqual(len(pl), 2)
            self.assertEqual(pl[0]["media_type"], "video")
            self.assertEqual(pl[1]["media_type"], "image")

    def test_apple_photos_client_redirect_and_sync(self) -> None:
        from unittest.mock import MagicMock, patch

        self.assertEqual(extract_icloud_shared_token("https://www.icloud.com/sharedalbum/#B0z5qAGN1J12345"), "B0z5qAGN1J12345")
        self.assertEqual(extract_icloud_shared_token("B0z5qAGN1J12345"), "B0z5qAGN1J12345")
        with self.assertRaises(ValueError):
            extract_icloud_shared_token("https://example.com/#B0z5qAGN1J12345")

        jpg_bytes = _make_jpeg(800, 600, (210, 120, 80))
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        mock_session = MagicMock()
        mock_session.headers = {}
        post_calls: list[str] = []

        def _fake_post(url, json=None, headers=None, timeout=25):
            post_calls.append(url)
            if "webstream" in url and len(post_calls) == 1:
                return MagicMock(status_code=330, headers={"X-Apple-MMe-Host": "p42-sharedstreams.icloud.com"})
            if "webstream" in url:
                return MagicMock(
                    status_code=200,
                    headers={},
                    json=lambda: {
                        "streamName": "Summer Vacation",
                        "photos": [
                            {
                                "photoGuid": "guid-photo-1",
                                "caption": "Beach Day",
                                "dateCreated": "2026-07-01T12:00:00Z",
                                "derivatives": {
                                    "small": {"checksum": "chk-small", "width": 320, "height": 240, "fileSize": 1000},
                                    "large": {"checksum": "chk-large", "width": 1920, "height": 1080, "fileSize": 90000},
                                },
                            },
                            {
                                "photoGuid": "guid-video-2",
                                "caption": "Waves Clip",
                                "dateCreated": "2026-07-02T12:00:00Z",
                                "mediaAssetType": "video",
                                "derivatives": {
                                    "720p": {"checksum": "chk-vid-720", "width": 1280, "height": 720, "fileSize": 500000},
                                    "PosterFrame": {"checksum": "chk-poster", "width": 1280, "height": 720, "fileSize": 50000},
                                },
                            },
                        ],
                    },
                )
            return MagicMock(
                status_code=200,
                headers={},
                json=lambda: {
                    "items": {
                        "chk-large": {"url_location": "cvws.icloud-content.com", "url_path": "/p/photo1.jpg"},
                        "chk-vid-720": {"url_location": "cvws.icloud-content.com", "url_path": "/p/clip2.mp4"},
                    }
                },
            )

        mock_session.post.side_effect = _fake_post
        mock_session.get.side_effect = lambda url, timeout=30: MagicMock(
            status_code=200,
            content=mp4_bytes if url.endswith(".mp4") else jpg_bytes,
        )

        client = ApplePhotosClient(session=mock_session, request_delay=0)
        info = client.list_album_items("https://www.icloud.com/sharedalbum/#B0z5qAGN1J12345")
        self.assertEqual(info["album_title"], "Summer Vacation")
        self.assertTrue(any("p42-sharedstreams.icloud.com" in u for u in post_calls))
        self.assertEqual(len(info["items"]), 2)

        with tempfile.TemporaryDirectory() as tmp, patch("raspixture.sync.ApplePhotosClient", return_value=client):
            cache = PhotoCache(Path(tmp) / "index.db", Path(tmp) / "cache")
            res = ApplePhotosSource("https://www.icloud.com/sharedalbum/#B0z5qAGN1J12345").sync(
                cache,
                {
                    "source": {"apple_photos_url": "https://www.icloud.com/sharedalbum/#B0z5qAGN1J12345", "max_photos": 100, "request_delay_seconds": 0},
                    "slideshow": {"include_videos": True},
                    "cache": {"target_width": 800, "target_height": 600, "jpeg_quality": 85},
                },
            )
            self.assertEqual(res["source"], "apple_photos")
            self.assertEqual(res["album"], "Summer Vacation")
            self.assertEqual(res["added"], 2)
            pl = cache.get_playlist("apple_photos", max_photos=10, sort_order="newest", include_videos=True)
            self.assertEqual(len(pl), 2)
            self.assertEqual(pl[0]["title"], "Waves Clip")
            self.assertEqual(pl[0]["media_type"], "video")
            self.assertEqual(pl[1]["title"], "Beach Day")
            self.assertEqual(pl[1]["media_type"], "image")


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
        self.nf = RasPixtureApp(self._tmpdir)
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

        # Live display resolution report updates effective_display_info & status
        reported_di = self.nf._update_display_info({"width": 1600, "height": 1200})
        self.assertIsNotNone(reported_di)
        assert reported_di is not None
        self.assertEqual(reported_di["ratio"], "4:3")
        self.assertEqual(self.nf.current_status()["display_info"]["ratio"], "4:3")
        self.assertEqual(self.nf.current_status()["display_info"]["width"], 1600)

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

        # Jump display command requires item_id and broadcasts item_id
        jump_missing = await auth_middleware(
            FakeJsonReq({"command": "jump"}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app, path="/api/display/command"),  # type: ignore[arg-type]
            self.nf.handle_display_command,
        )
        self.assertEqual(jump_missing.status, 400)

        jump_ok = await auth_middleware(
            FakeJsonReq(
                {"command": "jump", "item_id": "demo:0:sunset-ridge"},
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/display/command",
            ),  # type: ignore[arg-type]
            self.nf.handle_display_command,
        )
        self.assertEqual(jump_ok.status, 200)
        self.assertEqual(json.loads(jump_ok.text)["item_id"], "demo:0:sunset-ridge")

        # Gallery playlist API requires auth and returns selected items + metadata
        unauth_pl = await auth_middleware(
            make_mocked_request("GET", "/api/playlist", app=self.app),
            self.nf.handle_get_playlist,
        )
        self.assertEqual(unauth_pl.status, 401)

        pl_req = make_mocked_request(
            "GET",
            "/api/playlist",
            headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
            app=self.app,
        )
        pl_res = await auth_middleware(pl_req, self.nf.handle_get_playlist)
        self.assertEqual(pl_res.status, 200)
        pl_data = json.loads(pl_res.text)
        self.assertGreaterEqual(len(pl_data["items"]), 8)
        self.assertEqual(pl_data["meta"]["source"], "demo")
        self.assertEqual(pl_data["meta"]["total_selected"], len(pl_data["items"]))
        self.assertEqual(pl_data["meta"]["photo_count"], len(pl_data["items"]))
        self.assertEqual(pl_data["meta"]["video_count"], 0)
        self.assertTrue(pl_data["items"][0]["thumb_url"].startswith("/photos/thumb/"))

        # Thumbnail route serves resized JPEG for existing cached image and 404 for missing
        first_filename = Path(pl_data["items"][0]["url"]).name
        thumb_req = make_mocked_request(
            "GET",
            f"/photos/thumb/{first_filename}",
            match_info={"filename": first_filename},
            app=self.app,
        )
        thumb_res = await auth_middleware(thumb_req, self.nf.handle_photo_thumb)
        self.assertEqual(thumb_res.status, 200)

        from aiohttp import web

        missing_thumb_req = make_mocked_request(
            "GET",
            "/photos/thumb/missing.jpg",
            match_info={"filename": "missing.jpg"},
            app=self.app,
        )
        with self.assertRaises(web.HTTPNotFound):
            await auth_middleware(missing_thumb_req, self.nf.handle_photo_thumb)

        # Weather endpoints require auth
        unauth_w = await auth_middleware(
            make_mocked_request("GET", "/api/weather", app=self.app),
            self.nf.handle_get_weather,
        )
        self.assertEqual(unauth_w.status, 401)

        # Refresh fails cleanly before calendar + weather are enabled
        ref_disabled = await auth_middleware(
            make_mocked_request(
                "POST",
                "/api/weather/refresh",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_refresh_weather,
        )
        self.assertEqual(ref_disabled.status, 400)

        # Test weather endpoint & calendar/weather config persistence
        from unittest.mock import patch

        fake_snap = {
            "provider": "open-meteo",
            "provider_label": "Open-Meteo",
            "location_query": "Seattle, WA",
            "location_name": "Seattle, Washington",
            "latitude": 47.61,
            "longitude": -122.33,
            "units": "imperial",
            "temp_unit": "°F",
            "wind_unit": "mph",
            "fetched_at": "2026-12-22T12:00:00+00:00",
            "current": {"temp": 48, "high": 52, "low": 40, "condition": "Rain", "icon": "rain", "wind_speed": 9, "humidity": 82, "aqi": 22, "aqi_category": "Good", "aqi_level": "good"},
            "forecast": [{"date": "2026-12-23", "high": 50, "low": 39, "condition": "Cloudy", "icon": "cloudy", "wind_speed": 8, "humidity": 78, "aqi": 25, "aqi_category": "Good", "aqi_level": "good"}],
        }
        with patch.object(self.nf.weather, "fetch", return_value=fake_snap):
            test_w_res = await auth_middleware(
                FakeJsonReq(
                    {"provider": "open-meteo", "location": "Seattle, WA", "units": "imperial", "forecast_days": 5},
                    cookies={SESSION_COOKIE_NAME: cookie_val},
                    app=self.app,
                    path="/api/weather/test",
                ),  # type: ignore[arg-type]
                self.nf.handle_test_weather,
            )
            self.assertEqual(test_w_res.status, 200)
            self.assertEqual(json.loads(test_w_res.text)["snapshot"]["location_name"], "Seattle, Washington")

            cw_put = await auth_middleware(
                FakeJsonReq(
                    {
                        "calendar": {"enabled": True, "size_percent": 32, "landscape_position": "left", "week_start": "monday"},
                        "weather": {"enabled": True, "location": "Seattle, WA", "refresh_interval_hours": 2, "forecast_days": 5},
                    },
                    cookies={SESSION_COOKIE_NAME: cookie_val},
                    app=self.app,
                    path="/api/config",
                ),  # type: ignore[arg-type]
                self.nf.handle_put_config,
            )
            self.assertEqual(cw_put.status, 200)
            disp_after = self.nf.display_state_payload()
            self.assertTrue(disp_after["calendar"]["enabled"])
            self.assertEqual(disp_after["calendar"]["size_percent"], 32)
            self.assertEqual(disp_after["calendar"]["landscape_position"], "left")
            self.assertTrue(disp_after["weather_config"]["enabled"])
            self.assertEqual(disp_after["weather_config"]["refresh_interval_hours"], 2)

            def _fetch_and_store(w_cfg, save=True):
                if save:
                    self.nf.weather.snapshot = fake_snap
                    self.nf.weather.last_error = None
                return fake_snap

            with patch.object(self.nf.weather, "fetch", side_effect=_fetch_and_store):
                # Weather works independently even when calendar is disabled
                w_only_put = await auth_middleware(
                    FakeJsonReq(
                        {
                            "calendar": {
                                "enabled": False,
                                "panel_show_time": True,
                                "panel_show_date": True,
                                "holidays_enabled": True,
                                "holiday_countries": ["US", "CA"],
                                "holiday_religions": ["christian", "jewish"],
                            },
                            "weather": {"enabled": True, "location": "Seattle, WA"},
                        },
                        cookies={SESSION_COOKIE_NAME: cookie_val},
                        app=self.app,
                        path="/api/config",
                    ),  # type: ignore[arg-type]
                    self.nf.handle_put_config,
                )
                self.assertEqual(w_only_put.status, 200)

                ref_ok = await auth_middleware(
                    make_mocked_request(
                        "POST",
                        "/api/weather/refresh",
                        headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                        app=self.app,
                    ),
                    self.nf.handle_refresh_weather,
                )
                self.assertEqual(ref_ok.status, 200)
                self.assertTrue(json.loads(ref_ok.text)["ok"])
                disp_state = self.nf.display_state_payload()
                self.assertFalse(disp_state["calendar"]["enabled"])
                self.assertTrue(disp_state["calendar"]["panel_show_time"])
                self.assertTrue(disp_state["weather_config"]["enabled"])
                self.assertEqual(disp_state["weather_data"]["snapshot"]["current"]["temp"], 48)
                self.assertGreater(len(disp_state["holidays"]), 5)

        # Holidays endpoint requires auth and supports custom countries/religions query
        unauth_hol = await auth_middleware(
            make_mocked_request("GET", "/api/holidays?offline=1", app=self.app),
            self.nf.handle_get_holidays,
        )
        self.assertEqual(unauth_hol.status, 401)

        hol_res = await auth_middleware(
            make_mocked_request(
                "GET",
                "/api/holidays?year=2026&countries=US,JP&religions=hindu,lunar&offline=1",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_get_holidays,
        )
        self.assertEqual(hol_res.status, 200)
        hol_data = json.loads(hol_res.text)
        hol_names = {h["name"] for h in hol_data["holidays"]}
        self.assertIn("Independence Day", hol_names)
        self.assertIn("Culture Day", hol_names)
        self.assertIn("Diwali", hol_names)
        self.assertIn("Lunar New Year", hol_names)

        # Updater endpoints require auth and work cleanly when mocked
        unauth_upd = await auth_middleware(
            make_mocked_request("GET", "/api/update/status", app=self.app),
            self.nf.handle_get_update_status,
        )
        self.assertEqual(unauth_upd.status, 401)

        fake_upd_status = {
            "status": "idle",
            "message": "Update available: main@deadbee",
            "last_checked_at": "2026-12-22T10:00:00+00:00",
            "last_error": None,
            "repo": "alice/raspixture",
            "channel": "branch",
            "branch": "main",
            "update_available": True,
            "latest": {"display": "main@deadbee", "commit": "deadbeef", "title": "New release"},
            "changelog": [{"sha": "deadbee", "message": "New release"}],
            "commits_behind": 1,
            "restart_required": False,
            "local": {"version": "1.0.0", "commit_short": "1111111"},
        }
        with patch.object(self.nf.updater, "check", return_value=fake_upd_status):
            chk_res = await auth_middleware(
                FakeJsonReq(
                    {"repo": "alice/raspixture", "channel": "branch", "branch": "main"},
                    cookies={SESSION_COOKIE_NAME: cookie_val},
                    app=self.app,
                    path="/api/update/check",
                ),  # type: ignore[arg-type]
                self.nf.handle_check_update,
            )
            self.assertEqual(chk_res.status, 200)
            self.assertTrue(json.loads(chk_res.text)["update_available"])

        with patch("platform.system", return_value="Darwin"), patch.object(
            self.nf.updater,
            "install",
            return_value={"ok": True, "installed": {"commit": "deadbeef"}, "deps_updated": False, "status": {**fake_upd_status, "status": "updated", "update_available": False}},
        ):
            inst_res = await auth_middleware(
                FakeJsonReq(
                    {"repo": "alice/raspixture", "channel": "branch", "branch": "main"},
                    cookies={SESSION_COOKIE_NAME: cookie_val},
                    app=self.app,
                    path="/api/update/install",
                ),  # type: ignore[arg-type]
                self.nf.handle_install_update,
            )
            self.assertEqual(inst_res.status, 200)
            inst_data = json.loads(inst_res.text)
            self.assertTrue(inst_data["ok"])
            self.assertFalse(inst_data["restarting"])

        # Google Photos & Apple Photos test endpoints require auth and return album summary when mocked
        unauth_gp = await auth_middleware(
            make_mocked_request("POST", "/api/google-photos/test", app=self.app),
            self.nf.handle_test_google_photos,
        )
        self.assertEqual(unauth_gp.status, 401)
        unauth_ap = await auth_middleware(
            make_mocked_request("POST", "/api/apple-photos/test", app=self.app),
            self.nf.handle_test_apple_photos,
        )
        self.assertEqual(unauth_ap.status, 401)

        with patch("raspixture.server.GooglePhotosClient") as MockGP:
            MockGP.return_value.list_album_items.return_value = {
                "album_title": "G-Album",
                "items": [{"media_type": "image"}, {"media_type": "video"}],
            }
            gp_res = await auth_middleware(
                FakeJsonReq({"url": "https://photos.app.goo.gl/abc"}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app, path="/api/google-photos/test"),  # type: ignore[arg-type]
                self.nf.handle_test_google_photos,
            )
            self.assertEqual(gp_res.status, 200)
            gp_data = json.loads(gp_res.text)
            self.assertEqual(gp_data["album_title"], "G-Album")
            self.assertEqual(gp_data["photo_count"], 1)
            self.assertEqual(gp_data["video_count"], 1)

        with patch("raspixture.server.ApplePhotosClient") as MockAP:
            MockAP.return_value.list_album_items.return_value = {
                "album_title": "iCloud Album",
                "items": [{"media_type": "image"}, {"media_type": "image"}],
            }
            ap_res = await auth_middleware(
                FakeJsonReq({"url": "https://www.icloud.com/sharedalbum/#B0z123456789"}, cookies={SESSION_COOKIE_NAME: cookie_val}, app=self.app, path="/api/apple-photos/test"),  # type: ignore[arg-type]
                self.nf.handle_test_apple_photos,
            )
            self.assertEqual(ap_res.status, 200)
            ap_data = json.loads(ap_res.text)
            self.assertEqual(ap_data["album_title"], "iCloud Album")
            self.assertEqual(ap_data["photo_count"], 2)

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

            with patch("raspixture.sync.NixplayClient") as MockClient:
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
            "raspixture.server.trigger_host_reboot", return_value=(True, "Rebooting Raspberry Pi...")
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

    async def test_cpu_optimizations_ws_blur_and_caching(self):
        from unittest.mock import AsyncMock, patch

        # 1. broadcast(exclude=sender) never echoes back to sender (prevents WS ping-pong storm)
        ws_sender = AsyncMock()
        ws_admin = AsyncMock()
        self.nf.websockets.add(ws_sender)
        self.nf.websockets.add(ws_admin)
        try:
            await self.nf.broadcast({"type": "now_playing", "now_playing": {"state": "playing"}}, exclude=ws_sender)
            self.assertEqual(ws_sender.send_str.await_count, 0)
            self.assertEqual(ws_admin.send_str.await_count, 1)
        finally:
            self.nf.websockets.discard(ws_sender)
            self.nf.websockets.discard(ws_admin)

        # 2. Pre-blurred background endpoint (/photos/blur/{filename}) is public, tiny, cached, and cleaned up
        playlist = self.nf.current_playlist()
        self.assertGreater(len(playlist), 0)
        first = playlist[0]
        self.assertTrue(first["blur_url"].startswith("/photos/blur/"))
        self.assertEqual(self.nf.cache.playlist_count("demo", 100, True), len(playlist))

        fname = first["url"].split("/")[-1]
        blur_req = make_mocked_request(
            "GET",
            f"/photos/blur/{fname}",
            match_info={"filename": fname},
            app=self.app,
        )
        blur_res = await auth_middleware(blur_req, self.nf.handle_photo_blur)
        self.assertEqual(blur_res.status, 200)
        blur_path = self.nf.cache.get_blur_bg_path(fname)
        self.assertIsNotNone(blur_path)
        assert blur_path is not None
        with Image.open(blur_path) as bimg:
            self.assertLessEqual(max(bimg.size), 64)

        # 3. UpdateManager caches git metadata across repeated status_payload() calls
        self.nf.updater.invalidate_local_cache()
        with patch("raspixture.updater._git_output", return_value="abc1234") as mock_git, patch(
            "raspixture.updater.detect_git_remote_repo", return_value="choongsoo/RasPixture"
        ) as mock_repo:
            v1 = self.nf.updater.status_payload({"repo": ""})
            first_git_calls = mock_git.call_count
            first_repo_calls = mock_repo.call_count
            v2 = self.nf.updater.status_payload({"repo": ""})
            self.assertEqual(v1["local"]["commit"], v2["local"]["commit"])
            self.assertEqual(mock_git.call_count, first_git_calls)
            self.assertEqual(mock_repo.call_count, first_repo_calls)

        # 4. SystemMonitor caches dir_size scan and invalidates on request
        with patch.object(self.nf.monitor, "_dir_size", return_value=12345) as mock_dir:
            s1 = self.nf.monitor.snapshot(["http://raspixture.local:8420"])
            s2 = self.nf.monitor.snapshot(["http://raspixture.local:8420"])
            self.assertEqual(s1["storage"]["cache_bytes"], s2["storage"]["cache_bytes"])
            self.assertEqual(mock_dir.call_count, 1)
            self.nf.monitor.invalidate_cache_size()
            self.nf.monitor.snapshot(["http://raspixture.local:8420"])
            self.assertEqual(mock_dir.call_count, 2)

        # 5. Manual sync trigger & sync history log record newly downloaded vs up-to-date runs
        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value
        # First clear demo cache so next manual sync downloads fresh items
        self.nf.cache.replace_source_set("demo", set())
        await self.nf.run_sync_once(trigger="manual")
        st1 = self.nf.current_status()
        self.assertGreaterEqual(len(st1["sync_history"]), 1)
        latest = st1["sync_history"][0]
        self.assertEqual(latest["trigger"], "manual")
        self.assertEqual(latest["status"], "ok")
        self.assertGreater(latest["added"], 0)
        self.assertGreater(len(latest["added_items"]), 0)
        self.assertIn("Downloaded", latest["message"])

        # Second manual sync with no new photos records added=0 ("up to date")
        await self.nf.run_sync_once(trigger="manual")
        latest2 = self.nf.current_status()["sync_history"][0]
        self.assertEqual(latest2["trigger"], "manual")
        self.assertEqual(latest2["added"], 0)
        self.assertIn("No new photos", latest2["message"])

        # Clear sync history endpoint works when authenticated
        clr_res = await auth_middleware(
            make_mocked_request(
                "POST",
                "/api/sync/history/clear",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"},
                app=self.app,
            ),
            self.nf.handle_clear_sync_history,
        )
        self.assertEqual(clr_res.status, 200)
        self.assertEqual(self.nf.current_status()["sync_history"], [])

    async def test_live_ui_update_broadcasts_and_weather_invalidation(self):
        from unittest.mock import AsyncMock

        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value

        ws_display = AsyncMock()
        self.nf.websockets.add(ws_display)
        try:
            # Configure Seattle weather first and seed its cached snapshot
            self.nf.config_store.update(
                {"weather": {"enabled": True, "location": "Seattle, WA", "units": "imperial", "provider": "open-meteo"}}
            )
            self.nf.weather.snapshot = {
                "provider": "open-meteo",
                "location_query": "Seattle, WA",
                "location_name": "Seattle, WA",
                "units": "imperial",
                "current": {"temp": 55},
                "forecast": [],
            }

            # 1. Pure UI change (Clock/Date/Calendar/Caption) broadcasts display_update WITHOUT reshuffling playlist
            ui_req = FakeJsonReq(
                {
                    "slideshow": {
                        "show_clock": True,
                        "show_date": True,
                        "show_caption": True,
                        "clock_style": "pill",
                        "time_format": "24h",
                    },
                    "calendar": {
                        "enabled": True,
                        "panel_show_time": True,
                        "panel_show_date": True,
                        "font_size": 120,
                    },
                },
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/config",
            )
            res = await auth_middleware(ui_req, self.nf.handle_put_config)  # type: ignore[arg-type]
            self.assertEqual(res.status, 200)
            self.assertGreaterEqual(ws_display.send_str.await_count, 1)
            msg1 = json.loads(ws_display.send_str.await_args_list[-1].args[0])
            self.assertEqual(msg1["type"], "display_update")
            self.assertTrue(msg1["slideshow"]["show_clock"])
            self.assertTrue(msg1["slideshow"]["show_date"])
            self.assertEqual(msg1["slideshow"]["time_format"], "24h")
            self.assertTrue(msg1["calendar"]["enabled"])
            self.assertTrue(msg1["calendar"]["panel_show_time"])
            self.assertNotIn("playlist", msg1)
            # Weather snapshot stays intact when weather identity did not change
            self.assertIsNotNone(msg1["weather_data"]["snapshot"])

            # 2. Changing weather location/units immediately clears stale snapshot before broadcasting
            w_req = FakeJsonReq(
                {
                    "weather": {
                        "enabled": True,
                        "location": "New York, NY",
                        "units": "metric",
                    }
                },
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/config",
            )
            res2 = await auth_middleware(w_req, self.nf.handle_put_config)  # type: ignore[arg-type]
            self.assertEqual(res2.status, 200)
            msg2 = json.loads(ws_display.send_str.await_args_list[-1].args[0])
            self.assertEqual(msg2["type"], "display_update")
            self.assertEqual(msg2["weather_config"]["location"], "New York, NY")
            self.assertEqual(msg2["weather_config"]["units"], "metric")
            self.assertIsNone(msg2["weather_data"]["snapshot"])

            # 3. Changing sort_order or include_videos DOES broadcast updated playlist
            pl_req = FakeJsonReq(
                {
                    "source": {"sort_order": "oldest"},
                    "slideshow": {"include_videos": False},
                },
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/config",
            )
            res3 = await auth_middleware(pl_req, self.nf.handle_put_config)  # type: ignore[arg-type]
            self.assertEqual(res3.status, 200)
            msg3 = json.loads(ws_display.send_str.await_args_list[-1].args[0])
            self.assertEqual(msg3["type"], "display_update")
            self.assertIn("playlist", msg3)
            self.assertGreater(len(msg3["playlist"]), 0)
        finally:
            self.nf.websockets.discard(ws_display)

    async def test_bugfix_no_cache_headers_safe_sanitize_reload_and_non_forced_power(self):
        from unittest.mock import AsyncMock, patch
        from raspixture import __version__
        from raspixture.config import sanitize_config

        # 1. sanitize_config handles None / empty / invalid numeric values safely without crashing
        bad_cfg = {
            "source": {"sync_interval_minutes": None, "request_delay_seconds": "", "max_photos": "bad"},
            "slideshow": {"duration_seconds": None, "transition_ms": "nan", "video_volume": True},
            "display_power": {"active_days": "not-a-list"},
            "cache": {"target_width": None, "target_height": "", "jpeg_quality": None},
            "calendar": {"enabled": True, "size_percent": None, "font_size": "", "background_opacity": None},
            "weather": {"enabled": True, "refresh_interval_hours": None, "forecast_days": ""},
            "updater": {"check_interval_hours": None},
        }
        clean = sanitize_config(bad_cfg)
        self.assertEqual(clean["source"]["sync_interval_minutes"], 60)
        self.assertEqual(clean["source"]["request_delay_seconds"], 1.5)
        self.assertEqual(clean["source"]["max_photos"], 100)
        self.assertEqual(clean["slideshow"]["duration_seconds"], 10)
        self.assertEqual(clean["slideshow"]["transition_ms"], 900)
        self.assertEqual(clean["slideshow"]["video_volume"], 50)
        self.assertEqual(clean["calendar"]["size_percent"], 30)
        self.assertEqual(clean["calendar"]["font_size"], 100)
        self.assertEqual(clean["calendar"]["background_opacity"], 95)
        self.assertEqual(clean["weather"]["refresh_interval_hours"], 1)
        self.assertEqual(clean["weather"]["forecast_days"], 5)
        self.assertEqual(clean["updater"]["check_interval_hours"], 24)

        # 2. HTML routes and /api/display/state return Cache-Control: no-store
        for handler, path in (
            (self.nf.handle_display_page, "/display"),
            (self.nf.handle_admin_page, "/"),
            (self.nf.handle_touch_page, "/touch"),
            (self.nf.handle_login_page, "/login"),
            (self.nf.handle_display_state, "/api/display/state"),
        ):
            resp = await handler(make_mocked_request("GET", path, app=self.app))
            self.assertIn("no-store", resp.headers.get("Cache-Control", ""))

        # 3. display_state_payload includes server_boot_id and app_version
        state = self.nf.display_state_payload()
        self.assertEqual(state["server_boot_id"], self.nf.server_boot_id)
        self.assertEqual(state["app_version"], __version__)

        # 4. Saving pure Calendar/Weather toggle does NOT force hardware display power apply
        login_res = await self.nf.handle_login_submit(
            FakeJsonReq({"password": DEFAULT_ADMIN_PASSWORD}, app=self.app, path="/login")  # type: ignore[arg-type]
        )
        cookie_val = login_res.cookies[SESSION_COOKIE_NAME].value
        ws_display = AsyncMock()
        self.nf.websockets.add(ws_display)
        try:
            with patch.object(self.nf.power, "apply", wraps=self.nf.power.apply) as spy_apply:
                cal_req = FakeJsonReq(
                    {"calendar": {"enabled": True}, "weather": {"enabled": True}},
                    cookies={SESSION_COOKIE_NAME: cookie_val},
                    app=self.app,
                    path="/api/config",
                )
                res = await auth_middleware(cal_req, self.nf.handle_put_config)  # type: ignore[arg-type]
                self.assertEqual(res.status, 200)
                # Third positional arg (force) must be False when display_power was unchanged
                self.assertEqual(spy_apply.call_args.args[2], False)

            # 5. Remote "reload" display command broadcasts to connected display clients
            reload_req = FakeJsonReq(
                {"command": "reload"},
                cookies={SESSION_COOKIE_NAME: cookie_val},
                app=self.app,
                path="/api/display/command",
            )
            r_res = await auth_middleware(reload_req, self.nf.handle_display_command)  # type: ignore[arg-type]
            self.assertEqual(r_res.status, 200)
            r_msg = json.loads(ws_display.send_str.await_args_list[-1].args[0])
            self.assertEqual(r_msg, {"type": "display_command", "command": "reload"})

            # 6. Display client version tracking detects legacy vs current UI
            self.nf._update_now_playing({"state": "playing", "item": None})
            self.assertEqual(self.nf.display_client_info["ui_version"], "legacy")
            self.assertTrue(self.nf.display_client_info["outdated"])
            self.nf._update_display_info({"width": 1920, "height": 1080, "ui_version": __version__})
            self.assertEqual(self.nf.display_client_info["ui_version"], __version__)
            self.assertFalse(self.nf.display_client_info["outdated"])
        finally:
            self.nf.websockets.discard(ws_display)


if __name__ == "__main__":
    unittest.main()
