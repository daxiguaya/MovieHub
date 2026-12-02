"""Build reviewed IMDb horror/thriller chart candidates from TMDB Discover.

This command never writes to MovieHub databases. It uses TMDB Discover for
candidate identities, TMDB external_ids for exact IMDb IDs, IMDb's official
title.basics dataset for title/type/genre metadata, and the private local IMDb
ratings index for ratings/votes. Outputs are private review artifacts.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import gzip
import json
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings

TMDB_API = "https://api.themoviedb.org/3"
TMDB_GENRES = {"horror": 27, "thriller": 53}
BASICS_URL = "https://datasets.imdbws.com/title.basics.tsv.gz"
RATINGS_INDEX_DEFAULT = Path(settings.data_dir) / "db" / "imdb-ratings.sqlite3"
CSV_FIELDS = [
    "imdb_id", "title", "year", "imdb_rating", "imdb_votes", "imdb_genres",
    "titleType", "isAdult", "tmdb_id", "tmdb_title",
    "tmdb_original_title", "tmdb_release_date", "tmdb_genre_ids",
]


def _tmdb_get(path: str, params: dict[str, Any], token: str) -> dict[str, Any]:
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{TMDB_API}{path}?{query}",
        headers={"Authorization": f"Bearer {token}", "accept": "application/json"},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError(f"TMDB returned a non-object for {path}")
            return payload
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                retry_after = exc.headers.get("Retry-After", "5")
                try:
                    delay = max(1, int(retry_after))
                except ValueError:
                    delay = 5
                time.sleep(min(30, delay))
                continue
            raise RuntimeError(f"TMDB request failed ({exc.code}) for {path}") from exc
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"TMDB request exhausted retries for {path}")


def _validate_basics_download(path: Path) -> None:
    """Validate the official TSV schema and the complete gzip stream."""
    with gzip.open(path, "rb") as source:
        header = source.readline().decode("utf-8").rstrip("\r\n").split("\t")
        required = {"tconst", "titleType", "primaryTitle", "startYear", "isAdult", "genres"}
        if not required.issubset(header):
            raise ValueError("Downloaded IMDb title.basics dataset is missing required columns")
        while source.read(4 * 1024 * 1024):
            pass


def _download_basics(cache_path: Path, *, refresh: bool = False) -> Path:
    if not refresh and cache_path.is_file() and cache_path.stat().st_size > 1024:
        return cache_path
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    partial = cache_path.with_suffix(cache_path.suffix + ".part")
    request = urllib.request.Request(BASICS_URL, headers={"User-Agent": "MovieHub personal chart review"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response, partial.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
        if partial.stat().st_size <= 1024:
            raise ValueError("Downloaded IMDb title.basics dataset is unexpectedly small")
        # Validate the schema and full gzip/CRC before replacing a known-good cache.
        _validate_basics_download(partial)
        os.replace(partial, cache_path)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return cache_path


def _discover_candidates(token: str, genre_id: int, max_pages: int, min_tmdb_votes: int) -> dict[int, dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    for page in range(1, max_pages + 1):
        payload = _tmdb_get("/discover/movie", {
            "include_adult": "true",
            "include_video": "false",
            "language": "en-US",
            "page": page,
            "sort_by": "vote_count.desc",
            "vote_count.gte": min_tmdb_votes,
            "with_genres": genre_id,
        }, token)
        results = payload.get("results")
        if not isinstance(results, list):
            raise ValueError("TMDB Discover response is missing results")
        for item in results:
            if not isinstance(item, dict):
                continue
            tmdb_id = item.get("id")
            genres = item.get("genre_ids") or []
            if isinstance(tmdb_id, int) and genre_id in genres:
                found[tmdb_id] = item
        total_pages = int(payload.get("total_pages") or page)
        if page >= min(max_pages, total_pages):
            break
        time.sleep(0.25)
    return found


def _resolve_imdb_ids(token: str, candidates: dict[int, dict[str, Any]]) -> tuple[dict[str, tuple[int, dict[str, Any]]], list[int]]:
    resolved: dict[str, tuple[int, dict[str, Any]]] = {}
    no_external_id: list[int] = []
    for index, (tmdb_id, item) in enumerate(candidates.items(), start=1):
        payload = _tmdb_get(f"/movie/{tmdb_id}/external_ids", {}, token)
        imdb_id = str(payload.get("imdb_id") or "").strip()
        if not imdb_id.startswith("tt") or not imdb_id[2:].isdigit():
            no_external_id.append(tmdb_id)
        elif imdb_id in resolved and resolved[imdb_id][0] != tmdb_id:
            # Keep the conflict visible; the caller will exclude it from both lists.
            resolved[imdb_id] = (-1, {"conflict_tmdb_ids": [resolved[imdb_id][0], tmdb_id]})
        else:
            resolved[imdb_id] = (tmdb_id, item)
        # Keep external-ID lookups deliberately below common provider rate limits.
        time.sleep(0.1)
    return resolved, no_external_id


def _load_basics(path: Path, wanted_ids: set[str]) -> dict[str, dict[str, str]]:
    matches: dict[str, dict[str, str]] = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        required = {"tconst", "titleType", "primaryTitle", "startYear", "isAdult", "genres"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError("IMDb title.basics dataset is missing required columns")
        for row in reader:
            imdb_id = row.get("tconst", "")
            if imdb_id in wanted_ids:
                matches[imdb_id] = row
                if len(matches) == len(wanted_ids):
                    break
    return matches


def _load_ratings(path: Path, imdb_ids: set[str]) -> dict[str, tuple[float, int]]:
    if not path.is_file():
        raise FileNotFoundError(f"IMDb ratings index not found: {path}")
    if not imdb_ids:
        return {}
    found: dict[str, tuple[float, int]] = {}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        ids = sorted(imdb_ids)
        for offset in range(0, len(ids), 800):
            batch = ids[offset:offset + 800]
            placeholders = ",".join("?" for _ in batch)
            for imdb_id, rating, votes in connection.execute(
                f"SELECT imdb_id, rating, vote_count FROM ratings WHERE imdb_id IN ({placeholders})",
                batch,
            ):
                found[imdb_id] = (float(rating), int(votes))
    finally:
        connection.close()
    return found


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            chunk = source.read(4 * 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _read_previous(path: Path | None, filename: str) -> set[str]:
    if not path:
        return set()
    source = path / filename
    if not source.is_file():
        return set()
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        return {row["imdb_id"] for row in csv.DictReader(handle) if row.get("imdb_id")}


def build_candidates(
    output_dir: Path,
    snapshot_date: str,
    *,
    token: str,
    ratings_index: Path = RATINGS_INDEX_DEFAULT,
    basics_path: Path | None = None,
    max_pages: int = 20,
    min_tmdb_votes: int = 1000,
    min_rating: float = 7.0,
    min_imdb_votes: int = 25000,
    previous_dir: Path | None = None,
    refresh_basics: bool = False,
) -> dict[str, Any]:
    if max_pages < 1 or max_pages > 500:
        raise ValueError("max_pages must be between 1 and 500")
    date.fromisoformat(snapshot_date)
    output_dir.mkdir(parents=True, exist_ok=True)
    source_cache = output_dir.parent / ".source-cache"
    basics_path = basics_path or _download_basics(source_cache / "title.basics.tsv.gz", refresh=refresh_basics)

    charts: dict[str, list[dict[str, Any]]] = {}
    quality: dict[str, Any] = {}
    all_candidates: dict[str, tuple[int, dict[str, Any]]] = {}
    missing_external: dict[str, list[int]] = {}
    conflicts: set[str] = set()

    for slug, genre_id in TMDB_GENRES.items():
        candidates = _discover_candidates(token, genre_id, max_pages, min_tmdb_votes)
        resolved, no_external = _resolve_imdb_ids(token, candidates)
        missing_external[slug] = no_external
        for imdb_id, pair in resolved.items():
            if pair[0] < 0:
                conflicts.add(imdb_id)
            elif imdb_id in all_candidates and all_candidates[imdb_id][0] != pair[0]:
                conflicts.add(imdb_id)
            else:
                all_candidates[imdb_id] = pair
        quality[slug] = {
            "tmdb_discover_candidates": len(candidates),
            "resolved_imdb_ids": sum(1 for value in resolved.values() if value[0] > 0),
            "missing_external_ids": len(no_external),
        }

    tmdb_to_imdb: dict[int, list[str]] = {}
    for imdb_id, (tmdb_id, _) in all_candidates.items():
        tmdb_to_imdb.setdefault(tmdb_id, []).append(imdb_id)
    conflicting_tmdb_ids = {
        tmdb_id for tmdb_id, imdb_ids in tmdb_to_imdb.items() if len(imdb_ids) > 1
    }
    conflicts.update(
        imdb_id for tmdb_id in conflicting_tmdb_ids for imdb_id in tmdb_to_imdb[tmdb_id]
    )
    all_candidates = {key: value for key, value in all_candidates.items() if key not in conflicts}
    wanted = set(all_candidates)
    basics = _load_basics(basics_path, wanted)
    ratings = _load_ratings(ratings_index, wanted)

    for slug, genre_id in TMDB_GENRES.items():
        rows: list[dict[str, Any]] = []
        rejected = {"missing_basics": 0, "not_movie": 0, "missing_rating": 0, "below_threshold": 0, "documentary": 0}
        for imdb_id, (tmdb_id, tmdb) in all_candidates.items():
            if genre_id not in (tmdb.get("genre_ids") or []):
                continue
            basic = basics.get(imdb_id)
            if not basic:
                rejected["missing_basics"] += 1
                continue
            if basic.get("titleType") != "movie":
                rejected["not_movie"] += 1
                continue
            rating_data = ratings.get(imdb_id)
            if not rating_data:
                rejected["missing_rating"] += 1
                continue
            rating, votes = rating_data
            if rating < min_rating or votes < min_imdb_votes:
                rejected["below_threshold"] += 1
                continue
            imdb_genres = basic.get("genres") or ""
            tmdb_genres = tmdb.get("genre_ids") or []
            if "Documentary" in imdb_genres.split(",") or 99 in tmdb_genres:
                rejected["documentary"] += 1
                continue
            year = basic.get("startYear") or ""
            rows.append({
                "imdb_id": imdb_id,
                "title": basic.get("primaryTitle") or "",
                "year": year if year.isdigit() else "",
                "imdb_rating": f"{rating:.1f}",
                "imdb_votes": votes,
                "imdb_genres": imdb_genres,
                "titleType": "movie",
                "isAdult": basic.get("isAdult") or "0",
                "tmdb_id": tmdb_id,
                "tmdb_title": tmdb.get("title") or "",
                "tmdb_original_title": tmdb.get("original_title") or "",
                "tmdb_release_date": tmdb.get("release_date") or "",
                "tmdb_genre_ids": json.dumps(sorted(set(tmdb_genres)), separators=(",", ":")),
            })
        rows.sort(key=lambda row: (-float(row["imdb_rating"]), -int(row["imdb_votes"]), row["title"].casefold()))
        charts[slug] = rows
        filename = "horror.csv" if slug == "horror" else "thriller.csv"
        previous_ids = _read_previous(previous_dir, filename)
        current_ids = {row["imdb_id"] for row in rows}
        prior_count = len(previous_ids) if previous_dir else None
        warnings = []
        if len(rows) < 20:
            warnings.append("candidate_count_below_20")
        if len(rows) > 2000:
            warnings.append("candidate_count_above_2000")
        if prior_count and abs(len(rows) - prior_count) / prior_count > 0.5:
            warnings.append("candidate_count_changed_by_more_than_50_percent")
        resolved_count = quality[slug]["resolved_imdb_ids"]
        if quality[slug]["tmdb_discover_candidates"] and resolved_count / quality[slug]["tmdb_discover_candidates"] < 0.4:
            warnings.append("imdb_mapping_coverage_below_40_percent")
        tmdb_ids = [row["tmdb_id"] for row in rows]
        duplicate_tmdb_ids = len(tmdb_ids) - len(set(tmdb_ids))
        quality[slug].update({
            "eligible_candidates": len(rows),
            "rejected": rejected,
            "duplicate_imdb_ids": len(rows) - len(current_ids),
            "duplicate_tmdb_ids": duplicate_tmdb_ids,
            "added_since_previous": len(current_ids - previous_ids) if previous_dir else None,
            "removed_since_previous": len(previous_ids - current_ids) if previous_dir else None,
            "warnings": warnings,
        })

    if not charts["horror"] or not charts["thriller"]:
        raise ValueError(f"At least one generated chart is empty; refusing to publish: {quality}")

    # Publish all review outputs from a staging directory; no database is touched.
    with tempfile.TemporaryDirectory(prefix=".theme-candidates-", dir=output_dir) as temp:
        staging = Path(temp)
        _write_csv(staging / "horror.csv", charts["horror"])
        _write_csv(staging / "thriller.csv", charts["thriller"])
        report = {
            "snapshot_date": snapshot_date,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": {
                "tmdb_discover": "https://developer.themoviedb.org/reference/discover-movie",
                "imdb_basics": BASICS_URL,
                "imdb_basics_cache_bytes": basics_path.stat().st_size,
                "imdb_basics_cache_sha256": _sha256_file(basics_path),
                "imdb_ratings_index": str(ratings_index),
                "imdb_terms": "personal, non-commercial use only; keep all outputs private",
            },
            "rules": {
                "tmdb_genres": TMDB_GENRES,
                "imdb_title_type": "movie",
                "minimum_imdb_rating": min_rating,
                "minimum_imdb_votes": min_imdb_votes,
                "minimum_tmdb_votes_for_discovery": min_tmdb_votes,
                "exclude_documentary": True,
                "match": "exact IMDb ID from TMDB external_ids; no title fuzzy matching",
            },
            "quality": quality,
            "cross_chart_overlap": len({r["imdb_id"] for r in charts["horror"]} & {r["imdb_id"] for r in charts["thriller"]}),
            "conflicting_tmdb_mappings_excluded": len(conflicts),
            "conflicting_tmdb_ids_excluded": len(conflicting_tmdb_ids),
            "artifacts_sha256": {
                "horror.csv": hashlib.sha256((staging / "horror.csv").read_bytes()).hexdigest(),
                "thriller.csv": hashlib.sha256((staging / "thriller.csv").read_bytes()).hexdigest(),
            },
            "approved": False,
        }
        (staging / "review-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        lines = [
            f"# Theme chart candidate diff — {snapshot_date}", "",
            "These files are unapproved candidates. Review both charts and the JSON quality report before import.", "",
        ]
        for slug in ("horror", "thriller"):
            item = quality[slug]
            lines.extend([
                f"## {slug.title()}",
                f"- TMDB candidates: {item['tmdb_discover_candidates']}",
                f"- Eligible: {item['eligible_candidates']}",
                f"- Missing IMDb external ID: {item['missing_external_ids']}",
                f"- Rejected: {json.dumps(item['rejected'], ensure_ascii=False)}",
            ])
            if previous_dir:
                lines.append(f"- Added / removed vs previous: {item['added_since_previous']} / {item['removed_since_previous']}")
            lines.append("")
        lines.extend([
            f"- Cross-chart overlap: {report['cross_chart_overlap']}",
            f"- Conflicting IMDb→TMDB mappings excluded: {report['conflicting_tmdb_mappings_excluded']}",
            f"- Conflicting TMDB IDs excluded: {report['conflicting_tmdb_ids_excluded']}",
            f"- Quality warnings: {json.dumps({k: v['warnings'] for k, v in quality.items()}, ensure_ascii=False)}",
            "- Approval: required; generation never imports or overwrites a live snapshot.",
        ])
        (staging / "DIFF.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        filenames = ("horror.csv", "thriller.csv", "review-report.json", "DIFF.md")
        backups = staging / "backups"
        backups.mkdir()
        existing = {
            filename: output_dir / filename
            for filename in filenames
            if (output_dir / filename).exists()
        }
        for filename, target in existing.items():
            shutil.copy2(target, backups / filename)
        published: list[str] = []
        try:
            for filename in filenames:
                os.replace(staging / filename, output_dir / filename)
                published.append(filename)
        except Exception:
            for filename in reversed(published):
                target = output_dir / filename
                if filename in existing:
                    os.replace(backups / filename, target)
                else:
                    target.unlink(missing_ok=True)
            raise
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-date", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--ratings-index", type=Path, default=RATINGS_INDEX_DEFAULT)
    parser.add_argument("--basics", type=Path, help="Existing official title.basics.tsv.gz; downloaded if omitted")
    parser.add_argument("--max-pages", type=int, default=20, help="TMDB Discover pages per genre (1-500)")
    parser.add_argument("--min-tmdb-votes", type=int, default=1000)
    parser.add_argument("--min-rating", type=float, default=7.0)
    parser.add_argument("--min-imdb-votes", type=int, default=25000)
    parser.add_argument("--previous-dir", type=Path)\n    parser.add_argument("--refresh-basics", action="store_true", help="Refresh the official IMDb title.basics dataset before generating candidates")
    args = parser.parse_args()
    token = settings.tmdb_api_read_token
    if not token:
        parser.error("TMDB_API_READ_TOKEN is required")
    result = build_candidates(
        args.output_dir, args.snapshot_date, token=token,
        ratings_index=args.ratings_index, basics_path=args.basics,
        max_pages=args.max_pages, min_tmdb_votes=args.min_tmdb_votes,
        min_rating=args.min_rating, min_imdb_votes=args.min_imdb_votes,
        previous_dir=args.previous_dir, refresh_basics=args.refresh_basics,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("Candidate files are NOT approved and were NOT imported.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
