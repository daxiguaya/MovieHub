"""FastAPI application entry point for MovieHub."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.config import settings
from app.database import (
    CURRENT_SCHEMA_VERSION,
    DatabaseNotInitializedError,
    database_is_ready,
    get_db_path,
)
from app.limiter import limiter
from app.logging_config import setup_logging
from app.routers.chart_import import router as chart_import_router
from app.routers.charts import router as charts_router
from app.routers.data_import import router as import_router
from app.routers.discovery import router as discovery_router
from app.routers.favorites import router as favorites_router
from app.routers.movies import router as movies_router
from app.routers.theme_charts import router as theme_charts_router
from app.services.poster_service import poster_cache_service
from app.services.theme_poster_service import theme_poster_cache_service
from app.services.provider_cache import provider_response_cache

setup_logging()

logger = logging.getLogger("moviehub.main")

POSTER_CACHE_CLEANUP_INTERVAL = 24 * 60 * 60


async def _poster_cache_cleanup_loop() -> None:
    """Periodically remove expired cache entries and back up discovery data."""
    while True:
        await asyncio.sleep(POSTER_CACHE_CLEANUP_INTERVAL)
        try:
            await asyncio.to_thread(poster_cache_service.clear_expired_cache)
            await asyncio.to_thread(theme_poster_cache_service.clear_expired_cache)
            await asyncio.to_thread(provider_response_cache.clear_expired)
            await asyncio.to_thread(
                provider_response_cache.backup_daily,
                settings.backup_dir / "discovery",
            )
        except Exception:
            logger.exception("MovieHub cache maintenance failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan context manager."""
    logger.info("MovieHub application starting...")

    db_path = Path(get_db_path())

    if not db_path.exists():
        logger.warning(
            "Database file not found at %s. "
            "Run the explicit database initializer before using data APIs.",
            db_path,
        )
    else:
        logger.info("Using database at %s", db_path)

    try:
        await asyncio.to_thread(poster_cache_service.clear_expired_cache)
        await asyncio.to_thread(theme_poster_cache_service.clear_expired_cache)
        await asyncio.to_thread(provider_response_cache.clear_expired)
        await asyncio.to_thread(
            provider_response_cache.backup_daily,
            settings.backup_dir / "discovery",
        )
    except Exception:
        logger.exception("Initial cache maintenance failed")

    cleanup_task = asyncio.create_task(
        _poster_cache_cleanup_loop()
    )

    try:
        yield
    finally:
        cleanup_task.cancel()

        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task

        logger.info("MovieHub application shutting down...")


app = FastAPI(
    title="MovieHub API",
    description="Private movie discovery and chart browsing service",
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter


@app.exception_handler(DatabaseNotInitializedError)
async def database_not_initialized_handler(
    request: Request,
    exc: DatabaseNotInitializedError,
) -> JSONResponse:
    """Return a clear service-unavailable response without opening SQLite."""
    return JSONResponse(
        status_code=503,
        content={"detail": str(exc)},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> Response:
    """Log unexpected errors and return a safe response."""
    logger.exception(
        "Unhandled exception while handling %s %s",
        request.method,
        request.url.path,
    )

    return Response(
        content='{"detail":"Internal Server Error"}',
        status_code=500,
        media_type="application/json",
    )


@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(
    request: Request,
    exc: RateLimitExceeded,
) -> Response:
    """Handle rate limit exceeded errors."""
    return _rate_limit_exceeded_handler(request, exc)


# Cross-origin requests are disabled by default. Configure
# MOVIEHUB_CORS_ORIGINS as a JSON string array to allow specific frontends.
# Same-origin requests (for example, through one Nginx Proxy Manager host)
# do not require CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


# Read APIs
app.include_router(movies_router, prefix="/api")
app.include_router(discovery_router, prefix="/api")
app.include_router(theme_charts_router, prefix="/api")
app.include_router(charts_router, prefix="/api")
app.include_router(favorites_router, prefix="/api")

# Protected write/import APIs
app.include_router(chart_import_router, prefix="/api")
app.include_router(import_router, prefix="/api")


@app.get("/api/config")
def public_config() -> dict[str, str]:
    """Expose only non-secret browser configuration."""
    return {"xiaoyaSearchUrlTemplate": settings.xiaoya_search_url_template}


@app.get("/api/health")
def health_check() -> dict[str, str]:
    """Basic application liveness check."""
    return {"status": "healthy"}


@app.get("/api/ready")
def readiness_check() -> dict[str, str | int]:
    """Check that the MovieHub-owned schema is initialized and readable."""
    if not database_is_ready():
        raise HTTPException(
            status_code=503,
            detail=(
                "MovieHub database is not ready. Initialize it with "
                "'python -m scripts.init_db' and apply pending migrations."
            ),
        )
    return {"status": "ready", "schema_version": CURRENT_SCHEMA_VERSION}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
    )
