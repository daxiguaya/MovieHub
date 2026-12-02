"""Import a reviewed monthly IMDb horror/thriller CSV snapshot.

Example:
  python -m scripts.import_theme_charts \
    --snapshot-dir /data/discovery/theme-charts/2027-01-01 \
    --snapshot-date 2027-01-01
"""
from __future__ import annotations

import argparse
from pathlib import Path

from app.services.theme_chart_service import import_snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", required=True, type=Path)
    parser.add_argument("--snapshot-date", required=True)
    args = parser.parse_args()
    counts = import_snapshot(args.snapshot_dir, args.snapshot_date)
    print(f"Imported snapshot {args.snapshot_date}:")
    for slug, count in sorted(counts.items()):
        print(f"  {slug}: {count}")
    print("No MovieHub movie records or TMDB provider cache entries were modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
