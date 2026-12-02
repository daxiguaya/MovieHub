"""Tests for the isolated IMDb theme chart snapshot store."""
import csv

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
    _write_csv(source / "horror.csv", [
        _row("tt0000001", 101, "Documentary title", 2001, 27),
    ])
    horror_rows = (source / "horror.csv").read_text(encoding="utf-8").replace("[27]", "[27, 99]")
    (source / "horror.csv").write_text(horror_rows, encoding="utf-8")
    _write_csv(source / "thriller.csv", [
        _row("tt0000002", 102, "Valid thriller", 2002, 53),
    ])

    try:
        service.import_snapshot(source, "2026-12-02")
    except ValueError as exc:
        assert "Documentary title rejected" in str(exc)
    else:
        raise AssertionError("Expected invalid horror genre to be rejected")
