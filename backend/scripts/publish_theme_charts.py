"""Fail-closed automatic publication of private IMDb Horror/Thriller snapshots."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from app.services import theme_chart_service
from app.services.theme_chart_rules import CHART_MIN_IMDB_RATING, MIN_IMDB_VOTES

MIN_CHART_CANDIDATES = 20
MAX_CHART_CANDIDATES = 2000
MAX_MISSING_BASICS_RATIO = 0.01
MAX_UNMATCHED_MAPPING_RATIO = 0.05
MAX_CONFLICTING_MAPPING_RATIO = 0.01
CHARTS = {"horror": 27, "thriller": 53}


class QualityGateError(ValueError):
    """Candidate snapshot is validly generated but unsafe to publish."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_csv(path: Path, slug: str) -> list[dict[str, str]]:
    if not path.is_file():
        raise QualityGateError(f"Missing candidate artifact: {path.name}")
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        required = {
            "imdb_id", "title", "year", "imdb_rating", "imdb_votes",
            "imdb_genres", "titleType", "isAdult", "tmdb_id",
            "tmdb_title", "tmdb_original_title", "tmdb_release_date",
            "tmdb_genre_ids",
        }
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise QualityGateError(f"{path.name} missing columns: {sorted(missing)}")
        rows = list(reader)

    imdb_ids: set[str] = set()
    tmdb_ids: set[str] = set()
    for row in rows:
        imdb_id = row["imdb_id"]
        if not imdb_id.startswith("tt") or not imdb_id[2:].isdigit():
            raise QualityGateError(f"{path.name} has invalid IMDb ID: {imdb_id!r}")
        if imdb_id in imdb_ids:
            raise QualityGateError(f"{path.name} contains duplicate IMDb ID: {imdb_id}")
        imdb_ids.add(imdb_id)
        try:
            tmdb_id = int(row["tmdb_id"])
            rating = float(row["imdb_rating"])
            votes = int(row["imdb_votes"])
            genre_ids = json.loads(row["tmdb_genre_ids"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise QualityGateError(f"{path.name} has malformed numeric/genre fields for {imdb_id}") from exc
        if tmdb_id < 1 or tmdb_id in tmdb_ids:
            raise QualityGateError(f"{path.name} has invalid or duplicate TMDB ID: {tmdb_id}")
        tmdb_ids.add(tmdb_id)
        if rating < CHART_MIN_IMDB_RATING[slug] or votes < MIN_IMDB_VOTES or row["titleType"] != "movie":
            raise QualityGateError(f"{path.name} violates IMDb eligibility for {imdb_id}")
        if not isinstance(genre_ids, list) or CHARTS[slug] not in genre_ids or 99 in genre_ids:
            raise QualityGateError(f"{path.name} violates TMDB genre eligibility for {imdb_id}")
        if any(item.strip().casefold() == "documentary" for item in (row.get("imdb_genres") or "").split(",")):
            raise QualityGateError(f"{path.name} contains IMDb Documentary: {imdb_id}")
        if row.get("isAdult") not in {"0", "1"}:
            raise QualityGateError(f"{path.name} has invalid adult marker for {imdb_id}")
    return rows


def validate_candidate_snapshot(
    snapshot_dir: Path,
    snapshot_date: str,
    *,
    allow_count_change_for_date: str | None = None,
) -> tuple[dict[str, Any], dict[str, list[dict[str, str]]]]:
    report_path = snapshot_dir / "review-report.json"
    if not report_path.is_file():
        raise QualityGateError("Missing review-report.json")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QualityGateError("review-report.json is unreadable") from exc
    if not isinstance(report, dict):
        raise QualityGateError("review-report.json must contain a JSON object")
    if report.get("snapshot_date") != snapshot_date:
        raise QualityGateError("Candidate snapshot date does not match the scheduled date")

    hashes = report.get("artifacts_sha256")
    if not isinstance(hashes, dict):
        raise QualityGateError("Candidate report has no artifact checksums")
    for filename in ("horror.csv", "thriller.csv", "audit.jsonl"):
        expected = hashes.get(filename)
        path = snapshot_dir / filename
        if not isinstance(expected, str) or not path.is_file() or _sha256(path) != expected:
            raise QualityGateError(f"Candidate artifact checksum failed: {filename}")

    audit_path = snapshot_dir / "audit.jsonl"
    audit_records: list[dict[str, Any]] = []
    try:
        with audit_path.open("r", encoding="utf-8") as source:
            for line_number, line in enumerate(source, start=1):
                if not line.strip():
                    raise QualityGateError(f"Blank audit record at line {line_number}")
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise QualityGateError(f"Invalid audit record at line {line_number}")
                audit_records.append(record)
    except (OSError, json.JSONDecodeError) as exc:
        raise QualityGateError("Per-title audit JSONL is unreadable") from exc

    audit = report.get("audit") or {}
    eligibility = report.get("eligibility_audit") or {}
    if not isinstance(audit, dict) or not isinstance(eligibility, dict):
        raise QualityGateError("Candidate audit/eligibility report sections are malformed")
    expected_audit_count = int(eligibility.get("imdb_rating_qualified", -1))
    audit_ids = [str(record.get("imdb_id") or "") for record in audit_records]
    if len(audit_records) != expected_audit_count or len(audit_ids) != len(set(audit_ids)):
        raise QualityGateError("Per-title audit count or IMDb-ID uniqueness check failed")
    if int(audit.get("records", -1)) != len(audit_records):
        raise QualityGateError("Audit record count does not match the quality report")
    reason_counts: dict[str, int] = {}
    for record in audit_records:
        reason = str(record.get("decision") or "")
        if not reason or not re.fullmatch(r"tt[0-9]{7,12}", str(record.get("imdb_id") or "")):
            raise QualityGateError("Audit record is missing a valid IMDb ID or decision")
        included_in = record.get("included_in", [])
        if not isinstance(included_in, list) or any(item not in CHARTS for item in included_in):
            raise QualityGateError("Audit record has an invalid included_in chart list")
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
    if reason_counts != audit.get("reason_counts"):
        raise QualityGateError("Audit decision counts do not match the quality report")

    ratings_qualified = expected_audit_count
    movie_eligible = int(eligibility.get("imdb_movie_non_documentary", 0))
    missing_basics = int(eligibility.get("missing_basics", 0))
    unmatched = int(eligibility.get("missing_or_ambiguous_tmdb_match", 0))
    conflicts = int(eligibility.get("conflicting_tmdb_mapping", 0))
    audit_expected = {
        "missing_basics": missing_basics,
        "not_movie": int(eligibility.get("not_movie", 0)),
        "imdb_documentary": int(eligibility.get("imdb_documentary", 0)),
        "tmdb_unmatched_or_ambiguous": unmatched,
        "conflicting_tmdb_mapping": conflicts,
    }
    for reason, expected_count in audit_expected.items():
        if reason_counts.get(reason, 0) != expected_count:
            raise QualityGateError(f"Audit reason count does not match eligibility report: {reason}")
    audit_movie_eligible = ratings_qualified - sum(
        reason_counts.get(reason, 0)
        for reason in ("missing_basics", "not_movie", "imdb_documentary")
    )
    if audit_movie_eligible != movie_eligible:
        raise QualityGateError("IMDb movie eligibility count does not match the per-title audit")
    if ratings_qualified < 1 or movie_eligible < 1:
        raise QualityGateError("IMDb qualified universe is empty")
    if missing_basics / ratings_qualified > MAX_MISSING_BASICS_RATIO:
        raise QualityGateError("Missing IMDb Basics ratio exceeds 1%")
    if unmatched / movie_eligible > MAX_UNMATCHED_MAPPING_RATIO:
        raise QualityGateError("Unmatched/ambiguous TMDB mapping ratio exceeds 5%")
    if conflicts / movie_eligible > MAX_CONFLICTING_MAPPING_RATIO:
        raise QualityGateError("Conflicting TMDB mapping ratio exceeds 1%")

    audit_by_id = {str(record["imdb_id"]): record for record in audit_records}
    charts: dict[str, list[dict[str, str]]] = {}
    quality = report.get("quality") or {}
    count_change_exception_charts: list[str] = []
    for slug in CHARTS:
        rows = _read_csv(snapshot_dir / f"{slug}.csv", slug)
        csv_ids = {row["imdb_id"] for row in rows}
        audited_ids = {
            imdb_id for imdb_id, record in audit_by_id.items()
            if slug in (record.get("included_in") or [])
        }
        if csv_ids != audited_ids:
            raise QualityGateError(f"{slug} CSV membership does not match the per-title audit")
        chart_quality = quality.get(slug) or {}
        if len(rows) < MIN_CHART_CANDIDATES or len(rows) > MAX_CHART_CANDIDATES:
            raise QualityGateError(
                f"{slug} candidate count {len(rows)} is outside "
                f"{MIN_CHART_CANDIDATES}..{MAX_CHART_CANDIDATES}"
            )
        if int(chart_quality.get("eligible_candidates", -1)) != len(rows):
            raise QualityGateError(f"{slug} CSV count does not match the quality report")
        if int(chart_quality.get("duplicate_imdb_ids", -1)) != 0:
            raise QualityGateError(f"{slug} reports duplicate IMDb IDs")
        if int(chart_quality.get("duplicate_tmdb_ids", -1)) != 0:
            raise QualityGateError(f"{slug} reports duplicate TMDB IDs")
        warnings = chart_quality.get("warnings") or []
        if "candidate_count_changed_by_more_than_50_percent" in warnings:
            if allow_count_change_for_date != snapshot_date:
                raise QualityGateError(f"{slug} candidate count changed by more than 50%")
            count_change_exception_charts.append(slug)
        sort_keys = [
            (-float(row["imdb_rating"]), -int(row["imdb_votes"]), row["title"].casefold())
            for row in rows
        ]
        if sort_keys != sorted(sort_keys):
            raise QualityGateError(f"{slug} CSV is not sorted by the required IMDb ranking")
        charts[slug] = rows

    horror_ids = {row["imdb_id"] for row in charts["horror"]}
    thriller_ids = {row["imdb_id"] for row in charts["thriller"]}
    if len(horror_ids & thriller_ids) != int(report.get("cross_chart_overlap", -1)):
        raise QualityGateError("Cross-chart overlap count does not match the report")

    return report, charts


def publish_candidates(
    snapshot_dir: Path,
    snapshot_date: str,
    *,
    allow_count_change_for_date: str | None = None,
) -> dict[str, Any]:
    """Publish after strict checks; count-change exceptions require a matching explicit date."""
    try:
        report, charts = validate_candidate_snapshot(
            snapshot_dir,
            snapshot_date,
            allow_count_change_for_date=allow_count_change_for_date,
        )
    except (QualityGateError, KeyError, TypeError, ValueError, AttributeError) as exc:
        return {"status": "blocked", "reason": str(exc), "published": False}

    quality = report.get("quality") or {}
    count_change_exception_charts = [
        slug for slug in CHARTS
        if allow_count_change_for_date == snapshot_date
        and "candidate_count_changed_by_more_than_50_percent"
        in ((quality.get(slug) or {}).get("warnings") or [])
    ]
    counts = {slug: len(rows) for slug, rows in charts.items()}
    imported = theme_chart_service.import_snapshot(
        snapshot_dir, snapshot_date,
        expected_counts={"horror-high": counts["horror"], "thriller-high": counts["thriller"]},
    )
    expected = {"horror-high": counts["horror"], "thriller-high": counts["thriller"]}
    if imported != expected:
        raise RuntimeError(f"Theme chart importer returned unexpected counts: {imported}")

    # Confirm both latest chart heads switched together. The import itself is one
    # SQLite transaction, so a failed write cannot leave a half-updated pair.
    with theme_chart_service._connect() as connection:
        latest = {}
        for slug in ("horror-high", "thriller-high"):
            row = connection.execute(
                "SELECT snapshot_date, member_count FROM theme_chart_snapshots "
                "WHERE chart_slug=? ORDER BY snapshot_date DESC LIMIT 1",
                (slug,),
            ).fetchone()
            latest[slug] = (
                {"snapshot_date": str(row["snapshot_date"]), "count": int(row["member_count"])}
                if row else None
            )
    try:
        for slug, count in expected.items():
            if not latest[slug] or latest[slug]["snapshot_date"] != snapshot_date or latest[slug]["count"] != count:
                raise RuntimeError(f"Post-publish verification failed for {slug}: {latest[slug]}")
    except Exception:
        # Remove only the just-imported date. Older dated snapshots are retained,
        # so the API immediately falls back to the previous published pair.
        with theme_chart_service._LOCK, theme_chart_service._connect() as connection:
            for slug in expected:
                connection.execute(
                    "DELETE FROM theme_chart_items WHERE snapshot_date=? AND chart_slug=?",
                    (snapshot_date, slug),
                )
                connection.execute(
                    "DELETE FROM theme_chart_snapshots WHERE snapshot_date=? AND chart_slug=?",
                    (snapshot_date, slug),
                )
        raise

    return {
        "status": "published",
        "published": True,
        "snapshot_date": snapshot_date,
        "counts": imported,
        "cross_chart_overlap": int(report.get("cross_chart_overlap", 0)),
        "quality_gate": {
            "audit_records": len((snapshot_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()),
            "missing_basics_max_ratio": MAX_MISSING_BASICS_RATIO,
            "unmatched_mapping_max_ratio": MAX_UNMATCHED_MAPPING_RATIO,
            "conflicting_mapping_max_ratio": MAX_CONFLICTING_MAPPING_RATIO,
            "count_change_max_ratio": 0.5,
            "count_change_exception_date": snapshot_date if count_change_exception_charts else None,
            "count_change_exception_charts": count_change_exception_charts,
        },
        "latest_snapshots": latest,
    }
