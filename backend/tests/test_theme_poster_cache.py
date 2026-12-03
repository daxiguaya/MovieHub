from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from app.services import theme_poster_service as module


def make_service(tmp_path):
    service = module.ThemePosterCacheService()
    service.cache_dir = tmp_path / "theme-posters"
    return service


def test_theme_poster_cache_saves_and_reads_by_tmdb_id(tmp_path):
    service = make_service(tmp_path)

    path = service.save_poster(550, b"\xff\xd8\xffposter", "image/jpeg")

    cached = service.get_cached_poster(550)
    assert cached == (path, "image/jpeg")
    assert open(path, "rb").read() == b"\xff\xd8\xffposter"


def test_theme_poster_cache_rejects_invalid_ids_and_payloads(tmp_path):
    service = make_service(tmp_path)

    assert service.get_cached_poster(-1) is None
    with pytest.raises(ValueError):
        service.save_poster(0, b"poster", "image/jpeg")
    with pytest.raises(ValueError):
        service.save_poster(550, b"", "image/jpeg")
    with pytest.raises(ValueError):
        service.save_poster(550, b"poster", "text/html")


def test_theme_poster_cache_removes_expired_files(tmp_path):
    service = make_service(tmp_path)
    path = service.save_poster(550, b"poster", "image/jpeg")
    old = time.time() - module.CACHE_TTL_SECONDS - 60
    os.utime(path, (old, old))

    assert service.clear_expired_cache() == 1
    assert service.get_cached_poster(550) is None


def test_theme_poster_cache_enforces_file_count_limit(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    monkeypatch.setattr(module, "MAX_CACHE_FILES", 2)

    service.save_poster(1, b"one", "image/jpeg")
    time.sleep(0.01)
    service.save_poster(2, b"two", "image/jpeg")
    time.sleep(0.01)
    service.save_poster(3, b"three", "image/jpeg")

    assert service.get_cached_poster(1) is None
    assert service.get_cached_poster(2) is not None
    assert service.get_cached_poster(3) is not None
