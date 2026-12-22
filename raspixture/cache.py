"""SQLite photo index and Pi-optimized image resizer/cache."""

from __future__ import annotations

import hashlib
import random
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance, ImageFilter, ImageOps


@dataclass
class CachedPhotoInput:
    photo_id: str
    source: str
    filename: str
    title: str
    taken_at: str
    sort_index: int


class PhotoCache:
    """Manages local pre-scaled photo files and SQLite metadata index."""

    def __init__(self, db_path: Path, cache_dir: Path) -> None:
        self.db_path = db_path
        self.cache_dir = cache_dir
        self.thumbs_dir = cache_dir / "thumbs"
        self.blur_dir = cache_dir / "blur"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.blur_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS photos (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL,
                    taken_at TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    sort_index INTEGER NOT NULL DEFAULT 0,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    cached_name TEXT NOT NULL,
                    media_type TEXT NOT NULL DEFAULT 'image'
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
            if "media_type" not in cols:
                conn.execute("ALTER TABLE photos ADD COLUMN media_type TEXT NOT NULL DEFAULT 'image'")

    def has_photo(self, photo_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cached_name FROM photos WHERE id = ?", (photo_id,)
            ).fetchone()
        if not row:
            return False
        return (self.cache_dir / row["cached_name"]).exists()

    def store_image_bytes(
        self,
        meta: CachedPhotoInput,
        raw_bytes: bytes,
        synced_at: str,
        target_width: int = 1920,
        target_height: int = 1080,
        jpeg_quality: int = 88,
    ) -> dict[str, Any]:
        """Orient, resize to target display bounds, and store JPEG + metadata."""
        digest = hashlib.sha1(meta.photo_id.encode("utf-8")).hexdigest()[:16]
        cached_name = f"{digest}.jpg"
        dest_path = self.cache_dir / cached_name

        with Image.open(BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((target_width, target_height), Image.Resampling.LANCZOS)
            width, height = img.size
            img.save(dest_path, format="JPEG", quality=jpeg_quality)

        # Invalidate any previously cached gallery thumbnail or blur background for this photo
        for derived in (
            self.thumbs_dir / f"{Path(cached_name).stem}.jpg",
            self.blur_dir / f"{Path(cached_name).stem}.jpg",
        ):
            if derived.exists():
                try:
                    derived.unlink()
                except OSError:
                    pass

        self._upsert_row(meta, synced_at, width, height, cached_name, "image")

        return {
            "id": meta.photo_id,
            "cached_name": cached_name,
            "width": width,
            "height": height,
            "media_type": "image",
        }

    def store_video_bytes(
        self,
        meta: CachedPhotoInput,
        raw_bytes: bytes,
        synced_at: str,
        ext: str = ".mp4",
    ) -> dict[str, Any]:
        """Store video asset directly in cache without image transcoding."""
        clean_ext = ext.lower() if ext.lower() in (".mp4", ".m4v", ".webm", ".mov") else ".mp4"
        digest = hashlib.sha1(meta.photo_id.encode("utf-8")).hexdigest()[:16]
        cached_name = f"{digest}{clean_ext}"
        dest_path = self.cache_dir / cached_name
        dest_path.write_bytes(raw_bytes)

        self._upsert_row(meta, synced_at, 0, 0, cached_name, "video")
        return {
            "id": meta.photo_id,
            "cached_name": cached_name,
            "width": 0,
            "height": 0,
            "media_type": "video",
        }

    def _upsert_row(
        self,
        meta: CachedPhotoInput,
        synced_at: str,
        width: int,
        height: int,
        cached_name: str,
        media_type: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO photos (id, source, filename, title, taken_at, synced_at, sort_index, width, height, cached_name, media_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    source=excluded.source,
                    filename=excluded.filename,
                    title=excluded.title,
                    taken_at=excluded.taken_at,
                    synced_at=excluded.synced_at,
                    sort_index=excluded.sort_index,
                    width=excluded.width,
                    height=excluded.height,
                    cached_name=excluded.cached_name,
                    media_type=excluded.media_type
                """,
                (
                    meta.photo_id,
                    meta.source,
                    meta.filename,
                    meta.title,
                    meta.taken_at,
                    synced_at,
                    meta.sort_index,
                    width,
                    height,
                    cached_name,
                    media_type,
                ),
            )

    def replace_source_set(self, source: str, keep_ids: set[str]) -> int:
        """Delete photos from `source` no longer present in the upstream album."""
        removed = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, cached_name FROM photos WHERE source = ?", (source,)
            ).fetchall()
            to_delete = [r for r in rows if r["id"] not in keep_ids]
            for r in to_delete:
                conn.execute("DELETE FROM photos WHERE id = ?", (r["id"],))
                path = self.cache_dir / r["cached_name"]
                if path.exists():
                    path.unlink()
                thumb_path = self.thumbs_dir / f"{Path(r['cached_name']).stem}.jpg"
                if thumb_path.exists():
                    thumb_path.unlink()
                blur_path = self.blur_dir / f"{Path(r['cached_name']).stem}.jpg"
                if blur_path.exists():
                    blur_path.unlink()
                removed += 1
        return removed

    def get_thumbnail_path(self, cached_name: str, max_size: int = 400) -> Path | None:
        """Return (or lazily generate) a small JPEG thumbnail for a cached image."""
        clean_name = Path(cached_name).name
        src_path = self.cache_dir / clean_name
        if not src_path.is_file() or src_path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            return None

        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        thumb_path = self.thumbs_dir / f"{src_path.stem}.jpg"
        if thumb_path.is_file() and thumb_path.stat().st_mtime >= src_path.stat().st_mtime:
            return thumb_path

        tmp_path = self.thumbs_dir / f"{src_path.stem}.{random.randint(1000, 999999)}.tmp.jpg"
        try:
            with Image.open(src_path) as img:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                img.save(tmp_path, format="JPEG", quality=80)
            tmp_path.replace(thumb_path)
            return thumb_path
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return None

    def get_blur_bg_path(self, cached_name: str, max_size: int = 64) -> Path | None:
        """Return (or lazily generate) a tiny pre-blurred JPEG for zero-CPU CSS blur-fill."""
        clean_name = Path(cached_name).name
        src_path = self.cache_dir / clean_name
        if not src_path.is_file() or src_path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            return None

        self.blur_dir.mkdir(parents=True, exist_ok=True)
        blur_path = self.blur_dir / f"{src_path.stem}.jpg"
        if blur_path.is_file() and blur_path.stat().st_mtime >= src_path.stat().st_mtime:
            return blur_path

        tmp_path = self.blur_dir / f"{src_path.stem}.{random.randint(1000, 999999)}.tmp.jpg"
        try:
            with Image.open(src_path) as img:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.thumbnail((max_size, max_size), Image.Resampling.BILINEAR)
                img = img.filter(ImageFilter.GaussianBlur(radius=3))
                img = ImageEnhance.Color(img).enhance(1.2)
                img = ImageEnhance.Brightness(img).enhance(0.55)
                img.save(tmp_path, format="JPEG", quality=72)
            tmp_path.replace(blur_path)
            return blur_path
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return None

    def get_playlist(
        self,
        source: str,
        max_photos: int = 100,
        sort_order: str = "newest",
        include_videos: bool = True,
    ) -> list[dict[str, Any]]:
        """Return ordered playlist items, applying recent-N limit first."""
        limit_clause = f"LIMIT {int(max_photos)}" if max_photos > 0 else ""
        media_filter = "" if include_videos else "AND media_type != 'video'"

        if sort_order == "oldest":
            order_clause = "ORDER BY taken_at ASC, sort_index ASC"
        elif sort_order == "album":
            order_clause = "ORDER BY sort_index ASC, taken_at DESC"
        else:
            # For both "newest" and "shuffle", select the most recent N photos first.
            order_clause = "ORDER BY taken_at DESC, sort_index ASC"

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, source, filename, title, taken_at, width, height, cached_name, media_type
                FROM photos
                WHERE source = ?
                {media_filter}
                {order_clause}
                {limit_clause}
                """,
                (source,),
            ).fetchall()

        items = [
            {
                "id": r["id"],
                "filename": r["filename"],
                "title": r["title"],
                "taken_at": r["taken_at"],
                "width": r["width"],
                "height": r["height"],
                "media_type": r["media_type"],
                "url": f"/photos/{r['cached_name']}",
                "thumb_url": f"/photos/thumb/{r['cached_name']}" if r["media_type"] != "video" else None,
                "blur_url": f"/photos/blur/{r['cached_name']}" if r["media_type"] != "video" else None,
            }
            for r in rows
            if (self.cache_dir / r["cached_name"]).exists()
        ]

        if sort_order == "shuffle":
            random.shuffle(items)

        return items

    def playlist_count(
        self,
        source: str,
        max_photos: int = 100,
        include_videos: bool = True,
    ) -> int:
        """Fast count of selected playlist items without per-file stat syscalls."""
        media_filter = "" if include_videos else "AND media_type != 'video'"
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM photos WHERE source = ? {media_filter}",
                (source,),
            ).fetchone()
        total = int(row["c"]) if row else 0
        if max_photos > 0:
            return min(total, int(max_photos))
        return total

    def count(self, source: str | None = None) -> int:
        with self._connect() as conn:
            if source:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM photos WHERE source = ?", (source,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS c FROM photos").fetchone()
        return int(row["c"]) if row else 0
