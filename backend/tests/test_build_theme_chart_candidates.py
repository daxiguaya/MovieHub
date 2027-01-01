import csv
import gzip
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from scripts import build_theme_chart_candidates as builder


def _ratings_db(path, rows):
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ratings (imdb_id TEXT PRIMARY KEY, rating REAL NOT NULL, vote_count INTEGER NOT NULL) WITHOUT ROWID"
    )
    connection.executemany("INSERT INTO ratings VALUES (?, ?, ?)", rows)
    connection.commit()
    connection.close()


def _basics_file(path, rows):
    header = "tconst\ttitleType\tprimaryTitle\tstartYear\tisAdult\tgenres\n"
    body = "".join("\t".join(row) + "\n" for row in rows)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        handle.write(header + body)


def test_imdb_first_builder_uses_all_qualified_ids_and_writes_review_only_pair(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        ("tt0000001", 8.1, 50000),
        ("tt0000002", 7.9, 30000),
        ("tt0000003", 8.4, 70000),
        ("tt0000004", 8.8, 90000),
        ("tt0000005", 9.0, 100000),
        ("tt0000006", 8.0, 40000),
        ("tt0000007", 5.9, 90000),
        ("tt0000008", 6.2, 50000),
        ("tt0000009", 6.4, 50000),
    ])
    basics_path = tmp_path / "title.basics.tsv.gz"
    _basics_file(basics_path, [
        ("tt0000001", "movie", "Horror A", "2001", "0", "Horror"),
        ("tt0000002", "movie", "Thriller B", "2002", "0", "Drama"),
        ("tt0000003", "movie", "Both C", "2003", "1", "Thriller"),
        ("tt0000004", "movie", "TMDB Doc", "2004", "0", "Mystery"),
        ("tt0000005", "movie", "IMDb Doc", "2005", "0", "Documentary"),
        ("tt0000006", "tvSeries", "Not Movie", "2006", "0", "Horror"),
        ("tt0000007", "movie", "Below Rating", "2007", "0", "Horror"),
        ("tt0000008", "movie", "Lower Rated Horror", "2008", "0", "Horror"),
        ("tt0000009", "movie", "Below Thriller Threshold", "2009", "0", "Thriller"),
    ])
    matches = {
        "tt0000001": (101, {"id": 101, "genre_ids": [27], "title": "Horror A"}),
        "tt0000002": (102, {"id": 102, "genre_ids": [53], "title": "Thriller B"}),
        "tt0000003": (103, {"id": 103, "genre_ids": [27, 53], "title": "Both C"}),
        "tt0000004": (104, {"id": 104, "genre_ids": [27, 99], "title": "TMDB Doc"}),
        "tt0000008": (108, {"id": 108, "genre_ids": [27], "title": "Lower Rated Horror"}),
        "tt0000009": (109, {"id": 109, "genre_ids": [53], "title": "Below Thriller Threshold"}),
    }
    calls = []

    def resolve(token, imdb_id):
        calls.append(imdb_id)
        return matches.get(imdb_id)

    monkeypatch.setattr(builder, "_resolve_imdb_id", resolve)
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)

    output = tmp_path / "candidates" / "2026-12-01"
    report = builder.build_candidates(
        output, "2026-12-01", token="test-token",
        ratings_index=ratings_path, basics_path=basics_path,
    )

    assert set(calls) == {"tt0000001", "tt0000002", "tt0000003", "tt0000004", "tt0000008", "tt0000009"}
    assert report["approved"] is False
    assert report["rules"]["minimum_imdb_rating_by_chart"] == {"horror": 6.0, "thriller": 6.5}
    assert report["rules"]["minimum_imdb_votes"] == 25000
    assert report["mapping_cache"]["resolved_via_find"] == 6
    assert report["quality"]["horror"]["eligible_candidates"] == 3
    assert report["quality"]["thriller"]["eligible_candidates"] == 2
    assert report["cross_chart_overlap"] == 1
    assert report["eligibility_audit"]["imdb_documentary"] == 1
    assert report["quality"]["horror"]["rejected"]["tmdb_documentary"] == 1
    assert (output / "horror.csv").is_file()
    assert (output / "thriller.csv").is_file()
    assert (output / "DIFF.md").is_file()
    assert (output / "audit.jsonl").is_file()
    audit_rows = [json.loads(line) for line in (output / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(audit_rows) == 8
    assert {row["imdb_id"] for row in audit_rows} == {
        "tt0000001", "tt0000002", "tt0000003", "tt0000004",
        "tt0000005", "tt0000006", "tt0000008", "tt0000009"
    }
    assert {row["imdb_id"]: row["decision"] for row in audit_rows}["tt0000006"] == "not_movie"
    saved_report = json.loads((output / "review-report.json").read_text())
    assert saved_report["approved"] is False
    assert saved_report["audit"]["records"] == 8
    assert "audit.jsonl" in saved_report["artifacts_sha256"]

    with (output / "horror.csv").open(encoding="utf-8", newline="") as handle:
        horror = list(csv.DictReader(handle))
    assert [row["imdb_id"] for row in horror] == ["tt0000003", "tt0000001", "tt0000008"]
    assert horror[0]["isAdult"] == "1"
    assert {row["imdb_id"] for row in horror} == {"tt0000001", "tt0000003", "tt0000008"}


def test_chart_specific_rating_thresholds_are_applied_independently(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        ("tt0000001", 6.0, 25000),
        ("tt0000002", 6.4, 25000),
        ("tt0000003", 6.5, 25000),
    ])
    basics_path = tmp_path / "title.basics.tsv.gz"
    _basics_file(basics_path, [
        ("tt0000001", "movie", "Horror at 6.0", "2001", "0", "Horror"),
        ("tt0000002", "movie", "Thriller at 6.4", "2002", "0", "Thriller"),
        ("tt0000003", "movie", "Thriller at 6.5", "2003", "0", "Thriller"),
    ])
    resolved = {
        "tt0000001": (101, {"id": 101, "genre_ids": [27], "title": "Horror at 6.0"}),
        "tt0000002": (102, {"id": 102, "genre_ids": [53], "title": "Thriller at 6.4"}),
        "tt0000003": (103, {"id": 103, "genre_ids": [53], "title": "Thriller at 6.5"}),
    }
    monkeypatch.setattr(builder, "_resolve_all", lambda *args, **kwargs: (resolved, {
        "cache_hits": 0, "resolved_via_find": 3, "unmatched_or_ambiguous": 0
    }))
    output = tmp_path / "out"
    report = builder.build_candidates(
        output, "2026-12-01", token="token",
        ratings_index=ratings_path, basics_path=basics_path,
    )
    with (output / "horror.csv").open(encoding="utf-8", newline="") as handle:
        horror_ids = {row["imdb_id"] for row in csv.DictReader(handle)}
    with (output / "thriller.csv").open(encoding="utf-8", newline="") as handle:
        thriller_ids = {row["imdb_id"] for row in csv.DictReader(handle)}
    assert horror_ids == {"tt0000001"}
    assert thriller_ids == {"tt0000003"}
    assert report["quality"]["thriller"]["rejected"]["below_rating"] == 1


def test_exact_tmdb_find_requires_exactly_one_movie_result(monkeypatch):
    payloads = iter([
        {"movie_results": [{"id": 11, "genre_ids": [27], "overview": "must not be persisted"}]},
        {"movie_results": []},
        {"movie_results": [{"id": 11, "genre_ids": [27]}, {"id": 12, "genre_ids": [27]}]},
    ])
    monkeypatch.setattr(builder, "_tmdb_get", lambda *args: next(payloads))
    match = builder._resolve_imdb_id("token", "tt0000001")
    assert match[0] == 11
    assert "overview" not in match[1]
    assert builder._resolve_imdb_id("token", "tt0000002") is None
    assert builder._resolve_imdb_id("token", "tt0000003") is None


def test_mapping_cache_reuses_fresh_entries_and_drops_no_longer_eligible_ids(tmp_path, monkeypatch):
    cache = tmp_path / "mapping-cache.json"
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    calls = []
    monkeypatch.setattr(
        builder, "_resolve_imdb_id",
        lambda token, imdb_id: calls.append(imdb_id) or (21, {"id": 21, "genre_ids": [53]}),
    )
    first, stats = builder._resolve_all("token", {"tt0000001", "tt0000002"}, cache, now=now)
    assert len(first) == 2
    assert stats["resolved_via_find"] == 2
    assert len(calls) == 2

    second, stats = builder._resolve_all("token", {"tt0000001"}, cache, now=now)
    assert second["tt0000001"][0] == 21
    assert stats["cache_hits"] == 1
    assert stats["resolved_via_find"] == 0
    assert len(calls) == 2
    saved = json.loads(cache.read_text())
    assert set(saved["entries"]) == {"tt0000001"}


def test_duplicate_tmdb_mapping_excludes_all_conflicting_imdb_ids(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        ("tt0000001", 8.1, 50000), ("tt0000002", 8.2, 50000),
        ("tt0000003", 8.3, 50000), ("tt0000004", 8.4, 50000), ("tt0000005", 8.5, 50000),
    ])
    basics_path = tmp_path / "title.basics.tsv.gz"
    _basics_file(basics_path, [
        ("tt0000001", "movie", "A", "2001", "0", "Horror"),
        ("tt0000002", "movie", "B", "2002", "0", "Horror"),
        ("tt0000003", "movie", "C", "2003", "0", "Thriller"),
        ("tt0000004", "movie", "D", "2004", "0", "Thriller"),
        ("tt0000005", "movie", "E", "2005", "0", "Horror"),
    ])
    resolved = {
        "tt0000001": (1, {"id": 1, "genre_ids": [27], "title": "A"}),
        "tt0000002": (1, {"id": 1, "genre_ids": [27], "title": "B"}),
        "tt0000003": (3, {"id": 3, "genre_ids": [53], "title": "C"}),
        "tt0000004": (4, {"id": 4, "genre_ids": [53], "title": "D"}),
        "tt0000005": (5, {"id": 5, "genre_ids": [27], "title": "E"}),
    }
    monkeypatch.setattr(builder, "_resolve_all", lambda *args, **kwargs: (resolved, {
        "cache_hits": 0, "resolved_via_find": 5, "unmatched_or_ambiguous": 0
    }))
    output = tmp_path / "out"
    report = builder.build_candidates(
        output, "2026-12-01", token="token",
        ratings_index=ratings_path, basics_path=basics_path,
    )
    assert report["conflicting_tmdb_mappings_excluded"] == 2
    with (output / "horror.csv").open(encoding="utf-8", newline="") as handle:
        assert [row["imdb_id"] for row in csv.DictReader(handle)] == ["tt0000005"]


def test_candidate_builder_refuses_empty_chart_pair(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [])
    basics_path = tmp_path / "title.basics.tsv.gz"
    _basics_file(basics_path, [])
    monkeypatch.setattr(builder, "_resolve_all", lambda *args, **kwargs: ({}, {
        "cache_hits": 0, "resolved_via_find": 0, "unmatched_or_ambiguous": 0
    }))
    with pytest.raises(ValueError, match="empty"):
        builder.build_candidates(
            tmp_path / "out", "2026-12-01", token="token",
            ratings_index=ratings_path, basics_path=basics_path,
        )


def test_monthly_refresh_replaces_basics_only_after_full_validation(tmp_path, monkeypatch):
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
    assert gzip.open(cache, "rb").readline().startswith(b"tconst\ttitleType")
    assert not cache.with_suffix(cache.suffix + ".part").exists()


def test_monthly_refresh_failure_preserves_previous_basics_cache(tmp_path, monkeypatch):
    cache = tmp_path / "title.basics.tsv.gz"
    original = b"previous-good-cache" * 100
    cache.write_bytes(original)

    def fail_download(*args, **kwargs):
        raise OSError("simulated IMDb dataset outage")

    monkeypatch.setattr(builder.urllib.request, "urlopen", fail_download)
    with pytest.raises(OSError, match="dataset outage"):
        builder._download_basics(cache, refresh=True)

    assert cache.read_bytes() == original
    assert not cache.with_suffix(cache.suffix + ".part").exists()

def test_mapping_cache_checkpoints_completed_lookups_before_later_failure(tmp_path, monkeypatch):
    cache = tmp_path / "mapping-cache.json"
    imdb_ids = {f"tt{i:07d}" for i in range(1, 102)}
    calls = []

    def resolve(token, imdb_id):
        calls.append(imdb_id)
        if len(calls) == 101:
            raise RuntimeError("simulated TMDB outage after first checkpoint")
        numeric_id = int(imdb_id[2:])
        return numeric_id, {"id": numeric_id, "genre_ids": [27]}

    monkeypatch.setattr(builder, "_resolve_imdb_id", resolve)
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError, match="simulated TMDB outage"):
        builder._resolve_all("token", imdb_ids, cache)

    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert len(saved["entries"]) == 100
    assert f"tt{1:07d}" in saved["entries"]
    assert f"tt{100:07d}" in saved["entries"]
    assert f"tt{101:07d}" not in saved["entries"]



def test_daily_mapping_cache_refresh_only_updates_oldest_bounded_batch_and_prunes_ineligible(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        ("tt0000001", 8.0, 30000),
        ("tt0000002", 8.1, 30000),
        ("tt0000003", 8.2, 30000),
    ])
    cache = tmp_path / "mapping-cache.json"
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cache.write_text(json.dumps({
        "version": builder.MAPPING_CACHE_VERSION,
        "entries": {
            f"tt000000{i}": {
                "tmdb_id": i, "cached_at": (base + timedelta(days=i)).isoformat(),
                "movie": {"id": i, "genre_ids": [27]},
            }
            for i in (1, 2, 3, 4)
        },
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        builder, "_resolve_imdb_id",
        lambda token, imdb_id: calls.append(imdb_id) or (
            int(imdb_id[-1]), {"id": int(imdb_id[-1]), "genre_ids": [53]}
        ),
    )
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)

    stats = builder.refresh_mapping_cache_batch(
        "token", ratings_path, cache, batch_size=2,
        now=datetime(2026, 12, 10, tzinfo=timezone.utc),
    )

    assert calls == ["tt0000001", "tt0000002"]
    assert stats["selected"] == 2
    assert stats["refreshed"] == 2
    assert stats["removed_no_longer_eligible"] == 1
    saved = json.loads(cache.read_text(encoding="utf-8"))["entries"]
    assert set(saved) == {"tt0000001", "tt0000002", "tt0000003"}
    assert saved["tt0000001"]["movie"]["genre_ids"] == [53]
    assert saved["tt0000003"]["cached_at"] == (base + timedelta(days=3)).isoformat()


def test_daily_mapping_cache_refresh_persists_completed_lookup_on_later_failure(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        (f"tt{i:07d}", 8.0, 30000) for i in range(1, 4)
    ])
    cache = tmp_path / "mapping-cache.json"
    cache.write_text(json.dumps({
        "version": builder.MAPPING_CACHE_VERSION,
        "entries": {
            f"tt{i:07d}": {
                "tmdb_id": i, "cached_at": "2026-10-01T00:00:00+00:00",
                "movie": {"id": i, "genre_ids": [27]},
            }
            for i in range(1, 4)
        },
    }), encoding="utf-8")
    calls = []

    def resolve(token, imdb_id):
        calls.append(imdb_id)
        if len(calls) == 2:
            raise RuntimeError("simulated outage")
        return 99, {"id": 99, "genre_ids": [53]}

    monkeypatch.setattr(builder, "_resolve_imdb_id", resolve)
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="simulated outage"):
        builder.refresh_mapping_cache_batch(
            "token", ratings_path, cache, batch_size=3,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
    saved = json.loads(cache.read_text(encoding="utf-8"))["entries"]
    assert saved["tt0000001"]["tmdb_id"] == 99
    assert saved["tt0000002"]["tmdb_id"] == 2

def test_mapping_cache_re_resolves_entries_older_than_ttl(tmp_path, monkeypatch):
    from datetime import timedelta

    cache = tmp_path / "mapping-cache.json"
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    old_timestamp = (now - timedelta(days=builder.MAPPING_CACHE_TTL_DAYS, seconds=1)).isoformat()
    cache.write_text(json.dumps({
        "version": builder.MAPPING_CACHE_VERSION,
        "entries": {
            "tt0000001": {
                "tmdb_id": 21,
                "cached_at": old_timestamp,
                "movie": {"id": 21, "genre_ids": [27], "title": "Old title"},
            }
        },
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        builder, "_resolve_imdb_id",
        lambda token, imdb_id: calls.append(imdb_id) or (22, {
            "id": 22, "genre_ids": [53], "title": "Refreshed title"
        }),
    )
    resolved, stats = builder._resolve_all("token", {"tt0000001"}, cache, now=now)

    assert calls == ["tt0000001"]
    assert stats["cache_hits"] == 0
    assert stats["resolved_via_find"] == 1
    assert resolved["tt0000001"][0] == 22
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert saved["entries"]["tt0000001"]["movie"]["title"] == "Refreshed title"
    assert saved["entries"]["tt0000001"]["cached_at"] == now.isoformat()


def test_mapping_cache_entry_at_ttl_boundary_is_still_fresh(tmp_path, monkeypatch):
    from datetime import timedelta

    cache = tmp_path / "mapping-cache.json"
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    cache.write_text(json.dumps({
        "version": builder.MAPPING_CACHE_VERSION,
        "entries": {
            "tt0000001": {
                "tmdb_id": 21,
                "cached_at": (now - timedelta(days=builder.MAPPING_CACHE_TTL_DAYS)).isoformat(),
                "movie": {"id": 21, "genre_ids": [27], "title": "Boundary title"},
            }
        },
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        builder, "_resolve_imdb_id",
        lambda token, imdb_id: calls.append(imdb_id) or None,
    )
    resolved, stats = builder._resolve_all("token", {"tt0000001"}, cache, now=now)

    assert calls == []
    assert stats["cache_hits"] == 1
    assert stats["resolved_via_find"] == 0
    assert resolved["tt0000001"][0] == 21


def test_previous_snapshot_baseline_requires_both_chart_files(tmp_path):
    previous = tmp_path / "published"
    previous.mkdir()
    (previous / "horror.csv").write_text("imdb_id\ntt0000001\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="Previous published chart baseline"):
        builder._read_previous(previous, "thriller.csv")



def test_candidate_builder_uses_database_membership_sets_as_previous_baseline(tmp_path, monkeypatch):
    ratings_path = tmp_path / "ratings.sqlite3"
    _ratings_db(ratings_path, [
        ("tt0000001", 8.1, 50000),
        ("tt0000002", 8.2, 50000),
    ])
    basics_path = tmp_path / "title.basics.tsv.gz"
    _basics_file(basics_path, [
        ("tt0000001", "movie", "Horror A", "2001", "0", "Horror"),
        ("tt0000002", "movie", "Thriller B", "2002", "0", "Thriller"),
    ])
    resolved = {
        "tt0000001": (101, {"id": 101, "genre_ids": [27], "title": "Horror A"}),
        "tt0000002": (102, {"id": 102, "genre_ids": [53], "title": "Thriller B"}),
    }
    monkeypatch.setattr(builder, "_resolve_all", lambda *args, **kwargs: (resolved, {
        "cache_hits": 2, "resolved_via_find": 0, "unmatched_or_ambiguous": 0
    }))
    output = tmp_path / "candidates"
    report = builder.build_candidates(
        output, "2027-01-01", token="token",
        ratings_index=ratings_path, basics_path=basics_path,
        previous_ids={
            "horror": {"tt0000001", "tt0000008", "tt0000009"},
            "thriller": {"tt0000002"},
        },
    )

    assert report["quality"]["horror"]["added_since_previous"] == 0
    assert report["quality"]["horror"]["removed_since_previous"] == 2
    assert report["quality"]["thriller"]["added_since_previous"] == 0
    assert report["quality"]["thriller"]["removed_since_previous"] == 0
    assert "candidate_count_changed_by_more_than_50_percent" in report["quality"]["horror"]["warnings"]
