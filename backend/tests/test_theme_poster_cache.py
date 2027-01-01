from __future__ import annotations

import os
import time

import pytest

from app.services import theme_poster_service as module


def make_service(tmp_path):
    service = module.ThemePosterCacheService()
    service.cache_dir = tmp_path / "theme-posters"
    return service


def test_theme_poster_cache_saves_image_and_source_metadata(tmp_path):
    service = make_service(tmp_path)

    path = service.save_poster(
        550, b"\xff\xd8\xffposter", "image/jpeg", "/poster-v1.jpg"
    )

    cached = service.get_cached_poster(550)
    assert cached == (path, "image/jpeg")
    with open(path, "rb") as handle:
        assert handle.read() == b"\xff\xd8\xffposter"
    metadata = service.get_metadata(550)
    assert metadata["poster_path"] == "/poster-v1.jpg"
    assert isinstance(metadata["checked_at"], int)
    assert service.needs_refresh_check(550) is False


def test_theme_poster_cache_rejects_invalid_ids_and_payloads(tmp_path):
    service = make_service(tmp_path)

    assert service.get_cached_poster(-1) is None
    with pytest.raises(ValueError):
        service.save_poster(0, b"poster", "image/jpeg")
    with pytest.raises(ValueError):
        service.save_poster(550, b"", "image/jpeg")
    with pytest.raises(ValueError):
        service.save_poster(550, b"poster", "text/html")
    with pytest.raises(ValueError):
        service.mark_checked(550, "https://evil.example/poster.jpg")


def test_theme_poster_cache_never_expires_or_evicts_files(tmp_path):
    service = make_service(tmp_path)
    path = service.save_poster(550, b"poster", "image/jpeg", "/poster.jpg")
    old = time.time() - 365 * 24 * 60 * 60
    os.utime(path, (old, old))

    assert service.clear_expired_cache() == 0
    assert service.get_cached_poster(550) == (path, "image/jpeg")


def test_theme_poster_cache_refresh_check_is_due_after_seven_days(tmp_path):
    service = make_service(tmp_path)
    service.save_poster(550, b"poster", "image/jpeg", "/poster.jpg")
    metadata = service.get_metadata(550)
    checked_at = metadata["checked_at"]

    assert service.needs_refresh_check(
        550, checked_at + module.POSTER_CHECK_INTERVAL_SECONDS - 1
    ) is False
    assert service.needs_refresh_check(
        550, checked_at + module.POSTER_CHECK_INTERVAL_SECONDS
    ) is True


def test_legacy_theme_poster_without_metadata_is_checked_once(tmp_path):
    service = make_service(tmp_path)
    service.cache_dir.mkdir(parents=True)
    legacy = service.cache_dir / "550.jpg"
    legacy.write_bytes(b"legacy-poster")

    assert service.get_cached_poster(550) == (str(legacy), "image/jpeg")
    assert service.needs_refresh_check(550) is True


def test_replacing_theme_poster_removes_old_image_extension(tmp_path):
    service = make_service(tmp_path)
    old_path = service.save_poster(550, b"old", "image/jpeg", "/old.jpg")
    new_path = service.save_poster(550, b"new", "image/png", "/new.png")

    assert old_path != new_path
    assert not os.path.exists(old_path)
    assert service.get_cached_poster(550) == (new_path, "image/png")
    assert service.get_metadata(550)["poster_path"] == "/new.png"


def test_theme_poster_cache_detects_and_saves_webp_without_mimetype_database(tmp_path):
    service = make_service(tmp_path)
    webp = b"RIFF\x3c\x00\x00\x00WEBPVP8 " + b"poster"

    path = service.save_poster(551, webp, "image/webp", "/poster.webp")

    assert path.endswith("551.webp")
    assert service.get_cached_poster(551) == (path, "image/webp")
    assert open(path, "rb").read() == webp


@pytest.mark.parametrize(
    ("filename", "content", "expected_type"),
    [
        ("552.img", b"RIFF\x3c\x00\x00\x00WEBPVP8 " + b"legacy", "image/webp"),
        ("553.img", b"\x89PNG\r\n\x1a\nlegacy", "image/png"),
        ("554.img", b"\xff\xd8\xfflegacy", "image/jpeg"),
    ],
)
def test_legacy_img_cache_uses_image_signature(tmp_path, filename, content, expected_type):
    service = make_service(tmp_path)
    service.cache_dir.mkdir(parents=True)
    legacy = service.cache_dir / filename
    legacy.write_bytes(content)

    assert service.get_cached_poster(int(filename.split(".", 1)[0])) == (
        str(legacy), expected_type
    )
