import hashlib
import json

import pytest

from scripts.import_theme_charts import verify_manual_approval


def test_manual_approval_requires_report_and_explicit_cli_confirmation_data(tmp_path):
    horror = tmp_path / "horror.csv"
    thriller = tmp_path / "thriller.csv"
    horror.write_text("imdb_id\ntt0000001\n", encoding="utf-8")
    thriller.write_text("imdb_id\ntt0000002\n", encoding="utf-8")
    report = {
        "snapshot_date": "2026-12-01",
        "approved": True,
        "artifacts_sha256": {
            "horror.csv": hashlib.sha256(horror.read_bytes()).hexdigest(),
            "thriller.csv": hashlib.sha256(thriller.read_bytes()).hexdigest(),
        },
    }
    (tmp_path / "review-report.json").write_text(json.dumps(report), encoding="utf-8")

    verify_manual_approval(tmp_path, "2026-12-01")


def test_manual_approval_rejects_unapproved_or_modified_candidate(tmp_path):
    horror = tmp_path / "horror.csv"
    thriller = tmp_path / "thriller.csv"
    horror.write_text("horror", encoding="utf-8")
    thriller.write_text("thriller", encoding="utf-8")
    report = {
        "snapshot_date": "2026-12-01",
        "approved": False,
        "artifacts_sha256": {
            "horror.csv": hashlib.sha256(horror.read_bytes()).hexdigest(),
            "thriller.csv": hashlib.sha256(thriller.read_bytes()).hexdigest(),
        },
    }
    report_path = tmp_path / "review-report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")

    with pytest.raises(ValueError, match="not manually approved"):
        verify_manual_approval(tmp_path, "2026-12-01")

    report["approved"] = True
    report_path.write_text(json.dumps(report), encoding="utf-8")
    horror.write_text("changed after review", encoding="utf-8")
    with pytest.raises(ValueError, match="changed after review"):
        verify_manual_approval(tmp_path, "2026-12-01")
