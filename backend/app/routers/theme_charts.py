"""Read-only API for the reviewed IMDb horror and thriller snapshots."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request

from app.limiter import limiter
from app.services import theme_chart_service

router = APIRouter(prefix="/theme-charts", tags=["theme charts"])
logger = logging.getLogger("moviehub.theme_charts.api")


@router.get("/{slug}")
@limiter.limit("30/minute")
async def get_theme_chart(
    request: Request,
    slug: str,
    page: int = Query(1, ge=1, le=100),
    year: int | None = Query(None, ge=1870, le=2100),
) -> dict:
    """Return one page from the latest monthly membership snapshot.

    Ratings and order are refreshed from the local read-only IMDb index on
    each request; membership itself remains fixed until a newer snapshot is
    explicitly imported.
    """
    try:
        return await asyncio.to_thread(
            theme_chart_service.get_page, slug, page, year, 24
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown theme chart") from exc
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        logger.exception("Theme chart data unavailable for %s", slug)
        raise HTTPException(
            status_code=503,
            detail="Theme chart data is not initialized or failed validation",
        ) from exc
