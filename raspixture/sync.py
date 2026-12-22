"""Photo source adapters: Demo generator, Local folder, Nixplay, Google Photos, and Apple Photos."""

from __future__ import annotations

import html as html_lib
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests
from PIL import ExifTags, Image, ImageDraw, ImageFont

from .cache import CachedPhotoInput, PhotoCache

logger = logging.getLogger("raspixture.sync")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".webm", ".mov"}
EXIF_DATE_TAG = next((k for k, v in ExifTags.TAGS.items() if v == "DateTimeOriginal"), None)


def _effective_target_size(cfg: dict[str, Any]) -> tuple[int, int]:
    """Swap target width/height when monitor is mounted in portrait orientation."""
    cache_cfg = cfg["cache"]
    w = int(cache_cfg["target_width"])
    h = int(cache_cfg["target_height"])
    if str(cfg.get("slideshow", {}).get("orientation", "0")) in ("90", "270"):
        return h, w
    return w, h


def _extract_taken_at(path: Path) -> str:
    if path.suffix.lower() in (".jpg", ".jpeg"):
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                if exif and EXIF_DATE_TAG in exif:
                    raw = str(exif[EXIF_DATE_TAG])
                    dt = datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
                    return dt.replace(tzinfo=timezone.utc).isoformat()
        except Exception:
            pass
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return mtime.isoformat()


class DemoSource:
    """Generates varied aspect-ratio sample photos so transitions & fit modes work immediately."""

    SAMPLE_SPECS = [
        ("Sunset Ridge", (1920, 1080), (255, 118, 87), (45, 29, 82), "16:9 Landscape"),
        ("Alpine Portrait", (1080, 1440), (42, 157, 143), (24, 58, 74), "3:4 Portrait (Tests Fit / Blur-Fill)"),
        ("Emerald Panorama", (2100, 900), (26, 117, 159), (118, 200, 147), "21:9 Ultrawide"),
        ("Golden Hour Square", (1200, 1200), (244, 162, 97), (155, 34, 38), "1:1 Square"),
        ("Nordic Midnight", (1920, 1080), (19, 42, 76), (86, 171, 196), "16:9 Landscape"),
        ("Botanical Study", (1000, 1500), (88, 129, 87), (218, 215, 205), "2:3 Vertical Portrait"),
        ("Desert Horizon", (1920, 1280), (231, 111, 81), (233, 196, 106), "3:2 DSLR"),
        ("Violet Mist", (1600, 1000), (114, 9, 183), (76, 201, 240), "16:10 Frame"),
    ]

    def sync(self, cache: PhotoCache, cfg: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        synced_at = now.isoformat()
        cache_cfg = cfg["cache"]
        target_w, target_h = _effective_target_size(cfg)
        keep_ids: set[str] = set()
        added = 0
        added_items: list[str] = []

        for idx, (title, size, c1, c2, subtitle) in enumerate(self.SAMPLE_SPECS):
            photo_id = f"demo:{idx}:{title.lower().replace(' ', '-')}"
            keep_ids.add(photo_id)
            if cache.has_photo(photo_id):
                continue

            raw_bytes = self._render_card(title, subtitle, size, c1, c2, idx)
            taken_at = (now - timedelta(days=idx)).isoformat()
            cache.store_image_bytes(
                CachedPhotoInput(
                    photo_id=photo_id,
                    source="demo",
                    filename=f"{title}.jpg",
                    title=title,
                    taken_at=taken_at,
                    sort_index=idx,
                ),
                raw_bytes,
                synced_at=synced_at,
                target_width=target_w,
                target_height=target_h,
                jpeg_quality=cache_cfg["jpeg_quality"],
            )
            added += 1
            if len(added_items) < 20:
                added_items.append(title)

        removed = cache.replace_source_set("demo", keep_ids)
        return {"source": "demo", "added": added, "removed": removed, "total": len(keep_ids), "added_items": added_items}

    def _render_card(
        self,
        title: str,
        subtitle: str,
        size: tuple[int, int],
        c1: tuple[int, int, int],
        c2: tuple[int, int, int],
        seed: int,
    ) -> bytes:
        w, h = size
        img = Image.new("RGB", (w, h))
        draw = ImageDraw.Draw(img)

        # Smooth vertical gradient
        for y in range(h):
            t = y / max(1, h - 1)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
            draw.line([(0, y), (w, y)], fill=(r, g, b))

        # Subtle layered geometric hills / sun for visual interest during Ken Burns / transitions
        sun_x = int(w * (0.25 + (seed % 4) * 0.16))
        sun_y = int(h * 0.34)
        sun_r = int(min(w, h) * 0.14)
        draw.ellipse(
            [(sun_x - sun_r, sun_y - sun_r), (sun_x + sun_r, sun_y + sun_r)],
            fill=(255, 245, 225),
        )

        # Mountain silhouette layers
        for layer in range(3):
            base_y = int(h * (0.62 + layer * 0.11))
            shade = max(15, 55 - layer * 15)
            points = [(0, h)]
            steps = 28
            for i in range(steps + 1):
                px = int(w * i / steps)
                wave = math.sin(i * 0.55 + seed + layer * 1.4) * (h * 0.06)
                wave += math.cos(i * 1.1 + layer) * (h * 0.025)
                points.append((px, int(base_y + wave)))
            points.append((w, h))
            draw.polygon(points, fill=(shade, shade + 6, shade + 14))

        # Crisp label
        font = ImageFont.load_default()
        draw.text((int(w * 0.06), int(h * 0.06)), f"RasPixture Demo  •  {title}", fill=(255, 255, 255), font=font)
        draw.text((int(w * 0.06), int(h * 0.06) + 22), subtitle, fill=(230, 235, 245), font=font)

        buf = BytesIO()
        img.save(buf, format="JPEG", quality=92)
        return buf.getvalue()


class LocalFolderSource:
    """Syncs photos from a local directory on the Raspberry Pi."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir

    def sync(self, cache: PhotoCache, cfg: dict[str, Any]) -> dict[str, Any]:
        raw_dir = Path(cfg["source"].get("local_dir") or "data/local_photos")
        folder = raw_dir if raw_dir.is_absolute() else (self.base_dir / raw_dir)
        folder.mkdir(parents=True, exist_ok=True)

        files = sorted(
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in (IMAGE_EXTENSIONS | VIDEO_EXTENSIONS)
        )
        synced_at = datetime.now(timezone.utc).isoformat()
        cache_cfg = cfg["cache"]
        target_w, target_h = _effective_target_size(cfg)
        keep_ids: set[str] = set()
        added = 0
        added_items: list[str] = []

        for idx, path in enumerate(files):
            stat = path.stat()
            photo_id = f"local:{path.name}:{int(stat.st_mtime)}:{stat.st_size}"
            keep_ids.add(photo_id)
            if cache.has_photo(photo_id):
                continue

            meta = CachedPhotoInput(
                photo_id=photo_id,
                source="local",
                filename=path.name,
                title=path.stem.replace("_", " ").replace("-", " "),
                taken_at=_extract_taken_at(path),
                sort_index=idx,
            )
            if path.suffix.lower() in VIDEO_EXTENSIONS:
                cache.store_video_bytes(meta, path.read_bytes(), synced_at=synced_at, ext=path.suffix.lower())
            else:
                cache.store_image_bytes(
                    meta,
                    path.read_bytes(),
                    synced_at=synced_at,
                    target_width=target_w,
                    target_height=target_h,
                    jpeg_quality=cache_cfg["jpeg_quality"],
                )
            added += 1
            if len(added_items) < 20:
                added_items.append(path.name)

        removed = cache.replace_source_set("local", keep_ids)
        return {
            "source": "local",
            "folder": str(folder),
            "added": added,
            "removed": removed,
            "total": len(keep_ids),
            "added_items": added_items,
        }


class NixplayAbortError(RuntimeError):
    """Raised on HTTP 429 / bot-challenge responses to stop immediately."""


class NixplayClient:
    """
    Isolated Nixplay web API adapter.

    Nixplay has no official public API; this mimics the web dashboard login and
    album endpoints. If Nixplay updates routes or enables CAPTCHA/Cloudflare,
    adjustments are isolated to this class.
    """

    BASE_URL = "https://api.nixplay.com"
    AUTH_ATTEMPTS = (
        ("https://api.nixplay.com/www-login/", "form"),
        ("https://api.nixplay.com/www-login/", "json"),
        ("https://app.nixplay.com/api/v3/auth/login", "json"),
        ("https://my.nixplay.com/api/v3/auth/login", "json"),
        ("https://login.nixplay.com/api/login", "json"),
    )

    def __init__(
        self,
        timeout: int = 20,
        session: requests.Session | None = None,
        request_delay: float = 1.5,
        sleep_fn: Any = None,
    ) -> None:
        self.timeout = timeout
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.request_delay = max(0.0, float(request_delay))
        self.sleep_fn = sleep_fn or time.sleep
        self._last_request_at: float | None = None
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://app.nixplay.com",
                "Referer": "https://app.nixplay.com/",
            }
        )
        self.token: str | None = None

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def _throttle(self, min_interval: float) -> None:
        if min_interval <= 0:
            self._last_request_at = time.monotonic()
            return
        now = time.monotonic()
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            if elapsed < min_interval:
                self.sleep_fn(min_interval - elapsed)
        self._last_request_at = time.monotonic()

    def _check_abort_response(self, resp: requests.Response, url: str) -> None:
        if resp.status_code == 429 or resp.headers.get("cf-mitigated"):
            summary = self._resp_summary(resp)
            logger.warning("Nixplay aborted request at %s -> %s", url, summary)
            retry_after = resp.headers.get("Retry-After", "")
            hint = f" (Retry-After={retry_after}s)" if retry_after else ""
            raise NixplayAbortError(
                f"Nixplay rate-limited or challenged request at {url} -> HTTP {resp.status_code}{hint}. Stopping sync."
            )

    def _resp_summary(self, resp: requests.Response) -> str:
        ctype = resp.headers.get("Content-Type", "unknown").split(";")[0].strip()
        cf_mit = resp.headers.get("cf-mitigated", "")
        server = resp.headers.get("Server", "")
        body = " ".join((resp.text or "").split())[:220]
        parts = [f"HTTP {resp.status_code}", f"type={ctype}"]
        if resp.url:
            parts.append(f"final_url={resp.url}")
        if cf_mit:
            parts.append(f"cf-mitigated={cf_mit}")
        elif "cloudflare" in server.lower():
            parts.append(f"server={server}")
        if body:
            parts.append(f"body={body!r}")
        return " | ".join(parts)

    def apply_session_credential(self, credential: str) -> None:
        cred = credential.strip()
        if not cred:
            return
        if cred.lower().startswith("bearer "):
            self.token = cred[7:].strip()
            self.session.headers["Authorization"] = f"Bearer {self.token}"
            logger.info("NixplayClient: using configured Bearer token")
        elif "=" not in cred and cred.count(".") == 2:
            self.token = cred
            self.session.headers["Authorization"] = f"Bearer {self.token}"
            logger.info("NixplayClient: using configured JWT token")
        else:
            self.session.headers["Cookie"] = cred
            logger.info("NixplayClient: using configured browser Cookie header")

    def _preflight_csrf(self) -> None:
        api_delay = min(0.5, self.request_delay)
        for url in ("https://app.nixplay.com/", "https://api.nixplay.com/www-login/"):
            try:
                self._throttle(api_delay)
                resp = self.session.get(url, timeout=self.timeout)
                cookie_names = list(self.session.cookies.keys())
                logger.info(
                    "Nixplay preflight GET %s -> HTTP %s (cookies=%s, final=%s)",
                    url,
                    resp.status_code,
                    cookie_names,
                    resp.url,
                )
            except Exception as exc:
                logger.warning("Nixplay preflight GET %s failed: %s", url, exc)

        csrf = self.session.cookies.get("csrftoken") or self.session.cookies.get("XSRF-TOKEN")
        if csrf:
            self.session.headers["X-CSRFToken"] = csrf
            self.session.headers["X-XSRF-TOKEN"] = csrf

    def login(self, email: str, password: str, session_credential: str = "") -> dict[str, Any]:
        if session_credential.strip():
            self.apply_session_credential(session_credential)
            return {"ok": True, "endpoint": "session_credential", "has_token": bool(self.token)}

        if not email or not password:
            raise ValueError("Nixplay email and password (or a session cookie/token) are required.")

        self._preflight_csrf()

        errors: list[str] = []
        payload = {"email": email, "password": password, "username": email}

        for url, mode in self.AUTH_ATTEMPTS:
            try:
                kwargs: dict[str, Any] = {"timeout": self.timeout}
                if mode == "form":
                    kwargs["data"] = payload
                else:
                    kwargs["json"] = payload

                self._throttle(min(0.5, self.request_delay))
                resp = self.session.post(url, **kwargs)
                self._check_abort_response(resp, url)
                summary = self._resp_summary(resp)
                ctype = resp.headers.get("Content-Type", "").lower()

                if resp.status_code in (200, 201, 204):
                    if "text/html" in ctype:
                        msg = f"{url} ({mode}) returned HTML instead of auth JSON ({summary})"
                        logger.warning("Nixplay login rejected: %s", msg)
                        errors.append(msg)
                        continue

                    data: dict[str, Any] = {}
                    if resp.content and "json" in ctype:
                        try:
                            parsed = resp.json()
                            if isinstance(parsed, dict):
                                data = parsed
                        except ValueError:
                            pass

                    if data.get("success") is False or data.get("error") or data.get("errors"):
                        msg = f"{url} ({mode}) returned API error ({summary})"
                        logger.warning("Nixplay login rejected: %s", msg)
                        errors.append(msg)
                        continue

                    token = (
                        data.get("token")
                        or data.get("access_token")
                        or data.get("authToken")
                        or (data.get("data") or {}).get("token")
                    )
                    if token:
                        self.token = str(token)
                        self.session.headers["Authorization"] = f"Bearer {self.token}"

                    cookie_names = list(self.session.cookies.keys())
                    if not token and not cookie_names:
                        msg = f"{url} ({mode}) returned {resp.status_code} without token or cookies ({summary})"
                        logger.warning("Nixplay login inconclusive: %s", msg)
                        errors.append(msg)
                        continue

                    logger.info(
                        "Nixplay login succeeded via %s (%s) token=%s cookies=%s",
                        url,
                        mode,
                        bool(self.token),
                        cookie_names,
                    )
                    return {"ok": True, "endpoint": url, "has_token": bool(self.token)}

                msg = f"{url} ({mode}) -> {summary}"
                logger.warning("Nixplay login attempt failed: %s", msg)
                errors.append(msg)
            except NixplayAbortError:
                raise
            except Exception as exc:
                msg = f"{url} ({mode}) -> {type(exc).__name__}: {exc}"
                logger.warning("Nixplay login exception: %s", msg)
                errors.append(msg)

        raise RuntimeError(
            "Nixplay login failed across all known endpoints. Details: " + " || ".join(errors)
        )

    def list_albums(self) -> list[dict[str, Any]]:
        candidates = (
            f"{self.BASE_URL}/v3/playlists",
            f"{self.BASE_URL}/v3/albums",
            f"{self.BASE_URL}/playlists/web/",
            f"{self.BASE_URL}/v2/albums/",
            f"{self.BASE_URL}/albums/",
            f"{self.BASE_URL}/albums/web/",
            "https://app.nixplay.com/api/v3/albums",
        )
        errors: list[str] = []
        for url in candidates:
            try:
                self._throttle(min(0.5, self.request_delay))
                resp = self.session.get(url, timeout=self.timeout)
                self._check_abort_response(resp, url)
                summary = self._resp_summary(resp)
                ctype = resp.headers.get("Content-Type", "").lower()
                if resp.status_code == 200 and "text/html" not in ctype:
                    payload = resp.json()
                    if isinstance(payload, list):
                        albums = payload
                    elif isinstance(payload, dict):
                        albums = (
                            payload.get("albums")
                            or payload.get("playlists")
                            or payload.get("results")
                            or payload.get("data")
                            or []
                        )
                        if isinstance(albums, dict):
                            albums = albums.get("albums") or albums.get("playlists") or albums.get("items") or []
                    else:
                        albums = []

                    sample_keys = sorted(albums[0].keys()) if albums and isinstance(albums[0], dict) else []
                    logger.info(
                        "Nixplay fetched %d albums/playlists from %s (sample_keys=%s)",
                        len(albums),
                        url,
                        sample_keys,
                    )
                    normalized: list[dict[str, Any]] = []
                    for a in albums:
                        if not isinstance(a, dict):
                            continue
                        album_id = (
                            a.get("id")
                            or a.get("albumId")
                            or a.get("album_id")
                            or a.get("playlistId")
                            or a.get("playlist_id")
                            or a.get("pk")
                            or a.get("uuid")
                            or a.get("slug")
                            or a.get("name")
                            or a.get("title")
                        )
                        album_name = a.get("name") or a.get("title") or album_id
                        count_val = (
                            a.get("photoCount")
                            or a.get("photo_count")
                            or a.get("slidesCount")
                            or a.get("slides_count")
                            or a.get("items_count")
                            or a.get("count")
                            or a.get("total")
                            or 0
                        )
                        hints = [
                            str(a[k])
                            for k in ("pictures_url", "photos_url", "slides_url", "items_url", "url", "href")
                            if isinstance(a.get(k), str) and a.get(k)
                        ]
                        normalized.append(
                            {
                                "id": str(album_id),
                                "name": str(album_name),
                                "count": int(count_val),
                                "hint_urls": hints,
                            }
                        )
                    return normalized
                msg = f"{url} -> {summary}"
                logger.warning("Nixplay album list attempt failed: %s", msg)
                errors.append(msg)
            except NixplayAbortError:
                raise
            except Exception as exc:
                msg = f"{url} -> {type(exc).__name__}: {exc}"
                logger.warning("Nixplay album list exception: %s", msg)
                errors.append(msg)

        raise RuntimeError("Failed to fetch Nixplay album list: " + " || ".join(errors))

    def list_album_photos(
        self, album_identifier: str, hint_urls: list[str] | None = None
    ) -> list[dict[str, Any]]:
        enc_id = quote(str(album_identifier), safe="")
        raw_candidates: list[str] = []
        for h in hint_urls or []:
            if h.startswith("http://") or h.startswith("https://"):
                raw_candidates.append(h)
            elif h.startswith("/"):
                raw_candidates.append(f"{self.BASE_URL}{h}")

        raw_candidates.extend(
            [
                f"{self.BASE_URL}/v3/playlists/{enc_id}/slides",
                f"{self.BASE_URL}/v3/playlists/{enc_id}/photos",
                f"{self.BASE_URL}/v3/playlists/{enc_id}/items",
                f"{self.BASE_URL}/v3/playlists/{enc_id}",
                f"{self.BASE_URL}/v3/albums/{enc_id}/photos",
                f"{self.BASE_URL}/v3/albums/{enc_id}/items",
                f"{self.BASE_URL}/v3/albums/{enc_id}",
                f"{self.BASE_URL}/playlists/web/{enc_id}/",
                f"{self.BASE_URL}/playlists/web/{enc_id}/slides/",
                f"{self.BASE_URL}/playlists/web/{enc_id}/items/",
                f"{self.BASE_URL}/playlists/web/{enc_id}/pictures/",
                f"{self.BASE_URL}/playlists/{enc_id}/",
                f"{self.BASE_URL}/playlists/{enc_id}/slides/",
                f"{self.BASE_URL}/playlists/{enc_id}/items/",
                f"{self.BASE_URL}/playlist/{enc_id}/slides/",
                f"{self.BASE_URL}/playlist/{enc_id}/items/",
                f"{self.BASE_URL}/playlist/slides/{enc_id}/",
                f"{self.BASE_URL}/slides/web/?playlist_id={enc_id}",
                f"{self.BASE_URL}/slides/web/?playlist={enc_id}",
                f"{self.BASE_URL}/albums/web/{enc_id}/",
                f"{self.BASE_URL}/albums/web/{enc_id}/pictures/",
                f"{self.BASE_URL}/albums/web/{enc_id}/photos/",
                f"{self.BASE_URL}/albums/web/{enc_id}/items/",
                f"{self.BASE_URL}/album/{enc_id}/",
                f"{self.BASE_URL}/album/{enc_id}/items/",
                f"{self.BASE_URL}/album/{enc_id}/pictures/",
                f"{self.BASE_URL}/album/{enc_id}/photos/",
                f"{self.BASE_URL}/pictures/web/?album_id={enc_id}",
                f"{self.BASE_URL}/pictures/web/?album={enc_id}",
                f"{self.BASE_URL}/v2/albums/{enc_id}/pictures",
                f"{self.BASE_URL}/albums/{enc_id}/photos/",
                f"{self.BASE_URL}/albums/{enc_id}/pictures/",
                f"https://app.nixplay.com/api/v3/albums/{enc_id}/photos",
            ]
        )

        # Deduplicate while preserving order
        candidates = list(dict.fromkeys(raw_candidates))
        logger.info("Nixplay listing photos for album_id=%r across %d candidate URLs", album_identifier, len(candidates))

        errors: list[str] = []
        for url in candidates:
            try:
                self._throttle(min(0.5, self.request_delay))
                resp = self.session.get(url, timeout=self.timeout)
                self._check_abort_response(resp, url)
                summary = self._resp_summary(resp)
                ctype = resp.headers.get("Content-Type", "").lower()
                if resp.status_code == 200 and "text/html" not in ctype:
                    payload = resp.json()
                    if isinstance(payload, list):
                        items = payload
                    elif isinstance(payload, dict):
                        items = (
                            payload.get("photos")
                            or payload.get("pictures")
                            or payload.get("slides")
                            or payload.get("items")
                            or payload.get("results")
                            or payload.get("media")
                            or payload.get("data")
                            or []
                        )
                        if isinstance(items, dict):
                            items = (
                                items.get("photos")
                                or items.get("pictures")
                                or items.get("slides")
                                or items.get("items")
                                or []
                            )
                    else:
                        items = []

                    sample_keys = sorted(items[0].keys()) if items and isinstance(items[0], dict) else []
                    normalized: list[dict[str, Any]] = []
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            continue
                        raw_media_type = str(item.get("mediaType") or item.get("media_type") or "").lower()
                        raw_filename = str(item.get("filename") or item.get("name") or "")
                        is_video = ("video" in raw_media_type) or (Path(raw_filename).suffix.lower() in VIDEO_EXTENSIONS)
                        orig_url = str(
                            item.get("originalUrl")
                            or item.get("original_url")
                            or item.get("url")
                            or item.get("s3Url")
                            or item.get("s3_url")
                            or item.get("picture_url")
                            or item.get("image_url")
                            or item.get("full_url")
                            or item.get("large_url")
                            or item.get("download_url")
                            or item.get("src")
                            or ""
                        )
                        preview_url = str(item.get("previewUrl") or item.get("thumbnailUrl") or "")
                        if is_video and preview_url and preview_url.split("?")[0].lower().endswith(".mp4"):
                            # Prefer web-transcoded MP4 when available for reliable browser hardware decode
                            photo_url = preview_url
                            fallback_url = orig_url
                        else:
                            photo_url = orig_url or preview_url
                            fallback_url = preview_url
                        if not photo_url:
                            continue
                        raw_date = (
                            item.get("dateTaken")
                            or item.get("date_taken")
                            or item.get("taken_at")
                            or item.get("dbDateCreated")
                            or item.get("timestamp")
                            or item.get("sortDate")
                            or item.get("sort_date")
                            or item.get("uploadedAt")
                            or item.get("uploaded_at")
                            or item.get("createdAt")
                            or item.get("created_at")
                        )
                        taken_at = self._normalize_timestamp(raw_date)
                        normalized.append(
                            {
                                "id": str(
                                    item.get("mediaItemId")
                                    or item.get("playlistItemId")
                                    or item.get("dbId")
                                    or item.get("id")
                                    or item.get("picture_id")
                                    or item.get("photoId")
                                    or item.get("md5")
                                    or photo_url
                                ),
                                "media_type": "video" if is_video else "image",
                                "url": photo_url,
                                "fallback_url": fallback_url,
                                "filename": str(
                                    item.get("filename") or item.get("name") or item.get("title") or (f"video_{idx}.mp4" if is_video else f"photo_{idx}.jpg")
                                ),
                                "title": str(
                                    item.get("caption") or item.get("title") or item.get("filename") or ""
                                ),
                                "taken_at": taken_at,
                                "sort_index": idx,
                            }
                        )
                    logger.info(
                        "Nixplay fetched %d/%d photos from %s (sample_keys=%s)",
                        len(normalized),
                        len(items),
                        url,
                        sample_keys,
                    )
                    if items and not normalized:
                        logger.warning("Nixplay returned %d items at %s but none had recognized URL keys (%s)", len(items), url, sample_keys)
                        errors.append(f"{url} -> unrecognized item keys {sample_keys}")
                        continue
                    return normalized
                msg = f"{url} -> {summary}"
                logger.warning("Nixplay photo list attempt failed: %s", msg)
                errors.append(msg)
            except NixplayAbortError:
                raise
            except Exception as exc:
                msg = f"{url} -> {type(exc).__name__}: {exc}"
                logger.warning("Nixplay photo list exception: %s", msg)
                errors.append(msg)

        raise RuntimeError(
            f"Failed to list photos for Nixplay album '{album_identifier}': " + " || ".join(errors)
        )

    def _normalize_timestamp(self, val: Any) -> str:
        if val is None or val == "":
            return datetime.now(timezone.utc).isoformat()
        if isinstance(val, (int, float)):
            ts = float(val)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        raw = str(val).strip()
        if raw.isdigit():
            ts = float(raw)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        return raw

    def download_photo(self, url: str, fallback_url: str = "") -> bytes:
        # S3 presigned URLs reject requests carrying Nixplay's Authorization/Cookie headers
        urls = [url]
        if fallback_url and fallback_url != url:
            urls.append(fallback_url)

        last_exc: Exception | None = None
        for idx, target in enumerate(urls):
            try:
                self._throttle(self.request_delay)
                resp = requests.get(
                    target,
                    timeout=self.timeout,
                    headers={"User-Agent": self.session.headers.get("User-Agent", "Mozilla/5.0")},
                )
                self._check_abort_response(resp, target)
                resp.raise_for_status()
                return resp.content
            except NixplayAbortError:
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Nixplay media download failed (attempt %d/%d): %s",
                    idx + 1,
                    len(urls),
                    exc,
                )
        assert last_exc is not None
        raise last_exc


class NixplaySource:
    """Syncs photos from a Nixplay album into the local PhotoCache."""

    def __init__(self, email: str, password: str, session_cookie: str = "") -> None:
        self.email = email
        self.password = password
        self.session_cookie = session_cookie

    def sync(
        self,
        cache: PhotoCache,
        cfg: dict[str, Any],
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        target_album = cfg["source"].get("nixplay_album", "").strip()
        if not target_album:
            raise ValueError("No Nixplay album name or ID configured.")

        def _emit(phase: str, current: int, total: int, message: str) -> None:
            if progress_cb:
                try:
                    progress_cb({"phase": phase, "current": current, "total": total, "message": message})
                except Exception:
                    pass

        delay = float(cfg["source"].get("request_delay_seconds", 1.5))
        client = NixplayClient(request_delay=delay)
        try:
            return self._sync_with_client(client, cache, cfg, target_album, delay, _emit)
        finally:
            if hasattr(client, "close"):
                client.close()

    def _sync_with_client(
        self,
        client: NixplayClient,
        cache: PhotoCache,
        cfg: dict[str, Any],
        target_album: str,
        delay: float,
        _emit: Any,
    ) -> dict[str, Any]:
        _emit("connecting", 0, 0, "Signing in to Nixplay...")
        client.login(self.email, self.password, session_credential=self.session_cookie)
        _emit("listing", 0, 0, f"Loading '{target_album}'...")
        albums = client.list_albums()
        match = next(
            (a for a in albums if a["id"] == target_album or a["name"].lower() == target_album.lower()),
            None,
        )
        album_id = match["id"] if match else target_album
        hint_urls = match.get("hint_urls", []) if match else []
        logger.info("Nixplay matched target=%r -> album_id=%r (matched=%s)", target_album, album_id, bool(match))

        remote_photos = client.list_album_photos(album_id, hint_urls=hint_urls)
        max_photos = int(cfg["source"].get("max_photos", 100))
        if max_photos > 0 and len(remote_photos) > max_photos:
            # Sort newest first before limiting download count to save bandwidth & SD space
            remote_photos.sort(key=lambda p: p["taken_at"], reverse=True)
            remote_photos = remote_photos[:max_photos]

        to_fetch = sum(1 for item in remote_photos if not cache.has_photo(f"nixplay:{album_id}:{item['id']}"))
        if to_fetch > 0:
            logger.info(
                "Nixplay sync starting: %d new photos to download (delay=%.1fs, total_selected=%d)",
                to_fetch,
                delay,
                len(remote_photos),
            )
            _emit("downloading", 0, to_fetch, f"Downloading '{target_album}' (0 of {to_fetch})...")

        synced_at = datetime.now(timezone.utc).isoformat()
        cache_cfg = cfg["cache"]
        target_w, target_h = _effective_target_size(cfg)
        keep_ids: set[str] = set()
        added = 0
        added_items: list[str] = []

        for item in remote_photos:
            photo_id = f"nixplay:{album_id}:{item['id']}"
            keep_ids.add(photo_id)
            if cache.has_photo(photo_id):
                continue

            try:
                raw_bytes = client.download_photo(item["url"], fallback_url=item.get("fallback_url", ""))
                meta = CachedPhotoInput(
                    photo_id=photo_id,
                    source="nixplay",
                    filename=item["filename"],
                    title=item["title"],
                    taken_at=item["taken_at"],
                    sort_index=item["sort_index"],
                )
                if item.get("media_type") == "video":
                    url_ext = Path(item["url"].split("?")[0]).suffix.lower()
                    file_ext = Path(item["filename"]).suffix.lower()
                    ext = url_ext if url_ext in VIDEO_EXTENSIONS else (file_ext if file_ext in VIDEO_EXTENSIONS else ".mp4")
                    cache.store_video_bytes(meta, raw_bytes, synced_at=synced_at, ext=ext)
                else:
                    cache.store_image_bytes(
                        meta,
                        raw_bytes,
                        synced_at=synced_at,
                        target_width=target_w,
                        target_height=target_h,
                        jpeg_quality=cache_cfg["jpeg_quality"],
                    )
                added += 1
                if len(added_items) < 20:
                    added_items.append(item.get("title") or item.get("filename") or item["id"])
                _emit("downloading", added, to_fetch, f"Downloading '{target_album}' ({added} of {to_fetch})...")
                if added % 10 == 0 or added == to_fetch:
                    logger.info("Nixplay sync progress: %d/%d new photos cached", added, to_fetch)
            except Exception as exc:
                # Fail fast so we never hammer the remote site with repeated failing requests
                raise RuntimeError(
                    f"Sync stopped after {added}/{to_fetch} new photos due to error on '{item.get('filename')}': {exc}"
                ) from exc

        removed = cache.replace_source_set("nixplay", keep_ids)
        return {
            "source": "nixplay",
            "album": target_album,
            "added": added,
            "removed": removed,
            "total": len(keep_ids),
            "added_items": added_items,
        }


def _validate_google_photos_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Google Photos shared album URL is required.")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in ("photos.app.goo.gl", "photos.google.com", "www.photos.google.com"):
        raise ValueError(
            "URL must be a Google Photos shared album link (https://photos.app.goo.gl/... or https://photos.google.com/share/...)."
        )
    return raw


class GooglePhotosClient:
    """Fetches photos & videos from a public Google Photos shared album link."""

    USER_AGENT = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

    def __init__(
        self,
        timeout: int = 25,
        session: requests.Session | None = None,
        request_delay: float = 1.0,
        sleep_fn: Any = None,
    ) -> None:
        self.timeout = timeout
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.request_delay = max(0.0, float(request_delay))
        self.sleep_fn = sleep_fn or time.sleep
        self._last_request_at: float | None = None
        self.session.headers.setdefault("User-Agent", self.USER_AGENT)
        self.session.headers.setdefault("Accept-Language", "en-US,en;q=0.9")

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def _throttle(self) -> None:
        if self.request_delay <= 0:
            self._last_request_at = time.monotonic()
            return
        now = time.monotonic()
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            if elapsed < self.request_delay:
                self.sleep_fn(self.request_delay - elapsed)
        self._last_request_at = time.monotonic()

    def list_album_items(self, album_url: str) -> dict[str, Any]:
        """Resolve a shared Google Photos link and return album title + item metadata."""
        clean_url = _validate_google_photos_url(album_url)
        resp = self.session.get(clean_url, allow_redirects=True, timeout=self.timeout)
        if resp.status_code == 404:
            raise RuntimeError("Google Photos album not found (HTTP 404). Verify that link sharing is enabled.")
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Google Photos album is not publicly accessible (HTTP {resp.status_code}).")
        resp.raise_for_status()

        page_html = resp.text or ""
        title = self._extract_title(page_html)
        items = self._extract_items(page_html)
        if not items:
            raise RuntimeError(
                "No photos or videos found in this Google Photos link. Make sure the link points to a shared album with link sharing turned on."
            )
        return {
            "album_title": title or "Google Photos Album",
            "final_url": str(getattr(resp, "url", clean_url) or clean_url),
            "items": items,
        }

    def _extract_title(self, page_html: str) -> str:
        m = re.search(r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']', page_html, re.I)
        if not m:
            m = re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+property=["\']og:title["\']', page_html, re.I)
        if not m:
            m = re.search(r"<title>(.*?)</title>", page_html, re.I | re.S)
        if not m:
            return ""
        raw = html_lib.unescape(m.group(1)).strip()
        raw = re.sub(r"\s*[-–|]\s*Google Photos\s*$", "", raw, flags=re.I)
        return raw.strip()

    def _extract_items(self, page_html: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        now = datetime.now(timezone.utc)

        # Primary parser: structured AF_initDataCallback JSON arrays
        for block in re.finditer(r"AF_initDataCallback\(\{.*?data:(\[.*?\]),\s*sideChannel:", page_html, re.S):
            try:
                parsed = json.loads(block.group(1))
            except json.JSONDecodeError:
                continue
            self._walk_data_entries(parsed, items, seen_ids, now)

        # Fallback regex parser if Google shifts outer AF_initDataCallback wrapper
        if not items:
            pattern = re.compile(
                r'\["([A-Za-z0-9_-]{20,})",\["(https://lh3\.googleusercontent\.com/[^"]+)",(\d+),(\d+)',
            )
            for idx, m in enumerate(pattern.finditer(page_html)):
                media_id, base_url, w_str, h_str = m.group(1), m.group(2), m.group(3), m.group(4)
                if media_id in seen_ids:
                    continue
                seen_ids.add(media_id)
                items.append(
                    {
                        "id": media_id,
                        "base_url": base_url,
                        "video_url": "",
                        "media_type": "image",
                        "width": int(w_str),
                        "height": int(h_str),
                        "filename": f"gphoto_{idx + 1}.jpg",
                        "title": f"Photo {idx + 1}",
                        "taken_at": (now - timedelta(seconds=idx)).isoformat(),
                        "sort_index": idx,
                    }
                )

        return items

    def _walk_data_entries(
        self,
        node: Any,
        out: list[dict[str, Any]],
        seen_ids: set[str],
        now: datetime,
    ) -> None:
        if not isinstance(node, list):
            return
        # Match media item shape: [media_id: str, [base_url: str, width: int, height: int, ...], ts_ms: int, ...]
        if (
            len(node) >= 3
            and isinstance(node[0], str)
            and len(node[0]) >= 16
            and isinstance(node[1], list)
            and len(node[1]) >= 3
            and isinstance(node[1][0], str)
            and node[1][0].startswith("https://lh3.googleusercontent.com/")
            and isinstance(node[1][1], int)
            and isinstance(node[1][2], int)
        ):
            media_id = node[0]
            if media_id not in seen_ids:
                seen_ids.add(media_id)
                idx = len(out)
                base_url = node[1][0]
                width = int(node[1][1])
                height = int(node[1][2])
                video_url, is_video = self._detect_video_info(node)
                ts_ms = node[2] if isinstance(node[2], (int, float)) and node[2] > 1e11 else None
                if ts_ms is None and len(node) > 5 and isinstance(node[5], (int, float)) and node[5] > 1e11:
                    ts_ms = node[5]
                if ts_ms is not None:
                    taken_at = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc).isoformat()
                else:
                    taken_at = (now - timedelta(seconds=idx)).isoformat()
                ext = ".mp4" if is_video else ".jpg"
                out.append(
                    {
                        "id": media_id,
                        "base_url": base_url,
                        "video_url": video_url,
                        "media_type": "video" if is_video else "image",
                        "width": width,
                        "height": height,
                        "filename": f"gphoto_{idx + 1}{ext}",
                        "title": "",
                        "taken_at": taken_at,
                        "sort_index": idx,
                    }
                )
            return

        for child in node:
            if isinstance(child, list):
                self._walk_data_entries(child, out, seen_ids, now)

    def _detect_video_info(self, item_node: list[Any]) -> tuple[str, bool]:
        """Inspect nested Google Photos item metadata for video markers or stream URLs."""
        video_url = ""
        is_video = False

        def _scan(obj: Any) -> None:
            nonlocal video_url, is_video
            if isinstance(obj, str):
                if "video-downloads.googleusercontent.com" in obj or "redirector.googlevideo.com" in obj:
                    video_url = obj
                    is_video = True
                elif obj.lower().startswith("video/"):
                    is_video = True
            elif isinstance(obj, dict):
                # Google Photos often attaches video metadata under numeric key "76647426"
                if "76647426" in obj:
                    is_video = True
                for v in obj.values():
                    _scan(v)
            elif isinstance(obj, list):
                for v in obj:
                    _scan(v)

        _scan(item_node[1:])
        return video_url, is_video

    def download_image(self, base_url: str, target_w: int, target_h: int) -> bytes:
        candidates = [f"{base_url}=w{target_w}-h{target_h}", f"{base_url}=d"]
        last_exc: Exception | None = None
        for target in candidates:
            try:
                self._throttle()
                resp = self.session.get(target, timeout=self.timeout)
                resp.raise_for_status()
                return resp.content
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def download_video(self, base_url: str, video_url: str = "") -> bytes | None:
        candidates: list[str] = []
        if video_url:
            candidates.append(video_url)
        candidates.extend([f"{base_url}=m22", f"{base_url}=m18", f"{base_url}=dv"])
        for target in candidates:
            try:
                self._throttle()
                resp = self.session.get(target, timeout=max(30, self.timeout))
                if resp.status_code != 200:
                    continue
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "video/" in ctype or "octet-stream" in ctype or (len(resp.content) > 12 and b"ftyp" in resp.content[:32]):
                    return resp.content
            except Exception:
                continue
        return None


class GooglePhotosSource:
    """Syncs photos & videos from a public Google Photos shared album link."""

    def __init__(self, album_url: str) -> None:
        self.album_url = album_url

    def sync(
        self,
        cache: PhotoCache,
        cfg: dict[str, Any],
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        url = (self.album_url or cfg["source"].get("google_photos_url") or "").strip()
        if not url:
            raise ValueError("No Google Photos shared album URL configured.")

        def _emit(phase: str, current: int, total: int, message: str) -> None:
            if progress_cb:
                try:
                    progress_cb({"phase": phase, "current": current, "total": total, "message": message})
                except Exception:
                    pass

        delay = float(cfg["source"].get("request_delay_seconds", 1.5))
        client = GooglePhotosClient(request_delay=delay)
        try:
            return self._sync_with_client(client, cache, cfg, url, _emit)
        finally:
            if hasattr(client, "close"):
                client.close()

    def _sync_with_client(
        self,
        client: GooglePhotosClient,
        cache: PhotoCache,
        cfg: dict[str, Any],
        url: str,
        _emit: Any,
    ) -> dict[str, Any]:
        _emit("connecting", 0, 0, "Opening Google Photos shared album...")
        album_info = client.list_album_items(url)
        album_title = album_info["album_title"]
        remote_items = album_info["items"]

        include_videos = cfg.get("slideshow", {}).get("include_videos", True)
        if not include_videos:
            remote_items = [it for it in remote_items if it.get("media_type") != "video"]

        max_photos = int(cfg["source"].get("max_photos", 100))
        if max_photos > 0 and len(remote_items) > max_photos:
            remote_items.sort(key=lambda p: p["taken_at"], reverse=True)
            remote_items = remote_items[:max_photos]

        to_fetch = sum(1 for item in remote_items if not cache.has_photo(f"gphoto:{item['id']}"))
        if to_fetch > 0:
            _emit("downloading", 0, to_fetch, f"Downloading '{album_title}' (0 of {to_fetch})...")

        synced_at = datetime.now(timezone.utc).isoformat()
        cache_cfg = cfg["cache"]
        target_w, target_h = _effective_target_size(cfg)
        keep_ids: set[str] = set()
        added = 0
        added_items: list[str] = []

        for item in remote_items:
            photo_id = f"gphoto:{item['id']}"
            keep_ids.add(photo_id)
            if cache.has_photo(photo_id):
                continue

            meta = CachedPhotoInput(
                photo_id=photo_id,
                source="google_photos",
                filename=item["filename"],
                title=item["title"] or album_title,
                taken_at=item["taken_at"],
                sort_index=item["sort_index"],
            )
            if item.get("media_type") == "video":
                vid_bytes = client.download_video(item["base_url"], item.get("video_url", ""))
                if vid_bytes:
                    cache.store_video_bytes(meta, vid_bytes, synced_at=synced_at, ext=".mp4")
                else:
                    # Fallback to high-res video poster image if Google gates video download
                    logger.warning("Google Photos video %s stream unavailable; caching still preview image", item["id"])
                    img_bytes = client.download_image(item["base_url"], target_w, target_h)
                    cache.store_image_bytes(
                        meta,
                        img_bytes,
                        synced_at=synced_at,
                        target_width=target_w,
                        target_height=target_h,
                        jpeg_quality=cache_cfg["jpeg_quality"],
                    )
            else:
                img_bytes = client.download_image(item["base_url"], target_w, target_h)
                cache.store_image_bytes(
                    meta,
                    img_bytes,
                    synced_at=synced_at,
                    target_width=target_w,
                    target_height=target_h,
                    jpeg_quality=cache_cfg["jpeg_quality"],
                )
            added += 1
            if len(added_items) < 20:
                added_items.append(item.get("title") or item.get("filename") or item["id"])
            _emit("downloading", added, to_fetch, f"Downloading '{album_title}' ({added} of {to_fetch})...")

        removed = cache.replace_source_set("google_photos", keep_ids)
        return {
            "source": "google_photos",
            "album": album_title,
            "added": added,
            "removed": removed,
            "total": len(keep_ids),
            "added_items": added_items,
        }


_ICLOUD_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def extract_icloud_shared_token(raw_url: str) -> str:
    """Extract the iCloud Shared Album token from a public website link or bare token."""
    raw = (raw_url or "").strip()
    if not raw:
        raise ValueError("Apple iCloud Shared Album URL is required.")
    if "://" in raw or "icloud.com" in raw.lower():
        url = raw if raw.startswith(("http://", "https://")) else ("https://" + raw)
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in ("icloud.com", "www.icloud.com"):
            raise ValueError(
                "URL must be an Apple iCloud Shared Album link (https://www.icloud.com/sharedalbum/#...)."
            )
        token = (parsed.fragment or "").strip().split("?")[0].split("/")[0]
        if not token:
            parts = [p for p in parsed.path.split("/") if p]
            if parts and parts[-1].lower() != "sharedalbum":
                token = parts[-1]
    else:
        token = raw.lstrip("#").split("?")[0].strip()

    if not re.match(r"^[A-Za-z0-9]{8,64}$", token):
        raise ValueError(
            "Could not extract a valid iCloud Shared Album token. Copy the full Public Website URL (https://www.icloud.com/sharedalbum/#...)."
        )
    return token


def _icloud_initial_partition(token: str) -> int:
    """Compute Apple iCloud sharedstreams shard number from token prefix."""
    def _b62(ch: str) -> int:
        idx = _ICLOUD_BASE62.find(ch)
        return idx if idx >= 0 else 0

    if len(token) >= 3:
        if token[0] == "A":
            part = _b62(token[1])
        else:
            part = _b62(token[1]) * 62 + _b62(token[2])
        if 1 <= part <= 250:
            return part
    return 1


class ApplePhotosClient:
    """Fetches photos & videos from an Apple iCloud Shared Album Public Website."""

    USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15"

    def __init__(
        self,
        timeout: int = 25,
        session: requests.Session | None = None,
        request_delay: float = 1.0,
        sleep_fn: Any = None,
    ) -> None:
        self.timeout = timeout
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.request_delay = max(0.0, float(request_delay))
        self.sleep_fn = sleep_fn or time.sleep
        self._last_request_at: float | None = None
        self.session.headers.setdefault("User-Agent", self.USER_AGENT)

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def _throttle(self) -> None:
        if self.request_delay <= 0:
            self._last_request_at = time.monotonic()
            return
        now = time.monotonic()
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            if elapsed < self.request_delay:
                self.sleep_fn(self.request_delay - elapsed)
        self._last_request_at = time.monotonic()

    def _post_sharedstream(
        self, host: str, token: str, endpoint: str, body: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        cur_host = host
        for _ in range(4):
            url = f"https://{cur_host}/{token}/sharedstreams/{endpoint}"
            resp = self.session.post(
                url,
                json=body,
                headers={"Content-Type": "text/plain", "Origin": "https://www.icloud.com", "Referer": "https://www.icloud.com/"},
                timeout=self.timeout,
            )
            if resp.status_code == 330:
                next_host = resp.headers.get("X-Apple-MMe-Host") or ""
                if not next_host:
                    try:
                        next_host = str((resp.json() or {}).get("X-Apple-MMe-Host") or "")
                    except Exception:
                        next_host = ""
                if next_host:
                    cur_host = next_host.strip()
                    continue
            if resp.status_code == 404:
                raise RuntimeError(
                    "Apple iCloud Shared Album not found (HTTP 404). Make sure 'Public Website' is turned ON for this Shared Album."
                )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("Unexpected response from Apple iCloud sharedstreams API.")
            return cur_host, data
        raise RuntimeError("Too many iCloud shard redirects while connecting to Apple Shared Album.")

    def list_album_items(self, album_url: str) -> dict[str, Any]:
        """Fetch album metadata and signed CDN asset URLs for an iCloud Shared Album."""
        token = extract_icloud_shared_token(album_url)
        part = _icloud_initial_partition(token)
        host = f"p{part:02d}-sharedstreams.icloud.com"

        host, stream = self._post_sharedstream(host, token, "webstream", {"streamCtag": None})
        album_title = str(stream.get("streamName") or "Apple Shared Album").strip()
        raw_photos = stream.get("photos") or []
        if not isinstance(raw_photos, list) or not raw_photos:
            raise RuntimeError("This Apple iCloud Shared Album currently has no photos or videos.")

        selected_entries: list[dict[str, Any]] = []
        guids: list[str] = []
        now = datetime.now(timezone.utc)

        for idx, p in enumerate(raw_photos):
            if not isinstance(p, dict):
                continue
            guid = str(p.get("photoGuid") or "").strip()
            derivs = p.get("derivatives")
            if not guid or not isinstance(derivs, dict) or not derivs:
                continue

            is_video = str(p.get("mediaAssetType") or "").lower() == "video"
            chosen_checksum = ""
            fallback_checksum = ""
            width = 0
            height = 0

            if is_video:
                # Prefer 720p -> 360p -> largest non-poster derivative
                preferred_keys = ("720p", "360p")
                chosen_deriv = None
                for pk in preferred_keys:
                    if isinstance(derivs.get(pk), dict) and derivs[pk].get("checksum"):
                        chosen_deriv = derivs[pk]
                        break
                if chosen_deriv is None:
                    non_poster = [
                        d for k, d in derivs.items()
                        if k != "PosterFrame" and isinstance(d, dict) and d.get("checksum")
                    ]
                    if non_poster:
                        chosen_deriv = max(non_poster, key=lambda d: int(d.get("fileSize") or 0))
                if chosen_deriv:
                    chosen_checksum = str(chosen_deriv["checksum"])
                    width = int(chosen_deriv.get("width") or 0)
                    height = int(chosen_deriv.get("height") or 0)
                poster = derivs.get("PosterFrame")
                if isinstance(poster, dict) and poster.get("checksum"):
                    fallback_checksum = str(poster["checksum"])
            else:
                valid_derivs = [d for d in derivs.values() if isinstance(d, dict) and d.get("checksum")]
                if valid_derivs:
                    best = max(
                        valid_derivs,
                        key=lambda d: (int(d.get("width") or 0) * int(d.get("height") or 0), int(d.get("fileSize") or 0)),
                    )
                    chosen_checksum = str(best["checksum"])
                    width = int(best.get("width") or 0)
                    height = int(best.get("height") or 0)

            if not chosen_checksum and fallback_checksum:
                chosen_checksum = fallback_checksum
                is_video = False
            if not chosen_checksum:
                continue

            taken_at = str(p.get("dateCreated") or "").strip() or (now - timedelta(seconds=idx)).isoformat()
            caption = str(p.get("caption") or "").strip()
            ext = ".mp4" if is_video else ".jpg"
            guids.append(guid)
            selected_entries.append(
                {
                    "id": guid,
                    "checksum": chosen_checksum,
                    "fallback_checksum": fallback_checksum,
                    "media_type": "video" if is_video else "image",
                    "width": width,
                    "height": height,
                    "filename": f"icloud_{idx + 1}{ext}",
                    "title": caption or album_title,
                    "taken_at": taken_at,
                    "sort_index": idx,
                }
            )

        # Resolve signed CDN download URLs in batches of 100
        url_map: dict[str, str] = {}
        for start in range(0, len(guids), 100):
            batch = guids[start : start + 100]
            host, assets = self._post_sharedstream(host, token, "webasseturls", {"photoGuids": batch})
            asset_items = assets.get("items") or {}
            if isinstance(asset_items, dict):
                for checksum, meta in asset_items.items():
                    if not isinstance(meta, dict):
                        continue
                    loc = str(meta.get("url_location") or "").strip()
                    path = str(meta.get("url_path") or "").strip()
                    if loc and path:
                        scheme = "https" if not loc.startswith("http") else ""
                        url_map[str(checksum)] = f"{scheme}://{loc}{path}" if scheme else f"{loc}{path}"

        resolved_items: list[dict[str, Any]] = []
        for entry in selected_entries:
            dl_url = url_map.get(entry["checksum"], "")
            fb_url = url_map.get(entry["fallback_checksum"], "") if entry["fallback_checksum"] else ""
            if not dl_url and fb_url:
                dl_url = fb_url
                entry["media_type"] = "image"
            if not dl_url:
                continue
            entry["url"] = dl_url
            entry["fallback_url"] = fb_url
            resolved_items.append(entry)

        return {
            "token": token,
            "album_title": album_title,
            "items": resolved_items,
        }

    def download_asset(self, url: str) -> bytes:
        self._throttle()
        resp = self.session.get(url, timeout=max(30, self.timeout))
        resp.raise_for_status()
        return resp.content


class ApplePhotosSource:
    """Syncs photos & videos from an Apple iCloud Shared Album Public Website."""

    def __init__(self, album_url: str) -> None:
        self.album_url = album_url

    def sync(
        self,
        cache: PhotoCache,
        cfg: dict[str, Any],
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        url = (self.album_url or cfg["source"].get("apple_photos_url") or "").strip()
        if not url:
            raise ValueError("No Apple iCloud Shared Album URL configured.")

        def _emit(phase: str, current: int, total: int, message: str) -> None:
            if progress_cb:
                try:
                    progress_cb({"phase": phase, "current": current, "total": total, "message": message})
                except Exception:
                    pass

        delay = float(cfg["source"].get("request_delay_seconds", 1.5))
        client = ApplePhotosClient(request_delay=delay)
        try:
            return self._sync_with_client(client, cache, cfg, url, _emit)
        finally:
            if hasattr(client, "close"):
                client.close()

    def _sync_with_client(
        self,
        client: ApplePhotosClient,
        cache: PhotoCache,
        cfg: dict[str, Any],
        url: str,
        _emit: Any,
    ) -> dict[str, Any]:
        _emit("connecting", 0, 0, "Connecting to Apple iCloud Shared Album...")
        album_info = client.list_album_items(url)
        token = album_info["token"]
        album_title = album_info["album_title"]
        remote_items = album_info["items"]

        include_videos = cfg.get("slideshow", {}).get("include_videos", True)
        if not include_videos:
            remote_items = [it for it in remote_items if it.get("media_type") != "video"]

        max_photos = int(cfg["source"].get("max_photos", 100))
        if max_photos > 0 and len(remote_items) > max_photos:
            remote_items.sort(key=lambda p: p["taken_at"], reverse=True)
            remote_items = remote_items[:max_photos]

        to_fetch = sum(1 for item in remote_items if not cache.has_photo(f"apple:{token}:{item['id']}"))
        if to_fetch > 0:
            _emit("downloading", 0, to_fetch, f"Downloading '{album_title}' (0 of {to_fetch})...")

        synced_at = datetime.now(timezone.utc).isoformat()
        cache_cfg = cfg["cache"]
        target_w, target_h = _effective_target_size(cfg)
        keep_ids: set[str] = set()
        added = 0
        added_items: list[str] = []

        for item in remote_items:
            photo_id = f"apple:{token}:{item['id']}"
            keep_ids.add(photo_id)
            if cache.has_photo(photo_id):
                continue

            raw_bytes = client.download_asset(item["url"])
            meta = CachedPhotoInput(
                photo_id=photo_id,
                source="apple_photos",
                filename=item["filename"],
                title=item["title"],
                taken_at=item["taken_at"],
                sort_index=item["sort_index"],
            )
            if item.get("media_type") == "video":
                url_ext = Path(item["url"].split("?")[0]).suffix.lower()
                ext = url_ext if url_ext in VIDEO_EXTENSIONS else ".mp4"
                cache.store_video_bytes(meta, raw_bytes, synced_at=synced_at, ext=ext)
            else:
                cache.store_image_bytes(
                    meta,
                    raw_bytes,
                    synced_at=synced_at,
                    target_width=target_w,
                    target_height=target_h,
                    jpeg_quality=cache_cfg["jpeg_quality"],
                )
            added += 1
            if len(added_items) < 20:
                added_items.append(item.get("title") or item.get("filename") or item["id"])
            _emit("downloading", added, to_fetch, f"Downloading '{album_title}' ({added} of {to_fetch})...")

        removed = cache.replace_source_set("apple_photos", keep_ids)
        return {
            "source": "apple_photos",
            "album": album_title,
            "added": added,
            "removed": removed,
            "total": len(keep_ids),
            "added_items": added_items,
        }
