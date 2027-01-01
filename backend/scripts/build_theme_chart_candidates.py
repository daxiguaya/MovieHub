"""Build private, reviewed Horror/Thriller candidates from IMDb-qualified titles.

IMDb ratings and title.basics define eligibility. TMDB is used only to resolve
an exact IMDb ID to one movie and to classify that movie's genres/metadata.
This command never writes to MovieHub databases or approves/imports snapshots.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.services.theme_chart_rules import CHART_MIN_IMDB_RATING, MIN_IMDB_VOTES

from app.config import settings

TMDB_API = "https://api.themoviedb.org/3"
TMDB_GENRES = {"horror": 27, "thriller": 53}
BASICS_URL = "https://datasets.imdbws.com/title.basics.tsv.gz"
RATINGS_INDEX_DEFAULT = Path(settings.data_dir) / "db" / "imdb-ratings.sqlite3"
MAPPING_CACHE_NAME = "imdb-tmdb-mappings-v2.json"
MAPPING_CACHE_VERSION = 2
MAPPING_CACHE_TTL_DAYS = 45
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
        _validate_basics_download(partial)
        os.replace(partial, cache_path)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return cache_path


def _load_eligible_ratings(
    path: Path, min_rating: float, min_votes: int
) -> dict[str, tuple[float, int]]:
    """Read all IMDb-qualified IDs from the full local ratings index."""
    if not path.is_file():
        raise FileNotFoundError(f"IMDb ratings index not found: {path}")
    found: dict[str, tuple[float, int]] = {}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        for imdb_id, rating, votes in connection.execute(
            "SELECT imdb_id, rating, vote_count FROM ratings "
            "WHERE rating >= ? AND vote_count >= ? ORDER BY imdb_id",
            (min_rating, min_votes),
        ):
            found[str(imdb_id)] = (float(rating), int(votes))
    finally:
        connection.close()
    return found


def _load_basics(path: Path, wanted_ids: set[str]) -> dict[str, dict[str, str]]:
    """Scan official Basics once and retain only IMDb-qualified IDs."""
    matches: dict[str, dict[str, str]] = {}
    if not wanted_ids:
        return matches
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


def _load_mapping_cache(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": MAPPING_CACHE_VERSION, "entries": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != MAPPING_CACHE_VERSION or not isinstance(payload.get("entries"), dict):
            return {"version": MAPPING_CACHE_VERSION, "entries": {}}
        entries = {}
        for imdb_id, entry in payload["entries"].items():
            movie = entry.get("movie") if isinstance(entry, dict) else None
            tmdb_id = entry.get("tmdb_id") if isinstance(entry, dict) else None
            genre_ids = movie.get("genre_ids") if isinstance(movie, dict) else None
            if (
                isinstance(imdb_id, str) and imdb_id.startswith("tt")
                and isinstance(entry, dict)
                and isinstance(tmdb_id, int) and not isinstance(tmdb_id, bool)
                and isinstance(entry.get("cached_at"), str)
                and isinstance(movie, dict) and movie.get("id") == tmdb_id
                and isinstance(genre_ids, list)
                and all(isinstance(genre_id, int) and not isinstance(genre_id, bool) for genre_id in genre_ids)
            ):
                entries[imdb_id] = entry
        return {"version": MAPPING_CACHE_VERSION, "entries": entries}
    except (OSError, ValueError, TypeError):
        # A damaged cache is disposable; source qualification and exact matching
        # are repeated rather than trusting a partial cache.
        return {"version": MAPPING_CACHE_VERSION, "entries": {}}


def _save_mapping_cache(path: Path, entries: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"version": MAPPING_CACHE_VERSION, "entries": entries}, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _fresh_cache_entry(entry: dict[str, Any], now: datetime) -> bool:
    try:
        cached_at = datetime.fromisoformat(entry["cached_at"])
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=timezone.utc)
        age = now - cached_at
        return timedelta(0) <= age <= timedelta(days=MAPPING_CACHE_TTL_DAYS)
    except (KeyError, TypeError, ValueError):
        return False


def _resolve_imdb_id(
    token: str, imdb_id: str
) -> tuple[int, dict[str, Any]] | None:
    """Resolve an IMDb ID only when TMDB returns exactly one movie result."""
    payload = _tmdb_get(f"/find/{urllib.parse.quote(imdb_id)}", {"external_source": "imdb_id"}, token)
    results = payload.get("movie_results")
    if not isinstance(results, list):
        raise ValueError(f"TMDB Find response for {imdb_id} is missing movie_results")
    if len(results) != 1:
        return None
    movie = results[0]
    tmdb_id = movie.get("id") if isinstance(movie, dict) else None
    genre_ids = movie.get("genre_ids") if isinstance(movie, dict) else None
    if (
        not isinstance(tmdb_id, int)
        or not isinstance(genre_ids, list)
        or not all(isinstance(value, int) and not isinstance(value, bool) for value in genre_ids)
    ):
        raise ValueError(f"TMDB Find returned an invalid unique movie result for {imdb_id}")
    # Persist only fields needed for classification/display metadata. In
    # particular, do not cache overview text or unrelated provider fields.
    compact_movie = {
        "id": tmdb_id,
        "genre_ids": sorted(set(genre_ids)),
        "title": str(movie.get("title") or ""),
        "original_title": str(movie.get("original_title") or ""),
        "release_date": str(movie.get("release_date") or ""),
    }
    return tmdb_id, compact_movie


def _resolve_all(
    token: str,
    imdb_ids: set[str],
    cache_path: Path,
    *,
    now: datetime | None = None,
) -> tuple[dict[str, tuple[int, dict[str, Any]]], dict[str, int]]:
    """Use a bounded cache; expired/missing entries are re-resolved by exact IMDb ID."""
    current = now or datetime.now(timezone.utc)
    cache = _load_mapping_cache(cache_path)
    entries = cache["entries"]
    resolved: dict[str, tuple[int, dict[str, Any]]] = {}
    stats = {"cache_hits": 0, "resolved_via_find": 0, "unmatched_or_ambiguous": 0}
    changed = False
    processed_since_checkpoint = 0

    for imdb_id in sorted(imdb_ids):
        processed_since_checkpoint += 1
        entry = entries.get(imdb_id)
        if entry and _fresh_cache_entry(entry, current):
            stats["cache_hits"] += 1
            resolved[imdb_id] = (entry["tmdb_id"], entry["movie"])
            if changed and processed_since_checkpoint >= 100:
                _save_mapping_cache(cache_path, entries)
                changed = False
                processed_since_checkpoint = 0
            continue

        match = _resolve_imdb_id(token, imdb_id)
        stats["resolved_via_find"] += 1
        if match is None:
            entries.pop(imdb_id, None)
            stats["unmatched_or_ambiguous"] += 1
        else:
            tmdb_id, movie = match
            entries[imdb_id] = {
                "tmdb_id": tmdb_id,
                "cached_at": current.isoformat(),
                "movie": movie,
            }
            resolved[imdb_id] = (tmdb_id, movie)
        changed = True
        time.sleep(0.1)

        # Persist progress periodically so a later API/network failure does not
        # discard the entire month's completed exact-ID lookup work.
        if changed and processed_since_checkpoint >= 100:
            _save_mapping_cache(cache_path, entries)
            changed = False
            processed_since_checkpoint = 0

    # Remove IDs that no longer meet IMDb's current ratings threshold.
    for stale_id in set(entries) - imdb_ids:
        entries.pop(stale_id, None)
        changed = True
    if changed:
        _save_mapping_cache(cache_path, entries)
    return resolved, stats



def refresh_mapping_cache_batch(token: str, ratings_index: Path, cache_path: Path, *, min_rating: float = min(CHART_MIN_IMDB_RATING.values()), min_votes: int = MIN_IMDB_VOTES, batch_size: int = 100, now: datetime | None = None) -> dict[str, int]:
    """Refresh the oldest cached mappings in a bounded daily batch."""
    if batch_size < 1:
        raise ValueError("mapping cache refresh batch_size must be positive")
    current = now or datetime.now(timezone.utc)
    qualified_ids = set(_load_eligible_ratings(ratings_index, min_rating, min_votes))
    entries = _load_mapping_cache(cache_path)["entries"]
    removed = 0
    for imdb_id in set(entries) - qualified_ids:
        entries.pop(imdb_id, None)
        removed += 1
    if removed:
        _save_mapping_cache(cache_path, entries)

    def oldest_first(imdb_id: str) -> tuple[datetime, str]:
        try:
            cached_at = datetime.fromisoformat(entries[imdb_id]["cached_at"])
            if cached_at.tzinfo is None:
                cached_at = cached_at.replace(tzinfo=timezone.utc)
            return cached_at.astimezone(timezone.utc), imdb_id
        except (KeyError, TypeError, ValueError):
            return datetime.min.replace(tzinfo=timezone.utc), imdb_id

    selected = sorted((imdb_id for imdb_id in entries if imdb_id in qualified_ids), key=oldest_first)[:batch_size]
    stats = {"cache_entries_before": len(entries) + removed, "removed_no_longer_eligible": removed, "selected": len(selected), "refreshed": 0, "unmatched_or_ambiguous": 0, "cache_entries_after": len(entries)}
    changed = False
    try:
        for index, imdb_id in enumerate(selected, start=1):
            match = _resolve_imdb_id(token, imdb_id)
            if match is None:
                entries.pop(imdb_id, None)
                stats["unmatched_or_ambiguous"] += 1
            else:
                tmdb_id, movie = match
                entries[imdb_id] = {"tmdb_id": tmdb_id, "cached_at": current.isoformat(), "movie": movie}
                stats["refreshed"] += 1
            changed = True
            if index % 25 == 0:
                _save_mapping_cache(cache_path, entries)
                changed = False
            time.sleep(0.3)
    except Exception:
        if changed:
            _save_mapping_cache(cache_path, entries)
        raise
    if changed:
        _save_mapping_cache(cache_path, entries)
    stats["cache_entries_after"] = len(entries)
    stats["remaining_eligible_cached"] = sum(1 for imdb_id in entries if imdb_id in qualified_ids)
    return stats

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
        raise FileNotFoundError(f"Previous published chart baseline is missing: {source}")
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
    previous_dir: Path | None = None,
    previous_ids: dict[str, set[str]] | None = None,
    refresh_basics: bool = False,
) -> dict[str, Any]:
    # Legacy Discover options remain accepted for mounted-config/CLI compatibility,
    # but are intentionally not used to filter the IMDb-first candidate universe.
    if max_pages < 1 or max_pages > 500 or min_tmdb_votes < 0:
        raise ValueError("legacy TMDB discovery options are out of range")
    date.fromisoformat(snapshot_date)
    if previous_ids is not None:
        if set(previous_ids) != set(TMDB_GENRES):
            raise ValueError(
                "previous_ids must contain exactly the horror and thriller chart sets"
            )
        previous_ids = {
            slug: set(ids) for slug, ids in previous_ids.items()
        }
    output_dir.mkdir(parents=True, exist_ok=True)
    source_cache = output_dir.parent / ".source-cache"
    basics_path = basics_path or _download_basics(source_cache / "title.basics.tsv.gz", refresh=refresh_basics)

    ratings = _load_eligible_ratings(ratings_index, min(CHART_MIN_IMDB_RATING.values()), MIN_IMDB_VOTES)
    basics = _load_basics(basics_path, set(ratings))
    eligible_ids = {
        imdb_id for imdb_id, basic in basics.items()
        if basic.get("titleType") == "movie"
        and "Documentary" not in (basic.get("genres") or "").split(",")
    }
    missing_basics = len(set(ratings) - set(basics))
    not_movie = sum(1 for row in basics.values() if row.get("titleType") != "movie")
    imdb_documentary = sum(
        1 for row in basics.values()
        if row.get("titleType") == "movie" and "Documentary" in (row.get("genres") or "").split(",")
    )

    mapping_cache_path = source_cache / MAPPING_CACHE_NAME
    resolved, mapping_stats = _resolve_all(token, eligible_ids, mapping_cache_path)
    tmdb_to_imdb: dict[int, list[str]] = {}
    for imdb_id, (tmdb_id, _) in resolved.items():
        tmdb_to_imdb.setdefault(tmdb_id, []).append(imdb_id)
    conflicting_tmdb_ids = {
        tmdb_id for tmdb_id, ids in tmdb_to_imdb.items() if len(ids) > 1
    }
    conflicts = {
        imdb_id for tmdb_id in conflicting_tmdb_ids for imdb_id in tmdb_to_imdb[tmdb_id]
    }

    # Keep a private, one-record-per-IMDb-ID audit trail for every ratings-qualified
    # title, including records excluded before chart classification.
    audit_rows: list[dict[str, Any]] = []
    for imdb_id in sorted(ratings):
        rating, votes = ratings[imdb_id]
        basic = basics.get(imdb_id)
        audit = {
            "imdb_id": imdb_id,
            "imdb_rating": rating,
            "imdb_votes": votes,
            "title": (basic or {}).get("primaryTitle", ""),
            "year": (basic or {}).get("startYear", ""),
            "titleType": (basic or {}).get("titleType", ""),
            "imdb_genres": (basic or {}).get("genres", ""),
            "isAdult": (basic or {}).get("isAdult", ""),
            "tmdb_id": None,
            "tmdb_genre_ids": [],
            "included_in": [],
        }
        if basic is None:
            audit["decision"] = "missing_basics"
        elif basic.get("titleType") != "movie":
            audit["decision"] = "not_movie"
        elif "Documentary" in (basic.get("genres") or "").split(","):
            audit["decision"] = "imdb_documentary"
        elif imdb_id not in resolved:
            audit["decision"] = "tmdb_unmatched_or_ambiguous"
        elif imdb_id in conflicts:
            audit["decision"] = "conflicting_tmdb_mapping"
            audit["tmdb_id"] = resolved[imdb_id][0]
            audit["tmdb_genre_ids"] = (resolved[imdb_id][1].get("genre_ids") or [])
        else:
            tmdb_id, tmdb = resolved[imdb_id]
            genre_ids = sorted(set(tmdb.get("genre_ids") or []))
            audit["tmdb_id"] = tmdb_id
            audit["tmdb_genre_ids"] = genre_ids
            if 99 in genre_ids:
                audit["decision"] = "tmdb_documentary"
            else:
                if 27 in genre_ids and rating >= CHART_MIN_IMDB_RATING["horror"]:
                    audit["included_in"].append("horror")
                if 53 in genre_ids and rating >= CHART_MIN_IMDB_RATING["thriller"]:
                    audit["included_in"].append("thriller")
                if audit["included_in"]:
                    audit["decision"] = "included"
                elif any(genre_id in genre_ids for genre_id in TMDB_GENRES.values()):
                    audit["decision"] = "below_chart_rating_threshold"
                else:
                    audit["decision"] = "not_in_target_genre"
        audit_rows.append(audit)

    audit_reason_counts: dict[str, int] = {}
    for audit in audit_rows:
        reason = str(audit["decision"])
        audit_reason_counts[reason] = audit_reason_counts.get(reason, 0) + 1

    charts: dict[str, list[dict[str, Any]]] = {}
    quality: dict[str, Any] = {}
    for slug, genre_id in TMDB_GENRES.items():
        rows: list[dict[str, Any]] = []
        # Keep global eligibility/mapping exclusions out of per-chart counts:
        # repeating them under both charts makes the report look double-counted.
        rejected = {
            "below_rating": 0,
            "tmdb_documentary": 0,
            "not_in_tmdb_genre": 0,
        }
        for imdb_id, (tmdb_id, tmdb) in resolved.items():
            if imdb_id in conflicts:
                continue
            genre_ids = tmdb.get("genre_ids") or []
            if 99 in genre_ids:
                rejected["tmdb_documentary"] += 1
                continue
            if genre_id not in genre_ids:
                rejected["not_in_tmdb_genre"] += 1
                continue
            rating, votes = ratings[imdb_id]
            if rating < CHART_MIN_IMDB_RATING[slug]:
                rejected["below_rating"] += 1
                continue
            basic = basics[imdb_id]
            year = basic.get("startYear") or ""
            rows.append({
                "imdb_id": imdb_id,
                "title": basic.get("primaryTitle") or "",
                "year": year if year.isdigit() else "",
                "imdb_rating": f"{rating:.1f}",
                "imdb_votes": votes,
                "imdb_genres": basic.get("genres") or "",
                "titleType": "movie",
                "isAdult": basic.get("isAdult") or "0",
                "tmdb_id": tmdb_id,
                "tmdb_title": tmdb.get("title") or "",
                "tmdb_original_title": tmdb.get("original_title") or "",
                "tmdb_release_date": tmdb.get("release_date") or "",
                "tmdb_genre_ids": json.dumps(sorted(set(genre_ids)), separators=(",", ":")),
            })
        rows.sort(key=lambda row: (-float(row["imdb_rating"]), -int(row["imdb_votes"]), row["title"].casefold()))
        charts[slug] = rows
        filename = "horror.csv" if slug == "horror" else "thriller.csv"
        chart_previous_ids = (
            previous_ids[slug]
            if previous_ids is not None
            else _read_previous(previous_dir, filename)
        )
        has_previous = previous_ids is not None or previous_dir is not None
        current_ids = {row["imdb_id"] for row in rows}
        prior_count = len(chart_previous_ids) if has_previous else None
        warnings = []
        if len(rows) < 20:
            warnings.append("candidate_count_below_20")
        if len(rows) > 2000:
            warnings.append("candidate_count_above_2000")
        if prior_count is not None and prior_count > 0 and abs(len(rows) - prior_count) / prior_count > 0.5:
            warnings.append("candidate_count_changed_by_more_than_50_percent")
        tmdb_ids = [row["tmdb_id"] for row in rows]
        quality[slug] = {
            "imdb_rating_qualified": len(ratings),
            "imdb_basics_movie_non_documentary": len(eligible_ids),
            "tmdb_mapping_cache_hits": mapping_stats["cache_hits"],
            "tmdb_find_requests": mapping_stats["resolved_via_find"],
            "eligible_candidates": len(rows),
            "rejected": rejected,
            "duplicate_imdb_ids": len(rows) - len(current_ids),
            "duplicate_tmdb_ids": len(tmdb_ids) - len(set(tmdb_ids)),
            "added_since_previous": len(current_ids - chart_previous_ids) if has_previous else None,
            "removed_since_previous": len(chart_previous_ids - current_ids) if has_previous else None,
            "warnings": warnings,
        }

    if not charts["horror"] or not charts["thriller"]:
        raise ValueError(f"At least one generated chart is empty; refusing to publish: {quality}")

    with tempfile.TemporaryDirectory(prefix=".theme-candidates-", dir=output_dir) as temp:
        staging = Path(temp)
        _write_csv(staging / "horror.csv", charts["horror"])
        _write_csv(staging / "thriller.csv", charts["thriller"])
        with (staging / "audit.jsonl").open("w", encoding="utf-8", newline="") as audit_file:
            for audit in audit_rows:
                audit_file.write(json.dumps(audit, ensure_ascii=False, sort_keys=True) + "\n")
        report = {
            "snapshot_date": snapshot_date,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": {
                "imdb_basics": BASICS_URL,
                "imdb_basics_cache_bytes": basics_path.stat().st_size,
                "imdb_basics_cache_sha256": _sha256_file(basics_path),
                "imdb_ratings_index": str(ratings_index),
                "tmdb_mapping_cache": str(mapping_cache_path),
                "tmdb_mapping_cache_ttl_days": MAPPING_CACHE_TTL_DAYS,
                "imdb_terms": "personal, non-commercial use only; keep all outputs private",
            },
            "rules": {
                "tmdb_genres": TMDB_GENRES,
                "imdb_title_type": "movie",
                "minimum_imdb_rating_by_chart": CHART_MIN_IMDB_RATING,
                "minimum_imdb_votes": MIN_IMDB_VOTES,
                "exclude_documentary": "IMDb genres contains Documentary OR TMDB genre ID 99",
                "adult_titles": "retained and marked using IMDb isAdult",
                "match": "IMDb ID exact match through TMDB /find; exactly one movie result required",
                "ranking": ["IMDb rating descending", "IMDb votes descending", "IMDb title ascending"],
            },
            "eligibility_audit": {
                "imdb_rating_qualified": len(ratings),
                "missing_basics": missing_basics,
                "not_movie": not_movie,
                "imdb_documentary": imdb_documentary,
                "imdb_movie_non_documentary": len(eligible_ids),
                "missing_or_ambiguous_tmdb_match": mapping_stats["unmatched_or_ambiguous"],
                "conflicting_tmdb_mapping": len(conflicts),
            },
            "quality": quality,
            "mapping_cache": mapping_stats,
            "audit": {
                "filename": "audit.jsonl",
                "records": len(audit_rows),
                "reason_counts": audit_reason_counts,
                "privacy": "private IMDb-derived data; never commit or publish publicly",
            },
            "cross_chart_overlap": len({r["imdb_id"] for r in charts["horror"]} & {r["imdb_id"] for r in charts["thriller"]}),
            "conflicting_tmdb_mappings_excluded": len(conflicts),
            "conflicting_tmdb_ids_excluded": len(conflicting_tmdb_ids),
            "artifacts_sha256": {
                "horror.csv": hashlib.sha256((staging / "horror.csv").read_bytes()).hexdigest(),
                "thriller.csv": hashlib.sha256((staging / "thriller.csv").read_bytes()).hexdigest(),
                "audit.jsonl": hashlib.sha256((staging / "audit.jsonl").read_bytes()).hexdigest(),
            },
            "approved": False,
        }
        (staging / "review-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        lines = [
            f"# Theme chart candidate diff — {snapshot_date}", "",
            "These files are unapproved candidates. Review both charts and the JSON quality report before import.", "",
            f"- IMDb rating-qualified titles: {len(ratings)}",
            f"- IMDb movie/non-documentary titles: {len(eligible_ids)}",
            f"- TMDB mapping cache hits / Find requests: {mapping_stats['cache_hits']} / {mapping_stats['resolved_via_find']}",
            f"- Ambiguous or unmatched IMDb IDs: {mapping_stats['unmatched_or_ambiguous']}",
            f"- Conflicting mappings excluded: {len(conflicts)}",
            "",
        ]
        for slug in ("horror", "thriller"):
            item = quality[slug]
            lines.extend([
                f"## {slug.title()}",
                f"- Eligible: {item['eligible_candidates']}",
                f"- Rejected: {json.dumps(item['rejected'], ensure_ascii=False)}",
            ])
            if previous_ids is not None or previous_dir:
                lines.append(f"- Added / removed vs previous: {item['added_since_previous']} / {item['removed_since_previous']}")
            lines.append("")
        lines.extend([
            f"- Cross-chart overlap: {report['cross_chart_overlap']}",
            f"- Conflicting TMDB IDs excluded: {report['conflicting_tmdb_ids_excluded']}",
            f"- Quality warnings: {json.dumps({k: v['warnings'] for k, v in quality.items()}, ensure_ascii=False)}",
            f"- Per-title audit records: {len(audit_rows)} (audit.jsonl)",
            "- Approval: required by the legacy manual importer; generation never imports or overwrites a live snapshot.",
        ])
        (staging / "DIFF.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        filenames = ("horror.csv", "thriller.csv", "audit.jsonl", "review-report.json", "DIFF.md")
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
    parser.add_argument("--max-pages", type=int, default=20, help="Deprecated; retained for compatibility")
    parser.add_argument("--min-tmdb-votes", type=int, default=1000, help="Deprecated; retained for compatibility")
    parser.add_argument("--previous-dir", type=Path)
    parser.add_argument("--refresh-basics", action="store_true", help="Refresh the official IMDb title.basics dataset before generating candidates")
    args = parser.parse_args()
    token = settings.tmdb_api_read_token
    if not token:
        parser.error("TMDB_API_READ_TOKEN is required")
    result = build_candidates(
        args.output_dir, args.snapshot_date, token=token,
        ratings_index=args.ratings_index, basics_path=args.basics,
        max_pages=args.max_pages, min_tmdb_votes=args.min_tmdb_votes,

        previous_dir=args.previous_dir, refresh_basics=args.refresh_basics,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("Candidate files are NOT approved and were NOT imported.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
