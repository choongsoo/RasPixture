"""SQLite photo index and Pi-optimized image resizer/cache."""

from __future__ import annotations

import hashlib
import random
import sqlite3
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps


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
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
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
                    cached_name TEXT NOT NULL
                )
                """
            )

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
            img.save(dest_path, format="JPEG", quality=jpeg_quality, optimize=True)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO photos (id, source, filename, title, taken_at, synced_at, sort_index, width, height, cached_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    source=excluded.source,
                    filename=excluded.filename,
                    title=excluded.title,
                    taken_at=excluded.taken_at,
                    synced_at=excluded.synced_at,
                    sort_index=excluded.sort_index,
                    width=excluded.width,
                    height=excluded.height,
                    cached_name=excluded.cached_name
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
                ),
            )

        return {
            "id": meta.photo_id,
            "cached_name": cached_name,
            "width": width,
            "height": height,
        }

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
                removed += 1
        return removed

    def get_playlist(
        self,
        source: str,
        max_photos: int = 100,
        sort_order: str = "newest",
    ) -> list[dict[str, Any]]:
        """Return ordered playlist items, applying recent-N limit first."""
        limit_clause = f"LIMIT {int(max_photos)}" if max_photos > 0 else ""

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
                SELECT id, source, filename, title, taken_at, width, height, cached_name
                FROM photos
                WHERE source = ?
                {order_clause}
                {limit_clause}
                """,
                (source,),
            ).fetchall()

        items = [
            {
                "id": r["id"],
                "title": r["title"],
                "taken_at": r["taken_at"],
                "width": r["width"],
                "height": r["height"],
                "url": f"/photos/{r['cached_name']}",
            }
            for r in rows
            if (self.cache_dir / r["cached_name"]).exists()
        ]

        if sort_order == "shuffle":
            random.shuffle(items)

        return items

    def count(self, source: str | None = None) -> int:
        with self._connect() as conn:
            if source:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM photos WHERE source = ?", (source,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS c FROM photos").fetchone()
        return int(row["c"]) if row else 0
