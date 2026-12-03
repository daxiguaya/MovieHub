"""Read-only API for the reviewed IMDb horror and thriller snapshots."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from app.limiter import limiter
from app.routers.movies import _download_poster_image
from app.services.theme_poster_service import theme_poster_cache_service
from app.services import theme_chart_service
from app.services.tmdb_client import DETAIL_TTL, tmdb_client

router = APIRouter(prefix="/theme-charts", tags=["theme charts"])
logger = logging.getLogger("moviehub.theme_charts.api")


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


@router.get("/{tmdb_id:int}/poster", response_model=None)
@limiter.limit("60/minute")
async def get_theme_chart_poster(request: Request, tmdb_id: int):
    """Serve a locally cached poster for a current theme-chart member."""
    if tmdb_id < 1:
        raise HTTPException(status_code=404, detail="Poster not found")

    cached = await asyncio.to_thread(
        theme_poster_cache_service.get_cached_poster, tmdb_id
    )
    if cached:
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
    if not isinstance(poster_path, str) or not poster_path.startswith("/"):
        raise HTTPException(status_code=404, detail="Poster not available")

    # The URL host and size are fixed; only a validated TMDB poster path is used.
    downloaded = await _download_poster_image(
        "https://image.tmdb.org/t/p/w342" + poster_path
    )
    if downloaded is None:
        raise HTTPException(status_code=502, detail="Failed to fetch a valid poster image")

    content, content_type = downloaded
    try:
        path = await asyncio.to_thread(
            theme_poster_cache_service.save_poster, tmdb_id, content, content_type
        )
    except (OSError, ValueError):
        logger.exception("Unable to save theme poster for TMDB %s", tmdb_id)
        return FileResponse(
            path=__import__("io").BytesIO(content),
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
