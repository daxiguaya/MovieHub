"""Filesystem-backed cache for TMDB theme-chart poster images."""

from __future__ import annotations

import logging
import mimetypes
import os
import tempfile
import time
from pathlib import Path

from app.config import settings

logger = logging.getLogger("moviehub.theme_poster_cache")

CACHE_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_CACHE_FILES = 1200
MAX_CACHE_BYTES = 256 * 1024 * 1024


class ThemePosterCacheService:
    def __init__(self) -> None:
        self.cache_dir = Path(settings.data_dir).expanduser() / "theme-posters"

    def _ensure_dir(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _valid_id(tmdb_id: int) -> int:
        value = int(tmdb_id)
        if value < 1:
            raise ValueError("Invalid TMDB poster ID")
        return value

    def get_cached_poster(self, tmdb_id: int) -> tuple[str, str] | None:
        try:
            value = self._valid_id(tmdb_id)
        except (TypeError, ValueError):
            return None
        self._ensure_dir()
        for path in sorted(self.cache_dir.glob(f"{value}.*")):
            try:
                if path.is_file() and path.stat().st_size > 0:
                    content_type, _ = mimetypes.guess_type(path.name)
                    return str(path), content_type or "application/octet-stream"
            except OSError:
                continue
        return None

    def save_poster(self, tmdb_id: int, content: bytes, content_type: str) -> str:
        value = self._valid_id(tmdb_id)
        if not content or not content_type.startswith("image/"):
            raise ValueError("Invalid theme poster payload")
        self._ensure_dir()
        extension = mimetypes.guess_extension(content_type.split(";", 1)[0]) or ".img"
        destination = self.cache_dir / f"{value}{extension}"
        fd, temp_name = tempfile.mkstemp(prefix=f".{value}-", dir=self.cache_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, destination)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        self._evict_to_bounds()
        return str(destination)

    def _evict_to_bounds(self) -> int:
        self._ensure_dir()
        now = time.time()
        files = []
        removed = 0
        for path in self.cache_dir.iterdir():
            if not path.is_file():
                continue
            try:
                stat = path.stat()
                if stat.st_mtime < now - CACHE_TTL_SECONDS:
                    path.unlink()
                    removed += 1
                else:
                    files.append((stat.st_mtime, stat.st_size, path))
            except OSError:
                logger.warning("Unable to inspect theme poster cache file: %s", path)
        files.sort(key=lambda item: item[0])
        total_bytes = sum(item[1] for item in files)
        while files and (len(files) > MAX_CACHE_FILES or total_bytes > MAX_CACHE_BYTES):
            _, size, path = files.pop(0)
            try:
                path.unlink()
                total_bytes -= size
                removed += 1
            except OSError:
                logger.warning("Unable to evict theme poster cache file: %s", path)
        return removed

    def clear_expired_cache(self) -> int:
        return self._evict_to_bounds()


theme_poster_cache_service = ThemePosterCacheService()
