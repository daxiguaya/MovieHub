"""Permanent filesystem cache for TMDB theme-chart poster images.

Cached posters are retained indefinitely. Their source poster_path is recorded
beside each image so the cache can refresh only when TMDB changes the artwork.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from app.config import settings

logger = logging.getLogger("moviehub.theme_poster_cache")

POSTER_CHECK_INTERVAL_SECONDS = 7 * 24 * 60 * 60


# Explicit mappings avoid platform-dependent mimetypes databases (notably
# image/webp on minimal Linux/container images).
_IMAGE_FORMATS: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"GIF87a", ".gif", "image/gif"),
    (b"GIF89a", ".gif", "image/gif"),
    (b"RIFF", ".webp", "image/webp"),
    (b"BM", ".bmp", "image/bmp"),
    (b"II*\x00", ".tif", "image/tiff"),
    (b"MM\x00*", ".tif", "image/tiff"),
)


def _detect_image_format(content: bytes) -> tuple[str, str] | None:
    """Return a canonical extension and MIME type from common image signatures."""
    for signature, extension, content_type in _IMAGE_FORMATS:
        if content.startswith(signature):
            if content_type == "image/webp" and content[8:12] != b"WEBP":
                continue
            return extension, content_type
    if len(content) >= 12 and content[4:8] == b"ftyp":
        if content[8:12] in (b"avif", b"avis"):
            return ".avif", "image/avif"
    return None


def _format_from_content_type(content_type: str) -> tuple[str, str] | None:
    normalized = content_type.split(";", 1)[0].strip().lower()
    known = {
        "image/jpeg": (".jpg", "image/jpeg"),
        "image/jpg": (".jpg", "image/jpeg"),
        "image/png": (".png", "image/png"),
        "image/gif": (".gif", "image/gif"),
        "image/webp": (".webp", "image/webp"),
        "image/avif": (".avif", "image/avif"),
        "image/bmp": (".bmp", "image/bmp"),
        "image/tiff": (".tif", "image/tiff"),
    }
    if normalized in known:
        return known[normalized]
    extension = mimetypes.guess_extension(normalized)
    return (extension, normalized) if extension and normalized.startswith("image/") else None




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

    def _metadata_path(self, tmdb_id: int) -> Path:
        return self.cache_dir / f"{self._valid_id(tmdb_id)}.json"

    def get_cached_poster(self, tmdb_id: int) -> tuple[str, str] | None:
        try:
            value = self._valid_id(tmdb_id)
        except (TypeError, ValueError):
            return None
        self._ensure_dir()
        for path in sorted(self.cache_dir.glob(f"{value}.*")):
            if path.suffix.lower() == ".json" or path.name.startswith(f".{value}-"):
                continue
            try:
                if path.is_file() and path.stat().st_size > 0:
                    with path.open("rb") as handle:
                        detected = _detect_image_format(handle.read(32))
                    if detected is not None:
                        return str(path), detected[1]
                    content_type, _ = mimetypes.guess_type(path.name)
                    return str(path), content_type or "application/octet-stream"
            except OSError:
                continue
        return None

    def get_metadata(self, tmdb_id: int) -> dict[str, Any] | None:
        try:
            path = self._metadata_path(tmdb_id)
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            checked_at = payload.get("checked_at")
            if not isinstance(checked_at, int) or checked_at < 0:
                return None
            poster_path = payload.get("poster_path")
            if poster_path is not None and not isinstance(poster_path, str):
                return None
            return {"poster_path": poster_path, "checked_at": checked_at}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def needs_refresh_check(self, tmdb_id: int, now: int | None = None) -> bool:
        metadata = self.get_metadata(tmdb_id)
        if metadata is None:
            # Existing image files from the previous cache format have no
            # source identity; verify them once against TMDB.
            return True
        current_time = int(time.time()) if now is None else int(now)
        return current_time - metadata["checked_at"] >= POSTER_CHECK_INTERVAL_SECONDS

    def mark_checked(self, tmdb_id: int, poster_path: str | None) -> None:
        value = self._valid_id(tmdb_id)
        if poster_path is not None and (
            not isinstance(poster_path, str) or not poster_path.startswith("/")
        ):
            raise ValueError("Invalid TMDB poster path")
        self._ensure_dir()
        destination = self._metadata_path(value)
        fd, temp_name = tempfile.mkstemp(prefix=f".{value}-", suffix=".json", dir=self.cache_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"poster_path": poster_path, "checked_at": int(time.time())},
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, destination)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def save_poster(
        self,
        tmdb_id: int,
        content: bytes,
        content_type: str,
        poster_path: str | None = None,
    ) -> str:
        value = self._valid_id(tmdb_id)
        if not content or not content_type.startswith("image/"):
            raise ValueError("Invalid theme poster payload")
        self._ensure_dir()
        # Prefer the actual image signature over the HTTP header. Some minimal
        # runtimes lack a WebP MIME database and otherwise produce ".img".
        image_format = _detect_image_format(content) or _format_from_content_type(content_type)
        extension = image_format[0] if image_format else ".img"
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

        # Remove an obsolete image extension only after the new image is safe.
        for old_path in self.cache_dir.glob(f"{value}.*"):
            if old_path != destination and old_path.suffix.lower() != ".json":
                try:
                    old_path.unlink()
                except OSError:
                    logger.warning("Unable to remove replaced theme poster: %s", old_path)
        self.mark_checked(value, poster_path)
        return str(destination)

    def clear_expired_cache(self) -> int:
        """Compatibility no-op: theme-chart poster files are permanent."""
        return 0


theme_poster_cache_service = ThemePosterCacheService()
