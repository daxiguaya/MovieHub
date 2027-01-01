"""Read-only API for the reviewed IMDb horror and thriller snapshots."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from app.limiter import limiter
from app.routers.movies import _download_poster_image
from app.services.theme_poster_service import (
    POSTER_CHECK_INTERVAL_SECONDS,
    theme_poster_cache_service,
)
from app.services import theme_chart_service
from app.services.tmdb_client import DETAIL_TTL, tmdb_client

router = APIRouter(prefix="/theme-charts", tags=["theme charts"])
logger = logging.getLogger("moviehub.theme_charts.api")

_poster_refresh_tasks: dict[int, asyncio.Task] = {}


@router.get("/{slug}")
@limiter.limit("30/minute")
async def get_theme_chart(
    request: Request,
    slug: str,
    page: int = Query(1, ge=1, le=100),
    year: int | None = Query(None, ge=1870, le=2100),
    page_size: int = Query(24, ge=1, le=24),
) -> dict:
    """Return one page from the latest monthly membership snapshot.

    Ratings and order are refreshed from the local read-only IMDb index on
    each request; membership itself remains fixed until a newer snapshot is
    explicitly imported.
    """
    try:
        payload = await asyncio.to_thread(
            theme_chart_service.get_page, slug, page, year, page_size
        )

        detail_semaphore = asyncio.Semaphore(4)

        async def attach_artwork_and_localized_title(item: dict) -> None:
            provider_id = item.get("provider_id")
            if not isinstance(provider_id, int):
                return
            cached = await asyncio.to_thread(
                theme_chart_service.get_movie_detail, provider_id, "zh-CN"
            )
            metadata = cached["payload"] if cached and cached["fresh"] else None
            if metadata is None:
                try:
                    async with detail_semaphore:
                        metadata = await tmdb_client.get_json(
                            f"/movie/{provider_id}",
                            {"language": "zh-CN", "append_to_response": "credits,external_ids"},
                            DETAIL_TTL,
                            include_overview=True,
                        )
                    await asyncio.to_thread(
                        theme_chart_service.save_movie_detail, provider_id, metadata, "zh-CN"
                    )
                except Exception as exc:
                    # A bounded stale detail keeps cards usable during a TMDB outage.
                    metadata = cached["payload"] if cached else None
                    logger.info(
                        "Theme chart TMDB enrichment unavailable for TMDB %s: %s",
                        provider_id, type(exc).__name__,
                    )
            if not isinstance(metadata, dict):
                return
            localized_title = metadata.get("title") or metadata.get("name")
            if isinstance(localized_title, str) and localized_title.strip():
                item["title"] = localized_title.strip()[:256]
            original_title = metadata.get("original_title") or metadata.get("original_name")
            if isinstance(original_title, str) and original_title.strip():
                item["original_title"] = original_title.strip()[:256]
            item["poster_path"] = metadata.get("poster_path")
            item["backdrop_path"] = metadata.get("backdrop_path")
            item["overview"] = metadata.get("overview") or None
            item["release_date"] = metadata.get("release_date") or None
            item["runtime"] = metadata.get("runtime")
            item["genres"] = metadata.get("genres") or []
            item["credits"] = metadata.get("credits") or {}

        await asyncio.gather(
            *(attach_artwork_and_localized_title(item) for item in payload["items"])
        )
        return payload
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown theme chart") from exc
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        logger.exception("Theme chart data unavailable for %s", slug)
        raise HTTPException(
            status_code=503,
            detail="Theme chart data is not initialized or failed validation",
        ) from exc


async def _refresh_cached_poster(tmdb_id: int) -> None:
    """Check a cached poster in the background and replace it only on change."""
    try:
        current = await asyncio.to_thread(
            theme_poster_cache_service.get_metadata, tmdb_id
        )
        if current is not None:
            due = int(current["checked_at"]) + POSTER_CHECK_INTERVAL_SECONDS
            if int(asyncio.get_running_loop().time()) < 0:  # pragma: no cover
                return
            # Use wall-clock time because checked_at is persisted across restarts.
            import time
            if int(time.time()) < due:
                return

        detail = await tmdb_client.get_json(
            f"/movie/{tmdb_id}",
            {"language": "zh-CN", "append_to_response": "credits,external_ids"},
            DETAIL_TTL,
        )
        if not isinstance(detail, dict) or detail.get("id") != tmdb_id:
            return

        new_path = detail.get("poster_path")
        if new_path is not None and (
            not isinstance(new_path, str)
            or not new_path.startswith("/")
            or new_path.startswith("//")
            or ".." in new_path
        ):
            logger.warning("TMDB returned an invalid poster path for %s", tmdb_id)
            return

        old_path = current.get("poster_path") if current else None
        if current is not None and old_path == new_path:
            await asyncio.to_thread(
                theme_poster_cache_service.mark_checked, tmdb_id, new_path
            )
            await asyncio.to_thread(
                theme_chart_service.save_movie_detail, tmdb_id, detail, "zh-CN"
            )
            return

        if new_path is None:
            # Keep the existing image if TMDB temporarily has no poster.
            await asyncio.to_thread(
                theme_poster_cache_service.mark_checked, tmdb_id, None
            )
            return

        downloaded = await _download_poster_image(
            "https://image.tmdb.org/t/p/w342" + new_path
        )
        if downloaded is None:
            # Avoid retrying on every image request; keep serving the old image.
            await asyncio.to_thread(
                theme_poster_cache_service.mark_checked, tmdb_id, old_path
            )
            logger.info("Theme poster refresh download failed for TMDB %s", tmdb_id)
            return

        content, content_type = downloaded
        await asyncio.to_thread(
            theme_poster_cache_service.save_poster,
            tmdb_id,
            content,
            content_type,
            new_path,
        )
        await asyncio.to_thread(
            theme_chart_service.save_movie_detail, tmdb_id, detail, "zh-CN"
        )
        logger.info("Updated changed theme poster for TMDB %s", tmdb_id)
    except Exception as exc:
        logger.info(
            "Background theme poster check failed for TMDB %s: %s",
            tmdb_id, type(exc).__name__,
        )


def _schedule_poster_refresh(tmdb_id: int) -> None:
    """Start at most one background refresh task per poster in this process."""
    existing = _poster_refresh_tasks.get(tmdb_id)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_refresh_cached_poster(tmdb_id))
    _poster_refresh_tasks[tmdb_id] = task

    def _finished(completed: asyncio.Task, poster_id: int = tmdb_id) -> None:
        if _poster_refresh_tasks.get(poster_id) is completed:
            _poster_refresh_tasks.pop(poster_id, None)
        if not completed.cancelled():
            error = completed.exception()
            if error is not None:
                logger.warning(
                    "Background theme poster task failed for TMDB %s: %s",
                    poster_id, type(error).__name__,
                )

    task.add_done_callback(_finished)


@router.get("/{tmdb_id:int}/poster", response_model=None)
@limiter.limit("60/minute")
async def get_theme_chart_poster(request: Request, tmdb_id: int):
    """Serve a local poster immediately and refresh stale artwork asynchronously."""
    if tmdb_id < 1:
        raise HTTPException(status_code=404, detail="Poster not found")

    cached = await asyncio.to_thread(
        theme_poster_cache_service.get_cached_poster, tmdb_id
    )
    if cached:
        needs_check = await asyncio.to_thread(
            theme_poster_cache_service.needs_refresh_check, tmdb_id
        )
        if needs_check:
            _schedule_poster_refresh(tmdb_id)
        path, content_type = cached
        return FileResponse(
            path=path,
            media_type=content_type,
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Cache": "HIT",
                "X-Content-Type-Options": "nosniff",
            },
        )

    detail = await asyncio.to_thread(
        theme_chart_service.get_movie_detail, tmdb_id, "zh-CN"
    )
    metadata = detail.get("payload") if detail else None
    poster_path = metadata.get("poster_path") if isinstance(metadata, dict) else None
    if (
        not isinstance(poster_path, str)
        or not poster_path.startswith("/")
        or poster_path.startswith("//")
        or ".." in poster_path
    ):
        raise HTTPException(status_code=404, detail="Poster not available")

    downloaded = await _download_poster_image(
        "https://image.tmdb.org/t/p/w342" + poster_path
    )
    if downloaded is None:
        raise HTTPException(status_code=502, detail="Failed to fetch a valid poster image")

    content, content_type = downloaded
    try:
        path = await asyncio.to_thread(
            theme_poster_cache_service.save_poster,
            tmdb_id,
            content,
            content_type,
            poster_path,
        )
    except (OSError, ValueError):
        logger.exception("Unable to save theme poster for TMDB %s", tmdb_id)
        return Response(
            content=content,
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    return FileResponse(
        path=path,
        media_type=content_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Cache": "MISS",
            "X-Content-Type-Options": "nosniff",
        },
    )
