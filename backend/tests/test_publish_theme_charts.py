import csv
import hashlib
import json
from contextlib import contextmanager

from scripts import publish_theme_charts as publisher


def _make_snapshot(root):
    root.mkdir(parents=True)
    fields = [
        "imdb_id", "title", "year", "imdb_rating", "imdb_votes",
        "imdb_genres", "titleType", "isAdult", "tmdb_id",
        "tmdb_title", "tmdb_original_title", "tmdb_release_date",
        "tmdb_genre_ids",
    ]
    horror = []
    thriller = []
    audit = {}
    for index in range(1, 40):
        imdb_id = f"tt{index:07d}"
        genre_ids = []
        if index <= 20:
            genre_ids.append(27)
        if index == 1 or index >= 21:
            genre_ids.append(53)
        audit[imdb_id] = {
            "imdb_id": imdb_id,
            "decision": "included",
            "included_in": (["horror"] if 27 in genre_ids else [])
            + (["thriller"] if 53 in genre_ids else []),
        }
        row = {
            "imdb_id": imdb_id,
            "title": f"Title {index:03d}",
            "year": "2000",
            "imdb_rating": "8.0",
            "imdb_votes": "30000",
            "imdb_genres": "Drama",
            "titleType": "movie",
            "isAdult": "0",
            "tmdb_id": str(1000 + index),
            "tmdb_title": f"Title {index}",
            "tmdb_original_title": f"Title {index}",
            "tmdb_release_date": "2000-01-01",
            "tmdb_genre_ids": json.dumps(genre_ids),
        }
        if 27 in genre_ids:
            horror.append(row)
        if 53 in genre_ids:
            thriller.append(row)

    for filename, rows in (("horror.csv", horror), ("thriller.csv", thriller)):
        with (root / filename).open("w", encoding="utf-8", newline="") as target:
            writer = csv.DictWriter(target, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)

    with (root / "audit.jsonl").open("w", encoding="utf-8") as target:
        for row in audit.values():
            target.write(json.dumps(row, sort_keys=True) + "\n")

    def digest(name):
        return hashlib.sha256((root / name).read_bytes()).hexdigest()

    report = {
        "snapshot_date": "2027-01-01",
        "approved": False,
        "eligibility_audit": {
            "imdb_rating_qualified": 39,
            "imdb_movie_non_documentary": 39,
            "missing_basics": 0,
            "missing_or_ambiguous_tmdb_match": 0,
            "conflicting_tmdb_mapping": 0,
        },
        "audit": {"records": 39, "reason_counts": {"included": 39}},
        "quality": {
            "horror": {
                "eligible_candidates": 20,
                "duplicate_imdb_ids": 0,
                "duplicate_tmdb_ids": 0,
                "warnings": [],
            },
            "thriller": {
                "eligible_candidates": 20,
                "duplicate_imdb_ids": 0,
                "duplicate_tmdb_ids": 0,
                "warnings": [],
            },
        },
        "cross_chart_overlap": 1,
        "artifacts_sha256": {
            name: digest(name)
            for name in ("horror.csv", "thriller.csv", "audit.jsonl")
        },
    }
    (root / "review-report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return report


def _add_count_change_warning(root, *slugs):
    report_path = root / "review-report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    for slug in slugs:
        report["quality"][slug]["warnings"].append(
            "candidate_count_changed_by_more_than_50_percent"
        )
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def test_publication_gate_uses_per_chart_rating_floors(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)

    horror_path = root / "horror.csv"
    with horror_path.open("r", encoding="utf-8", newline="") as source:
        horror_rows = list(csv.DictReader(source))
    horror_rows[0]["imdb_rating"] = "6.0"
    with horror_path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=horror_rows[0].keys())
        writer.writeheader()
        writer.writerows(horror_rows)
    assert len(publisher._read_csv(horror_path, "horror")) == 20

    thriller_path = root / "thriller.csv"
    with thriller_path.open("r", encoding="utf-8", newline="") as source:
        thriller_rows = list(csv.DictReader(source))
    thriller_rows[0]["imdb_rating"] = "6.4"
    with thriller_path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=thriller_rows[0].keys())
        writer.writeheader()
        writer.writerows(thriller_rows)
    try:
        publisher._read_csv(thriller_path, "thriller")
    except publisher.QualityGateError as exc:
        assert "IMDb eligibility" in str(exc)
    else:
        raise AssertionError("6.4-rated Thriller must fail the publication gate")


def test_quality_gate_blocks_modified_artifact(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    with (root / "horror.csv").open("a", encoding="utf-8") as target:
        target.write("\n")

    try:
        publisher.validate_candidate_snapshot(root, "2027-01-01")
    except publisher.QualityGateError as exc:
        assert "checksum" in str(exc)
    else:
        raise AssertionError("modified candidate artifact must fail closed")


def test_quality_gate_blocks_incomplete_audit(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    (root / "audit.jsonl").write_text("", encoding="utf-8")
    report_path = root / "review-report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["artifacts_sha256"]["audit.jsonl"] = hashlib.sha256(b"").hexdigest()
    report_path.write_text(json.dumps(report), encoding="utf-8")

    try:
        publisher.validate_candidate_snapshot(root, "2027-01-01")
    except publisher.QualityGateError as exc:
        assert "audit count" in str(exc)
    else:
        raise AssertionError("incomplete audit must fail closed")


def test_automatic_publisher_imports_both_charts_atomically(tmp_path, monkeypatch):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    calls = []
    monkeypatch.setattr(
        publisher.theme_chart_service,
        "import_snapshot",
        lambda directory, snapshot_date, expected_counts: (
            calls.append((directory, snapshot_date, expected_counts))
            or {"horror-high": 20, "thriller-high": 20}
        ),
    )

    class FakeRow(dict):
        pass

    class FakeConnection:
        def execute(self, _sql, params):
            slug = params[0]
            count = 20
            return type("Result", (), {
                "fetchone": lambda self: FakeRow(snapshot_date="2027-01-01", member_count=count)
            })()

    @contextmanager
    def fake_connect():
        yield FakeConnection()

    monkeypatch.setattr(publisher.theme_chart_service, "_connect", fake_connect)
    result = publisher.publish_candidates(root, "2027-01-01")

    assert result["status"] == "published"
    assert result["published"] is True
    assert result["counts"] == {"horror-high": 20, "thriller-high": 20}
    assert len(calls) == 1
    assert calls[0][2] == {"horror-high": 20, "thriller-high": 20}


def test_count_change_warning_requires_matching_explicit_date(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    _add_count_change_warning(root, "horror")

    for approval_date in (None, "2027-01-02"):
        try:
            publisher.validate_candidate_snapshot(
                root,
                "2027-01-01",
                allow_count_change_for_date=approval_date,
            )
        except publisher.QualityGateError as exc:
            assert "candidate count changed by more than 50%" in str(exc)
        else:
            raise AssertionError("count-change warning must require an exact date approval")

    report, charts = publisher.validate_candidate_snapshot(
        root,
        "2027-01-01",
        allow_count_change_for_date="2027-01-01",
    )
    assert report["snapshot_date"] == "2027-01-01"
    assert len(charts["horror"]) == 20


def test_count_change_exception_does_not_bypass_artifact_checksum(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    _add_count_change_warning(root, "horror")
    with (root / "horror.csv").open("a", encoding="utf-8") as target:
        target.write("\\n")

    try:
        publisher.validate_candidate_snapshot(
            root,
            "2027-01-01",
            allow_count_change_for_date="2027-01-01",
        )
    except publisher.QualityGateError as exc:
        assert "checksum" in str(exc)
    else:
        raise AssertionError("date approval must not bypass artifact checksums")


def test_count_change_exception_does_not_bypass_duplicate_gate(tmp_path):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    report = _add_count_change_warning(root, "horror")
    report["quality"]["horror"]["duplicate_imdb_ids"] = 1
    (root / "review-report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )

    try:
        publisher.validate_candidate_snapshot(
            root,
            "2027-01-01",
            allow_count_change_for_date="2027-01-01",
        )
    except publisher.QualityGateError as exc:
        assert "duplicate IMDb IDs" in str(exc)
    else:
        raise AssertionError("date approval must not bypass duplicate-ID checks")


def test_manual_publication_records_count_change_exception(tmp_path, monkeypatch):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    _add_count_change_warning(root, "horror", "thriller")
    monkeypatch.setattr(
        publisher.theme_chart_service,
        "import_snapshot",
        lambda *args, **kwargs: {"horror-high": 20, "thriller-high": 20},
    )

    class FakeConnection:
        def execute(self, _sql, params):
            return type("Result", (), {
                "fetchone": lambda self: {
                    "snapshot_date": "2027-01-01",
                    "member_count": 20,
                }
            })()

    @contextmanager
    def fake_connect():
        yield FakeConnection()

    monkeypatch.setattr(publisher.theme_chart_service, "_connect", fake_connect)
    result = publisher.publish_candidates(
        root,
        "2027-01-01",
        allow_count_change_for_date="2027-01-01",
    )

    assert result["status"] == "published"
    assert result["quality_gate"]["count_change_max_ratio"] == 0.5
    assert result["quality_gate"]["count_change_exception_date"] == "2027-01-01"
    assert result["quality_gate"]["count_change_exception_charts"] == ["horror", "thriller"]


def test_failed_post_publish_verification_removes_new_snapshot_and_restores_old_head(tmp_path, monkeypatch):
    root = tmp_path / "2027-01-01"
    _make_snapshot(root)
    monkeypatch.setattr(
        publisher.theme_chart_service,
        "import_snapshot",
        lambda *args, **kwargs: {"horror-high": 20, "thriller-high": 20},
    )
    deleted = []

    class FakeConnection:
        def execute(self, sql, params):
            if sql.startswith("SELECT"):
                slug = params[0]
                count = 19 if slug == "horror-high" else 20
                return type("Result", (), {
                    "fetchone": lambda self: {
                        "snapshot_date": "2027-01-01",
                        "member_count": count,
                    }
                })()
            deleted.append((sql, params))
            return None

    @contextmanager
    def fake_connect():
        yield FakeConnection()

    monkeypatch.setattr(publisher.theme_chart_service, "_connect", fake_connect)
    try:
        publisher.publish_candidates(root, "2027-01-01")
    except RuntimeError as exc:
        assert "Post-publish verification failed" in str(exc)
    else:
        raise AssertionError("post-publish mismatch must trigger rollback")

    assert len(deleted) == 4
    assert {params[1] for _sql, params in deleted} == {"horror-high", "thriller-high"}
