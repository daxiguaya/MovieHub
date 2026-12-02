"""Tests for the mounted-config IMDb updater."""
import json
from datetime import date

import pytest

from scripts import imdb_update_daemon as updater


def test_config_is_reloaded_from_mounted_json(tmp_path, monkeypatch):
    config_path = tmp_path / "imdb-update.json"
    monkeypatch.setattr(updater, "CONFIG_PATH", config_path)
    assert updater.load_config()["enabled"] is True
    assert updater.load_config()["auto_apply"] is True
    assert updater.load_config()["run_at"] == "00:00"
    assert updater.load_config()["timezone"] == "Asia/Shanghai"

    replacement = config_path.with_suffix(".tmp")
    replacement.write_text(json.dumps({
        "enabled": True,
        "run_at": "03:15",
        "timezone": "Asia/Singapore",
        "auto_apply": False,
    }), encoding="utf-8")
    replacement.replace(config_path)
    config = updater.load_config()
    assert config["enabled"] is True
    assert config["run_at"] == "03:15"


def test_rejects_invalid_schedule(tmp_path, monkeypatch):
    config_path = tmp_path / "imdb-update.json"
    config_path.write_text(json.dumps({"run_at": "25:99"}), encoding="utf-8")
    monkeypatch.setattr(updater, "CONFIG_PATH", config_path)
    with pytest.raises(ValueError, match="run_at"):
        updater.load_config()


def test_unchanged_etag_skips_download_and_marks_day_complete(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(updater, "STATE_PATH", state_path)
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"same-version"', "last_modified": "", "content_length": "123"
    })
    monkeypatch.setattr(updater, "download_snapshot", lambda: pytest.fail("must not download"))
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    (tmp_path / "imdb-ratings.sqlite3").write_bytes(b"present")
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: "same-catalogue")
    state = {
        "dataset_fingerprint": '"same-version"',
        "local_catalogue_fingerprint": "same-catalogue",
        "last_result": {
            "status": "applied",
            "dry_run": {
                "local": {"valid": True, "matched": 20},
                "full_index": {"valid": True, "indexed_titles": 1000000},
            },
        },
    }
    result = updater.run_update({}, state, date(2026, 11, 26))
    assert result["status"] == "unchanged_dataset"
    assert state["last_successful_date"] == "2026-11-26"
    assert state["local_catalogue_fingerprint"] == "same-catalogue"
    assert json.loads(state_path.read_text())["last_successful_date"] == "2026-11-26"


def test_new_snapshot_runs_dry_run_without_auto_applying(tmp_path, monkeypatch):
    snapshot = tmp_path / "title.ratings.tsv.gz"
    snapshot.write_bytes(b"test")
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: "catalogue-v1")
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"new-version"', "last_modified": "", "content_length": "4"
    })
    monkeypatch.setattr(updater, "download_snapshot", lambda: (snapshot, "sha256"))
    calls = []
    monkeypatch.setattr(updater, "import_imdb_ratings", lambda path, apply=False: (
        calls.append(("local", apply)) or {"valid": True, "matched": 12, "changed": 3}
    ))
    monkeypatch.setattr(updater, "import_imdb_rating_index", lambda path, apply=False, min_rows=100000: (
        calls.append(("index", apply)) or {"valid": True, "indexed_titles": 1500000}
    ))
    state = {}
    result = updater.run_update({"auto_apply": False, "min_matched": 1, "min_index_rows": 100}, state, date(2026, 11, 26))
    assert result["status"] == "dry_run_only"
    assert calls == [("local", False), ("index", False)]
    assert state["dataset_fingerprint"] == '"new-version"'



def test_enabling_auto_apply_applies_saved_dry_run_snapshot(tmp_path, monkeypatch):
    snapshot_dir = tmp_path / "imdb"
    snapshot_dir.mkdir()
    (snapshot_dir / "title.ratings.tsv.gz").write_bytes(b"snapshot")
    monkeypatch.setattr(updater, "IMPORT_DIR", snapshot_dir)
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"known-version"', "last_modified": "", "content_length": "8"
    })
    calls = []
    def fake_import(path, apply=False, min_rows=100000):
        calls.append(apply)
        return {"valid": True, "matched": 12, "indexed_titles": 12, "changed": 2, "applied": apply}
    monkeypatch.setattr(updater, "import_imdb_ratings", fake_import)
    monkeypatch.setattr(updater, "import_imdb_rating_index", fake_import)
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: "catalogue-v1")
    monkeypatch.setattr(updater, "prune_backups", lambda path, keep: None)
    state = {
        "dataset_fingerprint": '"known-version"',
        "last_result": {"status": "dry_run_only"},
    }
    result = updater.run_update(
        {"auto_apply": True, "min_matched": 10, "min_index_rows": 10, "backup_keep": 7},
        state,
        date(2026, 11, 27),
    )
    assert result["status"] == "applied"
    assert calls == [False, False, True, True]



def test_old_dry_run_state_builds_missing_full_index_without_new_etag(tmp_path, monkeypatch):
    snapshot_dir = tmp_path / "imdb-imports"
    snapshot_dir.mkdir()
    (snapshot_dir / "title.ratings.tsv.gz").write_bytes(b"cached snapshot")
    monkeypatch.setattr(updater, "IMPORT_DIR", snapshot_dir)
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: "catalogue-v1")
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"same-version"', "last_modified": "", "content_length": "123"
    })
    calls = []
    monkeypatch.setattr(updater, "import_imdb_ratings", lambda path, apply=False: (
        calls.append(("local", apply)) or {"valid": True, "matched": 263}
    ))
    monkeypatch.setattr(updater, "import_imdb_rating_index", lambda path, apply=False, min_rows=100000: (
        calls.append(("index", apply)) or {"valid": True, "indexed_titles": 1500000}
    ))
    state = {
        "dataset_fingerprint": '"same-version"',
        "last_result": {"status": "dry_run_only", "dry_run": {"matched": 263}},
    }
    result = updater.run_update(
        {"auto_apply": False, "min_matched": 10, "min_index_rows": 100000},
        state,
        date(2026, 11, 27),
    )
    assert result["status"] == "dry_run_only"
    assert result["dry_run"]["full_index"]["indexed_titles"] == 1500000
    assert calls == [("local", False), ("index", False)]



def test_updater_checks_configured_index_path_for_unchanged_etag(tmp_path, monkeypatch):
    custom_index = tmp_path / "custom" / "ratings-index.sqlite3"
    custom_index.parent.mkdir()
    custom_index.write_bytes(b"present")
    monkeypatch.setenv("IMDB_RATINGS_INDEX_PATH", str(custom_index))
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"same-version"', "last_modified": "", "content_length": "123"
    })
    monkeypatch.setattr(updater, "download_snapshot", lambda: pytest.fail("must not download"))
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: "catalogue-v1")
    state = {
        "dataset_fingerprint": '"same-version"',
        "local_catalogue_fingerprint": "catalogue-v1",
        "last_result": {
            "status": "applied",
            "dry_run": {
                "local": {"valid": True, "matched": 20},
                "full_index": {"valid": True, "indexed_titles": 1000000},
            },
        },
    }

    result = updater.run_update({}, state, date(2026, 11, 27))

    assert result["status"] == "unchanged_dataset"



def test_unchanged_etag_refreshes_local_ratings_when_catalogue_changes(tmp_path, monkeypatch):
    snapshot_dir = tmp_path / "imdb-imports"
    snapshot_dir.mkdir()
    snapshot = snapshot_dir / "title.ratings.tsv.gz"
    snapshot.write_bytes(b"saved official snapshot")
    monkeypatch.setattr(updater, "IMPORT_DIR", snapshot_dir)
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"same-version"', "last_modified": "", "content_length": "123"
    })
    monkeypatch.setattr(updater, "download_snapshot", lambda: pytest.fail("saved snapshot should be reused"))
    fingerprints = iter(["catalogue-v2", "catalogue-v2"])
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: next(fingerprints))
    calls = []
    monkeypatch.setattr(updater, "import_imdb_ratings", lambda path, apply=False: (
        calls.append(("local", apply)) or {"valid": True, "matched": 275, "changed": 12}
    ))
    monkeypatch.setattr(updater, "import_imdb_rating_index", lambda *args, **kwargs: (
        calls.append(("index", kwargs.get("apply", False)))
        or {"valid": True, "indexed_titles": 1500000}
    ))
    monkeypatch.setattr(updater, "index_database_path", lambda: tmp_path / "imdb-ratings.sqlite3")
    (tmp_path / "imdb-ratings.sqlite3").write_bytes(b"present")
    state = {
        "dataset_fingerprint": '"same-version"',
        "local_catalogue_fingerprint": "catalogue-v1",
        "last_result": {
            "status": "applied",
            "dry_run": {
                "local": {"valid": True, "matched": 263},
                "full_index": {"valid": True, "indexed_titles": 1500000},
            },
        },
    }

    result = updater.run_update(
        {"auto_apply": False, "min_matched": 10, "min_index_rows": 100000},
        state,
        date(2026, 11, 28),
    )

    assert result["status"] == "dry_run_only"
    assert result["dry_run"]["local"]["matched"] == 275
    assert calls == [("local", False)]
    saved_state = json.loads((tmp_path / "state.json").read_text())
    assert saved_state["local_catalogue_fingerprint"] == "catalogue-v2"


def test_catalogue_change_during_refresh_does_not_mark_day_complete(tmp_path, monkeypatch):
    snapshot_dir = tmp_path / "imdb-imports"
    snapshot_dir.mkdir()
    (snapshot_dir / "title.ratings.tsv.gz").write_bytes(b"saved official snapshot")
    monkeypatch.setattr(updater, "IMPORT_DIR", snapshot_dir)
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": '"same-version"', "last_modified": "", "content_length": "123"
    })
    fingerprints = iter(["catalogue-v2", "catalogue-v3"])
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(updater, "index_database_path", lambda: tmp_path / "imdb-ratings.sqlite3")
    (tmp_path / "imdb-ratings.sqlite3").write_bytes(b"present")
    calls = []
    monkeypatch.setattr(updater, "import_imdb_ratings", lambda path, apply=False: (
        calls.append(apply) or {"valid": True, "matched": 275}
    ))
    state = {
        "dataset_fingerprint": '"same-version"',
        "local_catalogue_fingerprint": "catalogue-v1",
        "last_result": {
            "status": "applied",
            "dry_run": {
                "local": {"valid": True, "matched": 263},
                "full_index": {"valid": True, "indexed_titles": 1500000},
            },
        },
    }

    with pytest.raises(RuntimeError, match="catalogue changed during refresh"):
        updater.run_update(
            {"auto_apply": False, "min_matched": 10, "min_index_rows": 100000},
            state,
            date(2026, 11, 28),
        )

    assert not (tmp_path / "state.json").exists()



def test_unchanged_snapshot_without_http_validators_refreshes_changed_catalogue(tmp_path, monkeypatch):
    snapshot_dir = tmp_path / "imdb-imports"
    snapshot_dir.mkdir()
    snapshot = snapshot_dir / "title.ratings.tsv.gz"
    snapshot.write_bytes(b"same official snapshot")
    index_path = tmp_path / "imdb-ratings.sqlite3"
    index_path.write_bytes(b"present")
    monkeypatch.setattr(updater, "IMPORT_DIR", snapshot_dir)
    monkeypatch.setattr(updater, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(updater, "get_db_path", lambda: tmp_path / "movies.db")
    monkeypatch.setattr(updater, "index_database_path", lambda: index_path)
    monkeypatch.setattr(updater, "request_headers", lambda: {
        "etag": "", "last_modified": "", "content_length": ""
    })
    monkeypatch.setattr(updater, "download_snapshot", lambda: (snapshot, "same-sha256"))
    fingerprints = iter(["catalogue-v2", "catalogue-v2"])
    monkeypatch.setattr(updater, "local_catalogue_fingerprint", lambda: next(fingerprints))
    calls = []
    monkeypatch.setattr(updater, "import_imdb_ratings", lambda path, apply=False: (
        calls.append(("local", apply)) or {"valid": True, "matched": 280, "changed": 7}
    ))
    monkeypatch.setattr(
        updater,
        "import_imdb_rating_index",
        lambda *args, **kwargs: pytest.fail("the existing full index must not be rebuilt"),
    )
    state = {
        "dataset_fingerprint": "same-sha256",
        "dataset_sha256": "same-sha256",
        "local_catalogue_fingerprint": "catalogue-v1",
        "last_result": {
            "status": "applied",
            "dry_run": {
                "local": {"valid": True, "matched": 263},
                "full_index": {"valid": True, "indexed_titles": 1500000},
            },
        },
    }

    result = updater.run_update(
        {"auto_apply": False, "min_matched": 10, "min_index_rows": 100000},
        state,
        date(2026, 11, 29),
    )

    assert result["status"] == "dry_run_only"
    assert result["dry_run"]["local"]["matched"] == 280
    assert calls == [("local", False)]
    saved_state = json.loads((tmp_path / "state.json").read_text())
    assert saved_state["local_catalogue_fingerprint"] == "catalogue-v2"


def test_monthly_theme_candidate_schedule_defaults_are_safe(tmp_path, monkeypatch):
    config_path = tmp_path / "imdb-update.json"
    monkeypatch.setattr(updater, "CONFIG_PATH", config_path)
    config = updater.load_config()
    assert config["theme_charts_enabled"] is False
    assert config["theme_charts_run_day"] == 1
    assert config["theme_charts_run_at"] == "02:00"
    assert config["theme_charts_max_pages"] == 20
    assert config["theme_charts_refresh_basics"] is True


def test_monthly_theme_candidate_runner_only_generates_review_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(updater.settings, "data_dir", tmp_path)
    monkeypatch.setattr(updater.settings, "tmdb_api_read_token", "test-token")
    monkeypatch.setattr(updater, "index_database_path", lambda: tmp_path / "imdb-ratings.sqlite3")
    monkeypatch.setattr(updater, "write_state", lambda state: None)
    initial_snapshot = tmp_path / "discovery" / "theme-charts" / "2026-12-02"
    initial_snapshot.mkdir(parents=True)
    (initial_snapshot / "horror.csv").write_text("imdb_id\\ntt0000001\\n", encoding="utf-8")
    (initial_snapshot / "thriller.csv").write_text("imdb_id\\ntt0000002\\n", encoding="utf-8")
    calls = []

    def fake_build(output_dir, snapshot_date, **kwargs):
        calls.append((output_dir, snapshot_date, kwargs))
        return {"approved": False, "quality": {}}

    monkeypatch.setattr(updater, "build_candidates", fake_build)
    state = {}
    result = updater.run_theme_chart_candidates(
        {
            "theme_charts_max_pages": 12,
            "theme_charts_min_tmdb_votes": 1500,
            "theme_charts_refresh_basics": True,
        },
        state,
        date(2027, 1, 1),
    )

    assert result["approved"] is False
    assert len(calls) == 1
    assert calls[0][0] == tmp_path / "discovery" / "theme-chart-candidates" / "2027-01-01"
    assert calls[0][1] == "2027-01-01"
    assert calls[0][2]["max_pages"] == 12
    assert calls[0][2]["previous_dir"] == initial_snapshot
    assert calls[0][2]["refresh_basics"] is True
    assert state["last_theme_candidate_month"] == "2027-01"
    assert state["last_theme_candidate_date"] == "2027-01-01"


def test_theme_candidate_config_rejects_invalid_day(tmp_path, monkeypatch):
    config_path = tmp_path / "imdb-update.json"
    config_path.write_text(json.dumps({"theme_charts_run_day": 31}), encoding="utf-8")
    monkeypatch.setattr(updater, "CONFIG_PATH", config_path)
    with pytest.raises(ValueError, match="theme_charts_run_day"):
        updater.load_config()
