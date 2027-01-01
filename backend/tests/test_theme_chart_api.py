"""API routing tests for private IMDb theme charts."""
from fastapi.testclient import TestClient

from app.main import app
from app.routers import theme_charts
from app.services.poster_service import poster_cache_service
from app.services.provider_cache import provider_response_cache


def test_theme_chart_api_returns_snapshot_page_with_chinese_title(monkeypatch):
    monkeypatch.setattr(poster_cache_service, "clear_expired_cache", lambda: 0)
    monkeypatch.setattr(provider_response_cache, "clear_expired", lambda: 0)
    monkeypatch.setattr(provider_response_cache, "backup_daily", lambda *args, **kwargs: None)
    monkeypatch.setattr(theme_charts.theme_chart_service, "get_movie_detail", lambda *args, **kwargs: None)
    monkeypatch.setattr(theme_charts.theme_chart_service, "save_movie_detail", lambda *args, **kwargs: False)
    requested_languages = []

    async def fake_tmdb_detail(endpoint, params=None, ttl=900, include_overview=False):
        requested_languages.append((endpoint, params, include_overview))
        return {
            "title": "中文译名",
            "original_title": "Original Title",
            "poster_path": "/poster.jpg",
            "backdrop_path": "/backdrop.jpg",
        }

    monkeypatch.setattr(theme_charts.tmdb_client, "get_json", fake_tmdb_detail)
    monkeypatch.setattr(
        theme_charts.theme_chart_service,
        "get_page",
        lambda slug, page, year, page_size: {
            "provider": "tmdb",
            "chart": {
                "slug": slug,
                "title": "恐怖片高分榜",
                "snapshot_date": "2026-12-02",
                "membership_policy": "monthly_snapshot",
                "rating_source": "IMDb",
            },
            "page": page,
            "page_size": page_size,
            "total_pages": 1,
            "total_results": 1,
            "items": [{
                "provider": "tmdb",
                "provider_id": 101,
                "media_type": "movie",
                "title": "English Snapshot Title",
                "original_title": "English Snapshot Title",
                "year": year or 2001,
                "rating": None,
                "rating_count": 0,
                "poster_path": None,
                "backdrop_path": None,
                "genre_ids": [27],
                "imdb_id": "tt0000001",
                "imdb_rating": 8.1,
                "imdb_rating_count": 50000,
                "rank": 1,
                "is_adult": False,
            }],
            "attribution": "TMDB",
        },
    )

    with TestClient(app) as client:
        response = client.get(
            "/api/theme-charts/horror-high",
            params={"page": 1, "year": 2001},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["chart"]["snapshot_date"] == "2026-12-02"
    assert body["items"][0]["title"] == "中文译名"
    assert body["items"][0]["original_title"] == "Original Title"
    assert body["items"][0]["imdb_rating"] == 8.1
    assert body["items"][0]["rank"] == 1
    assert body["items"][0]["is_adult"] is False
    assert body["items"][0]["poster_path"] == "/poster.jpg"
    assert requested_languages == [(
        "/movie/101",
        {"language": "zh-CN", "append_to_response": "credits,external_ids"},
        True,
    )]


def test_theme_chart_api_rejects_unknown_chart(monkeypatch):
    monkeypatch.setattr(poster_cache_service, "clear_expired_cache", lambda: 0)
    monkeypatch.setattr(provider_response_cache, "clear_expired", lambda: 0)
    monkeypatch.setattr(provider_response_cache, "backup_daily", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        theme_charts.theme_chart_service,
        "get_page",
        lambda *args: (_ for _ in ()).throw(KeyError("not-a-chart")),
    )

    with TestClient(app) as client:
        response = client.get("/api/theme-charts/not-a-chart")

    assert response.status_code == 404


def test_cached_theme_poster_refreshes_when_tmdb_poster_path_changes(tmp_path, monkeypatch):
    import asyncio
    import json
    import time

    cache = theme_charts.theme_poster_cache_service.__class__()
    cache.cache_dir = tmp_path / "theme-posters"
    old_file = cache.save_poster(550, b"old-poster", "image/jpeg", "/old.jpg")
    metadata_path = cache.cache_dir / "550.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["checked_at"] = int(time.time()) - 8 * 24 * 60 * 60
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(theme_charts, "theme_poster_cache_service", cache)

    async def fake_tmdb_detail(endpoint, params=None, ttl=900, include_overview=False, max_cache_age_seconds=None):
        assert endpoint == "/movie/550"
        return {"id": 550, "poster_path": "/new.jpg"}

    async def fake_download(url):
        assert url == "https://image.tmdb.org/t/p/w342/new.jpg"
        return b"new-poster", "image/jpeg"

    monkeypatch.setattr(theme_charts.tmdb_client, "get_json", fake_tmdb_detail)
    monkeypatch.setattr(theme_charts, "_download_poster_image", fake_download)
    monkeypatch.setattr(theme_charts.theme_chart_service, "save_movie_detail", lambda *args: True)

    asyncio.run(theme_charts._refresh_cached_poster(550))

    cached = cache.get_cached_poster(550)
    assert cached is not None
    assert cached[0] == old_file
    with open(cached[0], "rb") as handle:
        assert handle.read() == b"new-poster"
    assert cache.get_metadata(550)["poster_path"] == "/new.jpg"


def test_cached_theme_poster_keeps_image_when_tmdb_path_is_unchanged(tmp_path, monkeypatch):
    import asyncio
    import time

    cache = theme_charts.theme_poster_cache_service.__class__()
    cache.cache_dir = tmp_path / "theme-posters"
    path = cache.save_poster(551, b"existing-poster", "image/jpeg", "/same.jpg")
    metadata_path = cache.cache_dir / "551.json"
    metadata = cache.get_metadata(551)
    metadata["checked_at"] = int(time.time()) - 8 * 24 * 60 * 60
    import json
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(theme_charts, "theme_poster_cache_service", cache)

    async def fake_tmdb_detail(endpoint, params=None, ttl=900, include_overview=False, max_cache_age_seconds=None):
        return {"id": 551, "poster_path": "/same.jpg"}

    async def unexpected_download(url):
        raise AssertionError("unchanged poster_path must not trigger a download")

    monkeypatch.setattr(theme_charts.tmdb_client, "get_json", fake_tmdb_detail)
    monkeypatch.setattr(theme_charts, "_download_poster_image", unexpected_download)
    monkeypatch.setattr(theme_charts.theme_chart_service, "save_movie_detail", lambda *args: True)

    asyncio.run(theme_charts._refresh_cached_poster(551))

    assert cache.get_cached_poster(551) == (path, "image/jpeg")
    with open(path, "rb") as handle:
        assert handle.read() == b"existing-poster"
    assert cache.get_metadata(551)["checked_at"] > metadata["checked_at"]
