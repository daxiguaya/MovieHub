"""Daily, private IMDb ratings updater controlled by a mounted JSON file.

The daemon checks the official dataset only at the configured local time.
It downloads a complete snapshot only when the HTTP validator changes, verifies
gzip integrity, runs the importer in dry-run mode, and optionally applies it.
"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.database import get_db_path
from app.services.theme_chart_rules import CHART_MIN_IMDB_RATING, MIN_IMDB_VOTES
from scripts.import_imdb_ratings import IMDB_RATINGS_URL, import_imdb_ratings
from scripts.import_imdb_rating_index import import_imdb_rating_index
from scripts.build_theme_chart_candidates import build_candidates, refresh_mapping_cache_batch, MAPPING_CACHE_NAME
from scripts.publish_theme_charts import publish_candidates
from app.config import settings

CONFIG_PATH = Path(os.environ.get("IMDB_UPDATE_CONFIG", "/config/imdb-update.json"))
STATE_PATH = Path(os.environ.get("IMDB_UPDATE_STATE", "/state/state.json"))
IMPORT_DIR = Path(os.environ.get("IMDB_UPDATE_IMPORT_DIR", "/data/imdb-imports"))
LOG = logging.getLogger("moviehub.imdb_update")
_MISSING_CONFIG_WARNING_EMITTED = False


def load_config() -> dict:
    global _MISSING_CONFIG_WARNING_EMITTED
    defaults = {
        "enabled": False,
        "run_at": "00:00",
        "timezone": "Asia/Shanghai",
        "auto_apply": False,
        "min_matched": 10,
        "min_index_rows": 100000,
        "backup_keep": 7,
        "retry_minutes": 15,
        "theme_charts_enabled": False,
        "theme_charts_auto_publish": False,
        "theme_charts_run_day": 1,
        "theme_charts_run_at": "02:00",
        "theme_charts_max_pages": 20,
        "theme_charts_min_tmdb_votes": 1000,
        "theme_charts_refresh_basics": True,
        "theme_charts_mapping_refresh_at": "03:00",
        "theme_charts_mapping_refresh_batch_size": 100,
    }
    if not CONFIG_PATH.is_file():
        if not _MISSING_CONFIG_WARNING_EMITTED:
            LOG.warning(
                "IMDb updater config is missing at %s; all scheduled jobs and automatic writes remain disabled",
                CONFIG_PATH,
            )
            _MISSING_CONFIG_WARNING_EMITTED = True
        return defaults
    _MISSING_CONFIG_WARNING_EMITTED = False
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("IMDb update config must be a JSON object")
    config = {**defaults, **raw}
    if not isinstance(config["enabled"], bool) or not isinstance(config["auto_apply"], bool) or not isinstance(config["theme_charts_enabled"], bool) or not isinstance(config["theme_charts_auto_publish"], bool) or not isinstance(config["theme_charts_refresh_basics"], bool):
        raise ValueError("enabled, auto_apply, theme_charts_enabled, theme_charts_auto_publish and theme_charts_refresh_basics must be JSON booleans")
    for key in ("run_at", "theme_charts_run_at", "theme_charts_mapping_refresh_at"):
        hour, minute = (int(part) for part in config[key].split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"{key} must use HH:MM")
    if not 1 <= int(config["theme_charts_run_day"]) <= 28:
        raise ValueError("theme_charts_run_day must be between 1 and 28")
    if not 1 <= int(config["theme_charts_max_pages"]) <= 500:
        raise ValueError("theme_charts_max_pages must be between 1 and 500")
    if int(config["theme_charts_min_tmdb_votes"]) < 0:
        raise ValueError("theme_charts_min_tmdb_votes cannot be negative")
    if not 1 <= int(config["theme_charts_mapping_refresh_batch_size"]) <= 1000:
        raise ValueError("theme_charts_mapping_refresh_batch_size must be between 1 and 1000")
    ZoneInfo(config["timezone"])
    if int(config["min_matched"]) < 1 or int(config["min_index_rows"]) < 1 or int(config["backup_keep"]) < 1:
        raise ValueError("min_matched, min_index_rows and backup_keep must be positive")
    return config


def read_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError):
        LOG.exception("Could not read updater state; starting with empty state")
        return {}


def write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, STATE_PATH)


def request_headers() -> dict[str, str]:
    request = urllib.request.Request(IMDB_RATINGS_URL, method="HEAD")
    with urllib.request.urlopen(request, timeout=60) as response:
        return {
            "etag": response.headers.get("ETag", ""),
            "last_modified": response.headers.get("Last-Modified", ""),
            "content_length": response.headers.get("Content-Length", ""),
        }


def download_snapshot() -> tuple[Path, str]:
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    temporary = IMPORT_DIR / "title.ratings.tsv.gz.part"
    final_path = IMPORT_DIR / "title.ratings.tsv.gz"
    digest = hashlib.sha256()
    request = urllib.request.Request(IMDB_RATINGS_URL)
    try:
        with urllib.request.urlopen(request, timeout=180) as response, temporary.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
        # Read the entire gzip stream: this catches truncated/corrupt downloads.
        with gzip.open(temporary, "rb") as source:
            while source.read(4 * 1024 * 1024):
                pass
        os.replace(temporary, final_path)
        return final_path, digest.hexdigest()
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def prune_backups(database_path: Path, keep: int) -> None:
    pattern = f"{database_path.stem}.pre-imdb-ratings-*.sqlite3"
    backups = sorted(database_path.parent.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in backups[keep:]:
        stale.unlink(missing_ok=True)


def index_database_path() -> Path:
    configured = os.environ.get("IMDB_RATINGS_INDEX_PATH")
    return Path(configured).expanduser().resolve() if configured else Path(get_db_path()).resolve().with_name("imdb-ratings.sqlite3")


def prune_index_backups(index_path: Path, keep: int) -> None:
    pattern = f"{index_path.stem}.pre-full-imdb-index-*.sqlite3"
    backups = sorted(index_path.parent.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in backups[keep:]:
        stale.unlink(missing_ok=True)


def local_catalogue_fingerprint() -> str:
    """Fingerprint valid local IMDb IDs so new catalogue entries trigger a refresh."""
    database_path = Path(get_db_path()).expanduser().resolve()
    digest = hashlib.sha256()
    connection = sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT imdb_id FROM movies WHERE imdb_id IS NOT NULL ORDER BY imdb_id"
        )
        for (imdb_id,) in rows:
            value = str(imdb_id or "").strip()
            if re.fullmatch(r"tt[0-9]{7,12}", value):
                digest.update(value.encode("ascii"))
                digest.update(b"\\n")
    finally:
        connection.close()
    return digest.hexdigest()


def run_update(config: dict, state: dict, today: date) -> dict:
    headers = request_headers()
    fingerprint = headers["etag"] or headers["last_modified"]
    previous = state.get("dataset_fingerprint")
    if fingerprint and fingerprint == previous:
        previous_result = state.get("last_result", {})
        saved_snapshot = IMPORT_DIR / "title.ratings.tsv.gz"
        previous_dry_run = previous_result.get("dry_run") or {}
        index_path = index_database_path()
        # The official dataset can remain unchanged while MovieHub gains new
        # records or IMDb IDs. Re-run the local matcher against the saved
        # snapshot whenever the catalogue identity set changes.
        catalogue_fingerprint = local_catalogue_fingerprint()
        needs_catalogue_refresh = (
            catalogue_fingerprint != state.get("local_catalogue_fingerprint")
        )
        needs_full_index = not index_path.is_file() or "full_index" not in previous_dry_run
        needs_apply = config.get("auto_apply") and previous_result.get("status") == "dry_run_only"
        needs_local_dry_run = (
            needs_catalogue_refresh
            or needs_apply
            or "local" not in previous_dry_run
        )
        if needs_full_index or needs_apply or needs_local_dry_run:
            if not saved_snapshot.is_file():
                saved_snapshot, saved_hash = download_snapshot()
                state["dataset_sha256"] = saved_hash
            local_dry_run = (
                import_imdb_ratings(saved_snapshot, apply=False)
                if needs_local_dry_run
                else previous_dry_run["local"]
            )
            index_dry_run = (
                import_imdb_rating_index(
                    saved_snapshot, apply=False, min_rows=int(config["min_index_rows"])
                )
                if needs_full_index or needs_apply
                else previous_dry_run["full_index"]
            )
            if not local_dry_run.get("valid") or int(local_dry_run.get("matched", 0)) < int(config["min_matched"]):
                raise RuntimeError(f"Local IMDb ratings quality gate failed before apply: {local_dry_run}")
            if not index_dry_run.get("valid") or int(index_dry_run.get("indexed_titles", 0)) < int(config["min_index_rows"]):
                raise RuntimeError(f"Full IMDb index quality gate failed before apply: {index_dry_run}")
            dry_run = {"local": local_dry_run, "full_index": index_dry_run}
            if config.get("auto_apply"):
                applied_local = (
                    import_imdb_ratings(saved_snapshot, apply=True)
                    if needs_local_dry_run or needs_apply
                    else {"applied": False, "reason": "local catalogue unchanged"}
                )
                applied_index = (
                    import_imdb_rating_index(
                        saved_snapshot, apply=True, min_rows=int(config["min_index_rows"])
                    )
                    if needs_full_index or needs_apply
                    else {"applied": False, "reason": "full IMDb index already current"}
                )
                prune_backups(Path(get_db_path()).resolve(), int(config["backup_keep"]))
                prune_index_backups(index_path, int(config["backup_keep"]))
                result = {"status": "applied", "dry_run": dry_run, "applied_result": {"local": applied_local, "full_index": applied_index}}
            else:
                result = {"status": "dry_run_only", "dataset_unchanged": True, "dry_run": dry_run}
        elif previous_result.get("status") == "dry_run_only":
            result = {
                "status": "dry_run_only",
                "dataset_unchanged": True,
                "dry_run": previous_result.get("dry_run"),
            }
        else:
            result = {"status": "unchanged_dataset", "checked_at": datetime.now().astimezone().isoformat()}
        if needs_catalogue_refresh or "local_catalogue_fingerprint" not in state:
            confirmed_fingerprint = local_catalogue_fingerprint()
            if confirmed_fingerprint != catalogue_fingerprint:
                raise RuntimeError("Local IMDb catalogue changed during refresh; state was not marked complete")
            state["local_catalogue_fingerprint"] = confirmed_fingerprint
        state["last_result"] = result
        state["last_successful_date"] = today.isoformat()
        state["last_success_at"] = datetime.now().astimezone().isoformat()
        write_state(state)
        return result

    snapshot, content_hash = download_snapshot()
    index_path = index_database_path()
    previous_dry_run = (state.get("last_result") or {}).get("dry_run") or {}
    if not fingerprint and content_hash == previous and index_path.is_file() and "full_index" in previous_dry_run:
        # Without HTTP validators, the snapshot must be downloaded to compare
        # hashes, but local catalogue changes still need their own refresh.
        catalogue_fingerprint = local_catalogue_fingerprint()
        previous_result = state.get("last_result", {})
        needs_catalogue_refresh = (
            catalogue_fingerprint != state.get("local_catalogue_fingerprint")
            or "local" not in previous_dry_run
        )
        needs_apply = config.get("auto_apply") and previous_result.get("status") == "dry_run_only"
        if needs_catalogue_refresh or needs_apply:
            local_dry_run = import_imdb_ratings(snapshot, apply=False)
            if not local_dry_run.get("valid") or int(local_dry_run.get("matched", 0)) < int(config["min_matched"]):
                raise RuntimeError(f"Local IMDb ratings quality gate failed before apply: {local_dry_run}")
            dry_run = {
                "local": local_dry_run,
                "full_index": previous_dry_run["full_index"],
            }
            if config.get("auto_apply"):
                applied_local = import_imdb_ratings(snapshot, apply=True)
                applied_index = (
                    import_imdb_rating_index(
                        snapshot, apply=True, min_rows=int(config["min_index_rows"])
                    )
                    if needs_apply
                    else {"applied": False, "reason": "full IMDb index already current"}
                )
                prune_backups(Path(get_db_path()).resolve(), int(config["backup_keep"]))
                if needs_apply:
                    prune_index_backups(index_path, int(config["backup_keep"]))
                result = {
                    "status": "applied",
                    "dry_run": dry_run,
                    "applied_result": {"local": applied_local, "full_index": applied_index},
                }
            else:
                result = {"status": "dry_run_only", "dataset_unchanged": True, "dry_run": dry_run}
        else:
            result = {"status": "unchanged_dataset", "sha256": content_hash}
        confirmed_fingerprint = local_catalogue_fingerprint()
        if confirmed_fingerprint != catalogue_fingerprint:
            raise RuntimeError("Local IMDb catalogue changed during refresh; state was not marked complete")
        state["dataset_fingerprint"] = content_hash
        state["dataset_sha256"] = content_hash
        state["local_catalogue_fingerprint"] = confirmed_fingerprint
        state["last_result"] = result
        state["last_successful_date"] = today.isoformat()
        state["last_success_at"] = datetime.now().astimezone().isoformat()
        write_state(state)
        return result
    catalogue_fingerprint = local_catalogue_fingerprint()
    local_dry_run = import_imdb_ratings(snapshot, apply=False)
    index_dry_run = import_imdb_rating_index(snapshot, apply=False, min_rows=int(config["min_index_rows"]))
    if not local_dry_run.get("valid") or int(local_dry_run.get("matched", 0)) < int(config["min_matched"]):
        raise RuntimeError(f"Local IMDb ratings quality gate failed: {local_dry_run}")
    if not index_dry_run.get("valid") or int(index_dry_run.get("indexed_titles", 0)) < int(config["min_index_rows"]):
        raise RuntimeError(f"Full IMDb index quality gate failed: {index_dry_run}")
    dry_run = {"local": local_dry_run, "full_index": index_dry_run}
    result = {"status": "dry_run_only", "dry_run": dry_run}
    if config["auto_apply"]:
        applied_index = import_imdb_rating_index(snapshot, apply=True, min_rows=int(config["min_index_rows"]))
        applied_local = import_imdb_ratings(snapshot, apply=True)
        result = {"status": "applied", "dry_run": dry_run, "applied_result": {"local": applied_local, "full_index": applied_index}}
        prune_backups(Path(get_db_path()).resolve(), int(config["backup_keep"]))
        prune_index_backups(index_database_path(), int(config["backup_keep"]))

    confirmed_fingerprint = local_catalogue_fingerprint()
    if confirmed_fingerprint != catalogue_fingerprint:
        raise RuntimeError("Local IMDb catalogue changed during refresh; state was not marked complete")
    state["dataset_fingerprint"] = fingerprint or content_hash
    state["dataset_sha256"] = content_hash
    state["local_catalogue_fingerprint"] = confirmed_fingerprint
    state["last_successful_date"] = today.isoformat()
    state["last_result"] = result
    state["last_success_at"] = datetime.now().astimezone().isoformat()
    write_state(state)
    return result


def run_theme_chart_candidates(config: dict, state: dict, today: date) -> dict:
    """Generate private, unapproved monthly candidates; never imports them."""
    if not settings.tmdb_api_read_token:
        raise RuntimeError("TMDB_API_READ_TOKEN is required for monthly theme chart generation")
    output_dir = Path(settings.data_dir) / "discovery" / "theme-chart-candidates" / today.isoformat()
    candidate_root = Path(settings.data_dir) / "discovery" / "theme-chart-candidates"
    previous_dir = None
    # Compare against the last successfully published pair, never a blocked
    # candidate from the previous month. The initial reviewed snapshot is the
    # baseline until the first automatic publication succeeds.
    published_date = state.get("last_theme_published_date")
    if published_date:
        published_candidates = candidate_root / str(published_date)
        if published_candidates.is_dir():
            previous_dir = published_candidates
    if previous_dir is None:
        initial_snapshot = (
            Path(settings.data_dir) / "discovery" / "theme-charts" / "2026-12-02"
        )
        previous_dir = initial_snapshot if initial_snapshot.is_dir() else None
    result = build_candidates(
        output_dir,
        today.isoformat(),
        token=settings.tmdb_api_read_token,
        ratings_index=index_database_path(),
        max_pages=int(config["theme_charts_max_pages"]),
        min_tmdb_votes=int(config["theme_charts_min_tmdb_votes"]),
        min_rating=min(CHART_MIN_IMDB_RATING.values()),
        min_imdb_votes=MIN_IMDB_VOTES,
        previous_dir=previous_dir if previous_dir and previous_dir.is_dir() else None,
        refresh_basics=bool(config["theme_charts_refresh_basics"]),
    )
    if config.get("theme_charts_auto_publish", False):
        publish_result = publish_candidates(output_dir, today.isoformat())
        result["automatic_publish"] = publish_result
        if publish_result.get("status") == "published":
            state["last_theme_published_date"] = today.isoformat()
        if publish_result.get("status") == "blocked":
            LOG.error(
                "Automatic theme chart publication blocked; previous live snapshots remain active: %s",
                publish_result.get("reason"),
            )
        else:
            LOG.info("Automatic theme chart publication result: %s", json.dumps(publish_result, ensure_ascii=False))
    else:
        result["automatic_publish"] = {"status": "disabled", "published": False}

    state["last_theme_candidate_month"] = today.strftime("%Y-%m")
    state["last_theme_candidate_date"] = today.isoformat()
    state["last_theme_candidate_result"] = result
    write_state(state)
    return result



def run_theme_chart_mapping_cache_refresh(config: dict, state: dict, today: date) -> dict:
    """Refresh a bounded batch of old mappings without rebuilding candidates."""
    if not settings.tmdb_api_read_token:
        raise RuntimeError("TMDB_API_READ_TOKEN is required for theme mapping cache maintenance")
    source_cache = Path(settings.data_dir) / "discovery" / "theme-chart-candidates" / ".source-cache"
    result = refresh_mapping_cache_batch(
        settings.tmdb_api_read_token,
        index_database_path(),
        source_cache / MAPPING_CACHE_NAME,
        min_rating=min(CHART_MIN_IMDB_RATING.values()),
        min_votes=MIN_IMDB_VOTES,
        batch_size=int(config["theme_charts_mapping_refresh_batch_size"]),
    )
    state["last_theme_mapping_refresh_date"] = today.isoformat()
    state["last_theme_mapping_refresh_result"] = result
    write_state(state)
    return result

def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    LOG.info("IMDb updater started; config=%s", CONFIG_PATH)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = (STATE_PATH.parent / "updater.lock").open("w")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        LOG.error("Another IMDb updater process already holds the state lock; exiting")
        return
    attempted: dict[str, float] = {}
    while True:
        try:
            config = load_config()  # Reload every loop; mounted file edits need no container recreation.
            if not config["enabled"] and not config["theme_charts_enabled"]:
                time.sleep(30)
                continue
            now = datetime.now(ZoneInfo(config["timezone"]))
            key = now.date().isoformat()
            state = read_state()
            retry_seconds = max(1, int(config["retry_minutes"])) * 60

            if config["enabled"]:
                hour, minute = (int(part) for part in config["run_at"].split(":"))
                scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                last_date = state.get("last_successful_date")
                last_attempt = attempted.get("imdb:" + key, 0)
                if now >= scheduled and last_date != key and time.time() - last_attempt >= retry_seconds:
                    attempted["imdb:" + key] = time.time()
                    LOG.info("Starting scheduled IMDb dataset check for %s", key)
                    result = run_update(config, state, now.date())
                    LOG.info("IMDb update result: %s", json.dumps(result, ensure_ascii=False))
                    state = read_state()



            if config["theme_charts_enabled"]:
                if now.day >= int(config["theme_charts_run_day"]):
                    theme_hour, theme_minute = (int(part) for part in config["theme_charts_run_at"].split(":"))
                    theme_scheduled = now.replace(hour=theme_hour, minute=theme_minute, second=0, microsecond=0)
                    month_key = now.strftime("%Y-%m")
                    last_theme_attempt = attempted.get("theme:" + month_key, 0)
                    if (
                        now >= theme_scheduled
                        and state.get("last_successful_date") == key
                        and state.get("last_theme_candidate_month") != month_key
                        and time.time() - last_theme_attempt >= retry_seconds
                    ):
                        attempted["theme:" + month_key] = time.time()
                        try:
                            LOG.info("Starting monthly horror/thriller candidate generation for %s", month_key)
                            result = run_theme_chart_candidates(config, state, now.date())
                            LOG.info("Monthly theme chart generation finished: %s", json.dumps(result, ensure_ascii=False))
                            state = read_state()
                        except Exception:
                            LOG.exception("Monthly theme chart candidate generation failed; will retry")

                refresh_hour, refresh_minute = (
                    int(part) for part in config["theme_charts_mapping_refresh_at"].split(":")
                )
                refresh_scheduled = now.replace(
                    hour=refresh_hour, minute=refresh_minute, second=0, microsecond=0
                )
                last_mapping_attempt = attempted.get("theme-mapping:" + key, 0)
                if (
                    now >= refresh_scheduled
                    and index_database_path().is_file()
                    and state.get("last_theme_candidate_date") != key
                    and state.get("last_theme_mapping_refresh_date") != key
                    and time.time() - last_mapping_attempt >= retry_seconds
                ):
                    attempted["theme-mapping:" + key] = time.time()
                    try:
                        LOG.info("Starting bounded daily IMDb→TMDB mapping cache refresh for %s", key)
                        result = run_theme_chart_mapping_cache_refresh(config, state, now.date())
                        LOG.info("Daily theme mapping cache refresh completed: %s", json.dumps(result, ensure_ascii=False))
                    except Exception:
                        LOG.exception("Daily theme mapping cache refresh failed; will retry")
        except Exception:
            LOG.exception("IMDb scheduled update failed; will retry")
        time.sleep(30)


if __name__ == "__main__":
    main()
