"""Persistent, isolated IMDb-ranked horror and thriller chart snapshots.

The chart membership is imported from the reviewed CSV snapshots. The movie
catalogue and provider-response cache are deliberately not modified.
"""
from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import settings
from app.database import get_db_path
from app.services.imdb_rating_index import lookup_ratings
from app.services.theme_chart_rules import CHART_MIN_IMDB_RATING, MIN_IMDB_VOTES

LOG = logging.getLogger("moviehub.theme_charts")

CHARTS = {
    "horror-high": {"title": "恐怖片高分榜", "genre_id": 27, "filename": "horror.csv"},
    "thriller-high": {"title": "惊悚片高分榜", "genre_id": 53, "filename": "thriller.csv"},
}
INITIAL_SNAPSHOT_DATE = "2026-12-02"
RULES_VERSION = "imdb-tmdb-audit-v2"
IMDB_ID_RE = re.compile(r"tt[0-9]{7,12}")
_LOCK = threading.RLock()


def _database_path() -> Path:
    # Keep this database beside movies.db and imdb-ratings.sqlite3, but separate.
    return Path(get_db_path()).with_name("theme-charts.sqlite3")


def _initial_snapshot_dir() -> Path:
    return (
        Path(settings.data_dir)
        / "discovery"
        / "theme-charts"
        / INITIAL_SNAPSHOT_DATE
    )


def _connect() -> sqlite3.Connection:
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=10000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _parse_genre_ids(value: str) -> list[int]:
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        parsed = re.findall(r"\d+", value or "")
    if not isinstance(parsed, list):
        parsed = [parsed]
    return sorted({int(item) for item in parsed if str(item).isdigit()})


def _as_bool(value: str) -> int:
    return 1 if str(value).strip().lower() in {"1", "true", "yes"} else 0


def _has_documentary_genre(value: str) -> bool:
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        parsed = re.split(r"[,;|]", value or "")
    if not isinstance(parsed, list):
        parsed = [parsed]
    return any(str(item).strip().casefold() == "documentary" for item in parsed)


def _init_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS theme_chart_snapshots (
            snapshot_date TEXT NOT NULL,
            chart_slug TEXT NOT NULL,
            member_count INTEGER NOT NULL,
            rules_version TEXT NOT NULL,
            imported_at INTEGER NOT NULL,
            PRIMARY KEY (snapshot_date, chart_slug)
        );
        CREATE TABLE IF NOT EXISTS theme_chart_items (
            snapshot_date TEXT NOT NULL,
            chart_slug TEXT NOT NULL,
            imdb_id TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            imdb_title TEXT NOT NULL,
            tmdb_title TEXT,
            tmdb_original_title TEXT,
            year INTEGER,
            tmdb_release_date TEXT,
            imdb_rating_snapshot REAL NOT NULL,
            imdb_votes_snapshot INTEGER NOT NULL,
            imdb_genres TEXT NOT NULL,
            title_type TEXT NOT NULL,
            is_adult INTEGER NOT NULL DEFAULT 0,
            tmdb_genre_ids TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, chart_slug, imdb_id),
            FOREIGN KEY (snapshot_date, chart_slug)
                REFERENCES theme_chart_snapshots(snapshot_date, chart_slug)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_theme_chart_items_snapshot
            ON theme_chart_items(snapshot_date, chart_slug, year);
        CREATE TABLE IF NOT EXISTS theme_chart_movie_details (
            tmdb_id INTEGER NOT NULL,
            language TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            fetched_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            purge_at INTEGER NOT NULL,
            PRIMARY KEY (tmdb_id, language)
        );
        CREATE INDEX IF NOT EXISTS ix_theme_chart_movie_details_purge
            ON theme_chart_movie_details(purge_at);
        """
    )


def _validate_row(row: dict[str, str], slug: str) -> dict[str, Any]:
    imdb_id = (row.get("imdb_id") or "").strip()
    if not IMDB_ID_RE.fullmatch(imdb_id):
        raise ValueError(f"Invalid IMDb ID in {slug}: {imdb_id!r}")
    if (row.get("titleType") or "").strip() != "movie":
        raise ValueError(f"Non-movie title in {slug}: {imdb_id}")
    rating = float(row["imdb_rating"])
    votes = int(row["imdb_votes"])
    if rating < CHART_MIN_IMDB_RATING[slug.split("-", 1)[0]] or votes < MIN_IMDB_VOTES:
        raise ValueError(f"IMDb threshold failed in {slug}: {imdb_id}")
    genre_ids = _parse_genre_ids(row.get("tmdb_genre_ids", ""))
    required_genre = CHARTS[slug]["genre_id"]
    if required_genre not in genre_ids:
        raise ValueError(f"TMDB genre {required_genre} missing for {imdb_id}")
    if 99 in genre_ids or _has_documentary_genre(row.get("imdb_genres", "")):
        raise ValueError(f"Documentary title rejected: {imdb_id}")
    tmdb_id = int(row["tmdb_id"])
    if tmdb_id <= 0:
        raise ValueError(f"Invalid TMDB ID for {imdb_id}")
    year_value = (row.get("year") or "").strip()
    year = int(year_value) if year_value.isdigit() else None
    return {
        "imdb_id": imdb_id,
        "tmdb_id": tmdb_id,
        "imdb_title": (row.get("title") or "").strip()[:256],
        "tmdb_title": (row.get("tmdb_title") or "").strip()[:256] or None,
        "tmdb_original_title": (row.get("tmdb_original_title") or "").strip()[:256] or None,
        "year": year,
        "tmdb_release_date": (row.get("tmdb_release_date") or "").strip() or None,
        "imdb_rating_snapshot": rating,
        "imdb_votes_snapshot": votes,
        "imdb_genres": (row.get("imdb_genres") or "")[:512],
        "title_type": "movie",
        "is_adult": _as_bool(row.get("isAdult", "")),
        "tmdb_genre_ids": json.dumps(genre_ids, separators=(",", ":")),
    }


def import_snapshot(snapshot_dir: Path, snapshot_date: str, *, expected_counts: dict[str, int] | None = None) -> dict[str, int]:
    """Validate and atomically import one reviewed monthly pair of CSV files."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", snapshot_date):
        raise ValueError("snapshot_date must use YYYY-MM-DD")
    prepared: dict[str, list[dict[str, Any]]] = {}
    for slug, definition in CHARTS.items():
        source = snapshot_dir / definition["filename"]
        if not source.is_file():
            raise FileNotFoundError(f"Missing chart source: {source}")
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {
                "imdb_id", "title", "year", "imdb_rating", "imdb_votes",
                "imdb_genres", "titleType", "isAdult", "tmdb_id",
                "tmdb_title", "tmdb_original_title", "tmdb_release_date",
                "tmdb_genre_ids",
            }
            missing = required - set(reader.fieldnames or [])
            if missing:
                raise ValueError(f"{source.name} missing columns: {sorted(missing)}")
            rows = [_validate_row(row, slug) for row in reader]
        ids = [row["imdb_id"] for row in rows]
        if not rows or len(ids) != len(set(ids)):
            raise ValueError(f"{source.name} is empty or contains duplicate IMDb IDs")
        if expected_counts and slug in expected_counts and len(rows) != expected_counts[slug]:
            raise ValueError(
                f"{source.name} expected {expected_counts[slug]} rows, found {len(rows)}"
            )
        prepared[slug] = rows

    now = int(time.time())
    with _LOCK, _connect() as connection:
        _init_schema(connection)
        for slug, rows in prepared.items():
            connection.execute(
                "DELETE FROM theme_chart_items WHERE snapshot_date=? AND chart_slug=?",
                (snapshot_date, slug),
            )
            connection.execute(
                "INSERT OR REPLACE INTO theme_chart_snapshots "
                "(snapshot_date, chart_slug, member_count, rules_version, imported_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (snapshot_date, slug, len(rows), RULES_VERSION, now),
            )
            connection.executemany(
                """
                INSERT INTO theme_chart_items (
                    snapshot_date, chart_slug, imdb_id, tmdb_id, imdb_title,
                    tmdb_title, tmdb_original_title, year, tmdb_release_date,
                    imdb_rating_snapshot, imdb_votes_snapshot, imdb_genres,
                    title_type, is_adult, tmdb_genre_ids
                ) VALUES (
                    :snapshot_date, :chart_slug, :imdb_id, :tmdb_id, :imdb_title,
                    :tmdb_title, :tmdb_original_title, :year, :tmdb_release_date,
                    :imdb_rating_snapshot, :imdb_votes_snapshot, :imdb_genres,
                    :title_type, :is_adult, :tmdb_genre_ids
                )
                """,
                [
                    {"snapshot_date": snapshot_date, "chart_slug": slug, **row}
                    for row in rows
                ],
            )

        # A newly imported monthly snapshot is the refresh boundary for its
        # members' provider metadata. Keep unrelated/current cross-chart
        # members, but force imported members to be re-enriched on demand.
        connection.execute(
            """DELETE FROM theme_chart_movie_details
               WHERE tmdb_id IN (
                   SELECT tmdb_id FROM theme_chart_items
                   WHERE snapshot_date=? AND chart_slug IN (?, ?)
               )
               OR NOT EXISTS (
                   SELECT 1
                   FROM theme_chart_items AS item
                   JOIN (
                       SELECT chart_slug, MAX(snapshot_date) AS snapshot_date
                       FROM theme_chart_snapshots GROUP BY chart_slug
                   ) AS latest
                     ON latest.chart_slug=item.chart_slug
                    AND latest.snapshot_date=item.snapshot_date
                   WHERE item.tmdb_id=theme_chart_movie_details.tmdb_id
               )""",
            (snapshot_date, *CHARTS.keys()),
        )
    return {slug: len(rows) for slug, rows in prepared.items()}




def get_latest_snapshot_members() -> dict[str, Any]:
    """Return the latest complete published chart pair from the authoritative DB.

    This deliberately opens SQLite read-only and never initializes or repairs the
    database: an absent, partial, or inconsistent publication must stop candidate
    generation rather than silently falling back to an old CSV baseline.
    """
    path = _database_path()
    if not path.is_file():
        raise FileNotFoundError(f"Theme chart database not found: {path}")

    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    )
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required_tables = {"theme_chart_snapshots", "theme_chart_items"}
        if not required_tables.issubset(tables):
            raise RuntimeError(
                "Theme chart database is missing required snapshot tables"
            )

        snapshots: dict[str, tuple[str, int]] = {}
        for slug in CHARTS:
            snapshot = connection.execute(
                """SELECT snapshot_date, member_count
                   FROM theme_chart_snapshots
                   WHERE chart_slug=?
                   ORDER BY snapshot_date DESC LIMIT 1""",
                (slug,),
            ).fetchone()
            if snapshot is None:
                raise RuntimeError(f"No published theme chart snapshot for {slug}")
            snapshots[slug.split("-", 1)[0]] = (
                str(snapshot["snapshot_date"]),
                int(snapshot["member_count"]),
            )

        dates = {snapshot_date for snapshot_date, _ in snapshots.values()}
        if len(dates) != 1:
            raise RuntimeError(
                "Published Horror/Thriller snapshots are not a matched pair: "
                + ", ".join(
                    f"{slug}={snapshot_date}"
                    for slug, (snapshot_date, _) in snapshots.items()
                )
            )

        members: dict[str, set[str]] = {}
        for slug in CHARTS:
            key = slug.split("-", 1)[0]
            snapshot_date, declared_count = snapshots[key]
            ids = {
                str(row["imdb_id"])
                for row in connection.execute(
                    """SELECT imdb_id FROM theme_chart_items
                       WHERE snapshot_date=? AND chart_slug=?""",
                    (snapshot_date, slug),
                )
            }
            if declared_count < 1 or len(ids) != declared_count:
                raise RuntimeError(
                    f"Published theme chart is inconsistent for {slug}: "
                    f"declared={declared_count}, actual={len(ids)}"
                )
            members[key] = ids

        snapshot_date = next(iter(dates))
        return {
            "snapshot_date": snapshot_date,
            "counts": {
                slug: count for slug, (_, count) in snapshots.items()
            },
            "members": members,
        }
    finally:
        connection.close()


def ensure_initialized() -> None:
    with _LOCK:
        with _connect() as connection:
            _init_schema(connection)
            existing = connection.execute(
                "SELECT COUNT(*) FROM theme_chart_snapshots"
            ).fetchone()[0]
        if existing:
            return
        counts = import_snapshot(
            _initial_snapshot_dir(),
            INITIAL_SNAPSHOT_DATE,
            expected_counts={"horror-high": 188, "thriller-high": 696},
        )
        LOG.info("Imported initial IMDb theme charts: %s", counts)




DETAIL_FRESH_TTL = 30 * 24 * 60 * 60
DETAIL_MAX_AGE = 180 * 24 * 60 * 60
DETAIL_MAX_BYTES = 1024 * 1024


def get_movie_detail(tmdb_id: int, language: str = "zh-CN") -> dict[str, Any] | None:
    """Return persisted detail for a current theme-chart member.

    Details are fresh for 30 days and retained for at most 180 days so a
    temporary TMDB outage can use a bounded stale copy.
    """
    if not isinstance(tmdb_id, int) or tmdb_id < 1:
        return None
    now = int(time.time())
    with _LOCK, _connect() as connection:
        _init_schema(connection)
        member = connection.execute(
            """SELECT 1
               FROM theme_chart_items AS item
               JOIN (
                   SELECT chart_slug, MAX(snapshot_date) AS snapshot_date
                   FROM theme_chart_snapshots GROUP BY chart_slug
               ) AS latest
                 ON latest.chart_slug=item.chart_slug
                AND latest.snapshot_date=item.snapshot_date
               WHERE item.tmdb_id=? LIMIT 1""",
            (tmdb_id,),
        ).fetchone()
        if member is None:
            return None
        row = connection.execute(
            """SELECT payload_json, fetched_at, expires_at, purge_at
               FROM theme_chart_movie_details WHERE tmdb_id=? AND language=?""",
            (tmdb_id, language),
        ).fetchone()
        if row is None:
            return None
        if int(row["purge_at"]) <= now:
            connection.execute(
                "DELETE FROM theme_chart_movie_details WHERE tmdb_id=? AND language=?",
                (tmdb_id, language),
            )
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            connection.execute(
                "DELETE FROM theme_chart_movie_details WHERE tmdb_id=? AND language=?",
                (tmdb_id, language),
            )
            return None
        if not isinstance(payload, dict):
            return None
        return {
            "payload": payload,
            "fresh": int(row["expires_at"]) > now,
            "fetched_at": int(row["fetched_at"]),
            "expires_at": int(row["expires_at"]),
        }


def save_movie_detail(tmdb_id: int, payload: dict[str, Any], language: str = "zh-CN") -> bool:
    """Persist TMDB detail only for reviewed theme-chart members."""
    if not isinstance(tmdb_id, int) or tmdb_id < 1 or not isinstance(payload, dict):
        return False
    if int(payload.get("id") or 0) != tmdb_id:
        return False
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode("utf-8")) > DETAIL_MAX_BYTES:
        LOG.info("Skipping oversized theme detail payload for TMDB %s", tmdb_id)
        return False
    now = int(time.time())
    with _LOCK, _connect() as connection:
        _init_schema(connection)
        member = connection.execute(
            """SELECT 1
               FROM theme_chart_items AS item
               JOIN (
                   SELECT chart_slug, MAX(snapshot_date) AS snapshot_date
                   FROM theme_chart_snapshots GROUP BY chart_slug
               ) AS latest
                 ON latest.chart_slug=item.chart_slug
                AND latest.snapshot_date=item.snapshot_date
               WHERE item.tmdb_id=? LIMIT 1""",
            (tmdb_id,),
        ).fetchone()
        if member is None:
            return False
        connection.execute(
            """INSERT INTO theme_chart_movie_details
               (tmdb_id, language, payload_json, fetched_at, expires_at, purge_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tmdb_id, language) DO UPDATE SET
                 payload_json=excluded.payload_json,
                 fetched_at=excluded.fetched_at,
                 expires_at=excluded.expires_at,
                 purge_at=excluded.purge_at""",
            (tmdb_id, language, serialized, now,
             now + DETAIL_FRESH_TTL, now + DETAIL_MAX_AGE),
        )
        connection.execute(
            "DELETE FROM theme_chart_movie_details WHERE purge_at<=?",
            (now,),
        )
    return True

def get_page(slug: str, page: int = 1, year: int | None = None, page_size: int = 24) -> dict[str, Any]:
    if slug not in CHARTS:
        raise KeyError(slug)
    ensure_initialized()
    with _connect() as connection:
        snapshot = connection.execute(
            "SELECT snapshot_date, member_count FROM theme_chart_snapshots "
            "WHERE chart_slug=? ORDER BY snapshot_date DESC LIMIT 1",
            (slug,),
        ).fetchone()
        if snapshot is None:
            raise RuntimeError(f"No imported snapshot for {slug}")
        snapshot_date = str(snapshot["snapshot_date"])
        rows = connection.execute(
            "SELECT * FROM theme_chart_items WHERE snapshot_date=? AND chart_slug=?",
            (snapshot_date, slug),
        ).fetchall()

    rating_map = lookup_ratings([str(row["imdb_id"]) for row in rows])
    ranked = []
    for row in rows:
        indexed = rating_map.get(str(row["imdb_id"]))
        rating, votes = indexed if indexed is not None else (
            float(row["imdb_rating_snapshot"]), int(row["imdb_votes_snapshot"])
        )
        title = row["tmdb_title"] or row["imdb_title"]
        ranked.append({
            "provider": "tmdb",
            "provider_id": int(row["tmdb_id"]),
            "media_type": "movie",
            "title": title,
            "original_title": row["tmdb_original_title"] or row["imdb_title"],
            "year": row["year"],
            "rating": None,
            "rating_count": 0,
            "poster_path": None,
            "backdrop_path": None,
            "genre_ids": json.loads(row["tmdb_genre_ids"]),
            "imdb_id": row["imdb_id"],
            "imdb_rating": rating,
            "imdb_rating_count": votes,
            "rank": 0,
            "is_adult": bool(row["is_adult"]),
        })
    imdb_titles = {str(row["imdb_id"]): str(row["imdb_title"]).casefold() for row in rows}
    ranked.sort(key=lambda item: (
        -item["imdb_rating"], -item["imdb_rating_count"],
        imdb_titles.get(item["imdb_id"], item["title"].casefold()),
    ))
    for index, item in enumerate(ranked, start=1):
        item["rank"] = index

    filtered = [item for item in ranked if year is None or item["year"] == year]
    total = len(filtered)
    start = (page - 1) * page_size
    return {
        "provider": "tmdb",
        "chart": {
            "slug": slug,
            "title": CHARTS[slug]["title"],
            "snapshot_date": snapshot_date,
            "membership_policy": "monthly_snapshot",
            "rating_source": "IMDb",
        },
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "total_results": total,
        "items": filtered[start:start + page_size],
        "attribution": "This product uses the TMDB API but is not endorsed or certified by TMDB.",
    }
