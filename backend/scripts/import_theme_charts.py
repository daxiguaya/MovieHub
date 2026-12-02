"""Import a manually approved monthly IMDb horror/thriller CSV pair.

Candidate generation is validation-only. Before import, inspect both CSVs and
review-report.json, set its approved field to true, then pass --approved.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from app.services.theme_chart_service import import_snapshot


def verify_manual_approval(snapshot_dir: Path, snapshot_date: str) -> None:
    report_path = snapshot_dir / "review-report.json"
    if not report_path.is_file():
        raise ValueError("Missing review-report.json; monthly candidates must carry a review report")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("snapshot_date") != snapshot_date:
        raise ValueError("Review report snapshot_date does not match --snapshot-date")
    if report.get("approved") is not True:
        raise ValueError("Candidate report is not manually approved; set approved=true after review")
    hashes = report.get("artifacts_sha256")
    if not isinstance(hashes, dict):
        raise ValueError("Review report is missing CSV artifact checksums")
    for filename in ("horror.csv", "thriller.csv"):
        expected = hashes.get(filename)
        source = snapshot_dir / filename
        if not source.is_file() or not isinstance(expected, str):
            raise ValueError(f"Missing approved artifact or checksum: {filename}")
        actual = hashlib.sha256(source.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"{filename} changed after review; regenerate or re-review the candidates")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", required=True, type=Path)
    parser.add_argument("--snapshot-date", required=True)
    parser.add_argument(
        "--approved",
        action="store_true",
        help="Explicitly confirm that both CSVs and the quality report were reviewed",
    )
    args = parser.parse_args()
    if not args.approved:
        parser.error("monthly theme chart import requires explicit --approved confirmation")
    verify_manual_approval(args.snapshot_dir, args.snapshot_date)
    counts = import_snapshot(args.snapshot_dir, args.snapshot_date)
    print(f"Imported approved snapshot {args.snapshot_date}:")
    for slug, count in sorted(counts.items()):
        print(f"  {slug}: {count}")
    print("No MovieHub movie records or TMDB provider cache entries were modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
