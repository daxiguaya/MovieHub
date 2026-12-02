"""Read-only API for the reviewed IMDb horror and thriller snapshots."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request

from app.limiter import limiter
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

        async def attach_artwork_and_localized_title(item: dict) -> None:
            provider_id = item.get("provider_id")
            if not isinstance(provider_id, int):
                return
            try:
                # The list snapshot preserves IMDb/TMDB identity and source titles.
                # Resolve the display title from TMDB's Simplified Chinese detail
                # response so cards use the same locale as the detail page.
                metadata = await tmdb_client.get_json(
                    f"/movie/{provider_id}", {"language": "zh-CN"}, DETAIL_TTL
                )
                localized_title = metadata.get("title") or metadata.get("name")
                if isinstance(localized_title, str) and localized_title.strip():
                    item["title"] = localized_title.strip()[:256]
                original_title = metadata.get("original_title") or metadata.get("original_name")
                if isinstance(original_title, str) and original_title.strip():
                    item["original_title"] = original_title.strip()[:256]
                item["poster_path"] = metadata.get("poster_path")
                item["backdrop_path"] = metadata.get("backdrop_path")
            except Exception as exc:
                # Artwork/title enrichment is optional; the chart remains usable offline.
                logger.info(
                    "Theme chart TMDB enrichment unavailable for TMDB %s: %s",
                    provider_id, type(exc).__name__,
                )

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
