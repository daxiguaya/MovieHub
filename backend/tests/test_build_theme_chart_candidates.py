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
    report = builder.build_candidates(
        output, "2026-12-01", token="test-token",
        ratings_index=tmp_path / "private-ratings.sqlite3",
        basics_path=tmp_path / "title.basics.tsv.gz",
        max_pages=2,
    )

    assert report["approved"] is False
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
