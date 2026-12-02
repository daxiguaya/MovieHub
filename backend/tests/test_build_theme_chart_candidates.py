import csv
import json

from scripts import build_theme_chart_candidates as builder


def test_candidate_builder_writes_unapproved_review_pair_without_database_writes(tmp_path, monkeypatch):
    horror = {
        101: {"id": 101, "genre_ids": [27], "title": "Horror A", "original_title": "Horror A", "release_date": "2001-01-01"},
        102: {"id": 102, "genre_ids": [27], "title": "Documentary", "original_title": "Documentary", "release_date": "2002-01-01"},
    }
    thriller = {
        201: {"id": 201, "genre_ids": [53], "title": "Thriller B", "original_title": "Thriller B", "release_date": "2003-01-01"},
    }

    def discover(token, genre_id, max_pages, min_tmdb_votes):
        return horror if genre_id == 27 else thriller

    def resolve(token, candidates):
        if 101 in candidates:
            return {
                "tt0000001": (101, horror[101]),
                "tt0000002": (102, horror[102]),
            }, []
        return {"tt0000003": (201, thriller[201])}, []

    basics = {
        "tt0000001": {"titleType": "movie", "primaryTitle": "Horror A", "startYear": "2001", "isAdult": "0", "genres": "Horror"},
        "tt0000002": {"titleType": "movie", "primaryTitle": "Documentary", "startYear": "2002", "isAdult": "0", "genres": "Documentary"},
        "tt0000003": {"titleType": "movie", "primaryTitle": "Thriller B", "startYear": "2003", "isAdult": "0", "genres": "Thriller"},
    }
    ratings = {
        "tt0000001": (8.1, 50000),
        "tt0000002": (8.5, 90000),
        "tt0000003": (7.9, 30000),
    }

    monkeypatch.setattr(builder, "_discover_candidates", discover)
    monkeypatch.setattr(builder, "_resolve_imdb_ids", resolve)
    monkeypatch.setattr(builder, "_load_basics", lambda path, ids: basics)
    monkeypatch.setattr(builder, "_load_ratings", lambda path, ids: ratings)

    output = tmp_path / "2026-12-01"
    basics_file = tmp_path / "title.basics.tsv.gz"
    basics_file.write_bytes(b"test-basics-source")
    report = builder.build_candidates(
        output, "2026-12-01", token="test-token",
        ratings_index=tmp_path / "private-ratings.sqlite3",
        basics_path=basics_file,
        max_pages=2,
    )

    assert report["approved"] is False
    assert report["source"]["imdb_basics_cache_bytes"] == len(b"test-basics-source")
    assert len(report["source"]["imdb_basics_cache_sha256"]) == 64
    assert report["quality"]["horror"]["eligible_candidates"] == 1
    assert report["quality"]["thriller"]["eligible_candidates"] == 1
    assert (output / "horror.csv").is_file()
    assert (output / "thriller.csv").is_file()
    assert (output / "DIFF.md").is_file()
    assert json.loads((output / "review-report.json").read_text())["approved"] is False

    with (output / "horror.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["imdb_id"] for row in rows] == ["tt0000001"]
    assert rows[0]["tmdb_id"] == "101"


def test_candidate_builder_rejects_empty_chart_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "_discover_candidates", lambda *args: {})
    monkeypatch.setattr(builder, "_resolve_imdb_ids", lambda token, candidates: ({}, []))
    monkeypatch.setattr(builder, "_load_basics", lambda path, ids: {})
    monkeypatch.setattr(builder, "_load_ratings", lambda path, ids: {})

    import pytest
    with pytest.raises(ValueError, match="empty"):
        builder.build_candidates(
            tmp_path / "2026-12-01", "2026-12-01", token="test-token",
            ratings_index=tmp_path / "private-ratings.sqlite3",
            basics_path=tmp_path / "title.basics.tsv.gz",
        )



def test_monthly_refresh_replaces_basics_only_after_full_validation(tmp_path, monkeypatch):
    import gzip
    import io
    import random

    cache = tmp_path / "title.basics.tsv.gz"
    cache.write_bytes(b"old-known-good-cache" * 100)
    payload = gzip.compress(
        b"tconst\ttitleType\tprimaryTitle\tstartYear\tisAdult\tgenres\n"
        + random.Random(7).randbytes(2048)
    )

    class Response(io.BytesIO):
        pass

    monkeypatch.setattr(builder.urllib.request, "urlopen", lambda *args, **kwargs: Response(payload))
    result = builder._download_basics(cache, refresh=True)

    assert result == cache
    assert gzip.open(cache, "rt", encoding="utf-8").readline().startswith("tconst\ttitleType")
    assert not cache.with_suffix(cache.suffix + ".part").exists()


def test_monthly_refresh_failure_preserves_previous_basics_cache(tmp_path, monkeypatch):
    cache = tmp_path / "title.basics.tsv.gz"
    original = b"previous-good-cache" * 100
    cache.write_bytes(original)

    def fail_download(*args, **kwargs):
        raise OSError("simulated IMDb dataset outage")

    monkeypatch.setattr(builder.urllib.request, "urlopen", fail_download)
    import pytest
    with pytest.raises(OSError, match="dataset outage"):
        builder._download_basics(cache, refresh=True)

    assert cache.read_bytes() == original
    assert not cache.with_suffix(cache.suffix + ".part").exists()


def test_refresh_basics_flag_is_forwarded_to_downloader(tmp_path, monkeypatch):
    cache = tmp_path / "cache" / "title.basics.tsv.gz"
    calls = []
    monkeypatch.setattr(builder, "_download_basics", lambda path, refresh=False: (
        calls.append((path, refresh)) or tmp_path / "supplied-basics.tsv.gz"
    ))
    monkeypatch.setattr(builder, "_discover_candidates", lambda *args: {})
    monkeypatch.setattr(builder, "_resolve_imdb_ids", lambda token, candidates: ({}, []))
    monkeypatch.setattr(builder, "_load_basics", lambda path, ids: {})
    monkeypatch.setattr(builder, "_load_ratings", lambda path, ids: {})
    import pytest
    with pytest.raises(ValueError, match="empty"):
        builder.build_candidates(
            tmp_path / "2026-12-01", "2026-12-01", token="test-token",
            ratings_index=tmp_path / "private-ratings.sqlite3",
            refresh_basics=True,
        )
    assert calls and calls[0][1] is True
