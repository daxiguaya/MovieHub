"""Tests for the isolated IMDb theme chart snapshot store."""
import csv

import pytest

from app.services import theme_chart_service as service


def _write_csv(path, rows):
    fields = [
        "imdb_id", "title", "year", "imdb_rating", "imdb_votes",
        "imdb_genres", "titleType", "isAdult", "tmdb_id",
        "tmdb_title", "tmdb_original_title", "tmdb_release_date",
        "tmdb_genre_ids",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _row(imdb_id, tmdb_id, title, year, genre_id, rating=7.5, votes=30000):
    return {
        "imdb_id": imdb_id,
        "title": title,
        "year": str(year),
        "imdb_rating": str(rating),
        "imdb_votes": str(votes),
        "imdb_genres": "Horror",
        "titleType": "movie",
        "isAdult": "false",
        "tmdb_id": str(tmdb_id),
        "tmdb_title": title + " (TMDB)",
        "tmdb_original_title": title,
        "tmdb_release_date": f"{year}-01-01",
        "tmdb_genre_ids": f"[{genre_id}]",
    }


def test_import_enforces_chart_specific_rating_and_shared_vote_thresholds():
    horror_at_floor = _row("tt0000001", 101, "Horror floor", 2001, 27, 6.0, 25000)
    thriller_at_floor = _row("tt0000002", 102, "Thriller floor", 2002, 53, 6.5, 25000)
    assert service._validate_row(horror_at_floor, "horror-high")["imdb_rating_snapshot"] == 6.0
    assert service._validate_row(thriller_at_floor, "thriller-high")["imdb_rating_snapshot"] == 6.5

    with pytest.raises(ValueError, match="IMDb threshold"):
        service._validate_row(_row("tt0000003", 103, "Low thriller", 2003, 53, 6.4, 25000), "thriller-high")
    with pytest.raises(ValueError, match="IMDb threshold"):
        service._validate_row(_row("tt0000004", 104, "Low votes", 2004, 27, 6.0, 24999), "horror-high")


def test_imported_theme_charts_use_current_local_imdb_ratings(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [
        _row("tt0000001", 101, "Alpha", 2001, 27, 7.8, 50000),
        _row("tt0000002", 102, "Beta", 2002, 27, 7.6, 40000),
    ])
    _write_csv(source / "thriller.csv", [
        _row("tt0000003", 103, "Gamma", 2003, 53, 7.7, 45000),
    ])
    assert service.import_snapshot(source, "2026-12-02") == {
        "horror-high": 2,
        "thriller-high": 1,
    }
    monkeypatch.setattr(service, "lookup_ratings", lambda ids: {
        "tt0000001": (7.1, 60000),
        "tt0000002": (8.2, 35000),
    })

    result = service.get_page("horror-high", page=1, page_size=24)

    assert result["chart"]["snapshot_date"] == "2026-12-02"
    assert result["total_results"] == 2
    assert result["items"][0]["imdb_id"] == "tt0000002"
    assert result["items"][0]["imdb_rating"] == 8.2
    assert result["items"][1]["rank"] == 2
    assert result["items"][0]["poster_path"] is None


def test_import_rejects_threshold_or_genre_violations(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    documentary = _row("tt0000001", 101, "Documentary title", 2001, 27)
    documentary["tmdb_genre_ids"] = "[27, 99]"
    _write_csv(source / "horror.csv", [documentary])
    _write_csv(source / "thriller.csv", [
        _row("tt0000002", 102, "Valid thriller", 2002, 53),
    ])

    try:
        service.import_snapshot(source, "2026-12-02")
    except ValueError as exc:
        assert "Documentary title rejected" in str(exc)
    else:
        raise AssertionError("Expected invalid horror genre to be rejected")



def test_theme_movie_details_are_persisted_with_bounded_freshness(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [
        _row("tt0000001", 101, "Alpha", 2001, 27),
    ])
    _write_csv(source / "thriller.csv", [
        _row("tt0000002", 102, "Beta", 2002, 53),
    ])
    service.import_snapshot(source, "2026-12-02")
    detail = {
        "id": 101,
        "title": "阿尔法",
        "original_title": "Alpha",
        "overview": "A persisted synopsis.",
        "poster_path": "/alpha.jpg",
        "credits": {"crew": [{"job": "Director", "name": "Director A"}]},
    }

    assert service.save_movie_detail(101, detail) is True
    cached = service.get_movie_detail(101)
    assert cached is not None
    assert cached["fresh"] is True
    assert cached["payload"]["overview"] == "A persisted synopsis."
    assert cached["payload"]["credits"]["crew"][0]["name"] == "Director A"
    assert service.save_movie_detail(999, {"id": 999, "overview": "not a chart member"}) is False


def test_theme_movie_detail_cache_uses_stale_copy_then_prunes(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [_row("tt0000001", 101, "Alpha", 2001, 27)])
    _write_csv(source / "thriller.csv", [_row("tt0000002", 102, "Beta", 2002, 53)])
    service.import_snapshot(source, "2026-12-02")
    now = [1_800_000_000]
    monkeypatch.setattr(service.time, "time", lambda: now[0])
    service.save_movie_detail(101, {"id": 101, "title": "Alpha"})

    now[0] += service.DETAIL_FRESH_TTL + 1
    stale = service.get_movie_detail(101)
    assert stale is not None
    assert stale["fresh"] is False
    assert stale["payload"]["title"] == "Alpha"

    now[0] += service.DETAIL_MAX_AGE
    assert service.get_movie_detail(101) is None



def test_monthly_snapshot_refreshes_details_and_prunes_removed_members(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [_row("tt0000001", 101, "Alpha", 2001, 27)])
    _write_csv(source / "thriller.csv", [_row("tt0000002", 102, "Beta", 2002, 53)])
    service.import_snapshot(source, "2026-12-02")
    assert service.save_movie_detail(101, {"id": 101, "title": "Old Alpha"})
    assert service.save_movie_detail(102, {"id": 102, "title": "Old Beta"})

    # The next monthly pair removes Alpha, keeps Beta and adds Gamma.
    _write_csv(source / "horror.csv", [_row("tt0000003", 103, "Gamma", 2003, 27)])
    _write_csv(source / "thriller.csv", [_row("tt0000002", 102, "Beta", 2002, 53)])
    service.import_snapshot(source, "2027-01-02")

    assert service.get_movie_detail(101) is None  # no longer in either latest chart
    assert service.get_movie_detail(102) is None  # retained member, but monthly refresh required
    assert service.get_movie_detail(103) is None  # new member gets lazy-loaded on demand
    assert service.get_page("horror-high")["items"][0]["provider_id"] == 103



def test_latest_snapshot_members_returns_authoritative_matched_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [
        _row("tt0000001", 101, "Alpha", 2001, 27),
        _row("tt0000002", 102, "Beta", 2002, 27),
    ])
    _write_csv(source / "thriller.csv", [
        _row("tt0000003", 103, "Gamma", 2003, 53),
    ])
    service.import_snapshot(source, "2026-12-23")

    result = service.get_latest_snapshot_members()

    assert result == {
        "snapshot_date": "2026-12-23",
        "counts": {"horror": 2, "thriller": 1},
        "members": {
            "horror": {"tt0000001", "tt0000002"},
            "thriller": {"tt0000003"},
        },
    }


def test_latest_snapshot_members_rejects_mismatched_chart_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [_row("tt0000001", 101, "Alpha", 2001, 27)])
    _write_csv(source / "thriller.csv", [_row("tt0000002", 102, "Beta", 2002, 53)])
    service.import_snapshot(source, "2026-12-23")

    # Simulate an incomplete/incorrectly advanced chart head.
    with service._connect() as connection:
        connection.execute(
            "UPDATE theme_chart_snapshots SET snapshot_date=? WHERE chart_slug=?",
            ("2026-12-24", "thriller-high"),
        )

    with pytest.raises(RuntimeError, match="not a matched pair"):
        service.get_latest_snapshot_members()


def test_latest_snapshot_members_rejects_declared_count_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_database_path", lambda: tmp_path / "theme-charts.sqlite3")
    source = tmp_path / "source"
    source.mkdir()
    _write_csv(source / "horror.csv", [_row("tt0000001", 101, "Alpha", 2001, 27)])
    _write_csv(source / "thriller.csv", [_row("tt0000002", 102, "Beta", 2002, 53)])
    service.import_snapshot(source, "2026-12-23")
    with service._connect() as connection:
        connection.execute(
            "UPDATE theme_chart_snapshots SET member_count=member_count+1 WHERE chart_slug=?",
            ("horror-high",),
        )

    with pytest.raises(RuntimeError, match="inconsistent for horror-high"):
        service.get_latest_snapshot_members()
