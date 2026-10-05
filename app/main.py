import math
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import settings
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware

# python:slim has no /etc/mime.types; without these, fonts are served as application/octet-stream
for _mime, _ext in (("font/woff2", ".woff2"), ("font/woff", ".woff"), ("font/ttf", ".ttf")):
    mimetypes.add_type(_mime, _ext)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: resume any interrupted OCR jobs
    import asyncio
    import logging
    from sqlalchemy import select
    from app.core.database import async_session_maker as AsyncSessionLocal
    from app.models.ocr import OCRJob
    from app.models.enums import OCRJobStatus

    logger = logging.getLogger(__name__)

    try:
        async with AsyncSessionLocal() as db:
            # Find jobs that were interrupted mid-processing
            interrupted_statuses = [
                OCRJobStatus.ANALYZING,
                OCRJobStatus.EXTRACTING,
                OCRJobStatus.VALIDATING,
                OCRJobStatus.PROCESSING,
            ]
            result = await db.execute(
                select(OCRJob).where(OCRJob.status.in_(interrupted_statuses))
            )
            interrupted_jobs = result.scalars().all()

            if interrupted_jobs:
                from app.tasks.ocr_tasks import run_pipeline_background
                max_retries = 3
                for job in interrupted_jobs:
                    if job.retry_count >= max_retries:
                        logger.warning(
                            f"OCR job {job.id} has failed {job.retry_count} times, "
                            f"marking as FAILED instead of resuming"
                        )
                        job.status = OCRJobStatus.FAILED
                        job.error_message = (
                            job.error_message or "Max retries exceeded on startup"
                        )
                    else:
                        logger.info(
                            f"Resuming interrupted OCR job {job.id} "
                            f"(status: {job.status.value}, retries: {job.retry_count})"
                        )
                        asyncio.create_task(run_pipeline_background(job.id))
                await db.commit()
    except Exception as e:
        logger.warning(f"Failed to check for interrupted jobs: {e}")

    yield
    # Shutdown
    from app.core.telegram import close_bot

    await close_bot()


def _json_safe(value):
    """NaN and Infinity have no JSON form; spell them out so an error about them can be sent."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's own handler echoes the bad input back, so a body with NaN in it failed to
    # render and came back as a 500 instead of a 422
    return JSONResponse(
        status_code=422, content={"detail": _json_safe(jsonable_encoder(exc.errors()))}
    )


def _log_config():
    print(f"[CONFIG] Email configured: {bool(settings.resend_api_key)} | env={settings.environment}")


def create_application() -> FastAPI:
    is_production = settings.environment == "production"
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        openapi_url=None if is_production else f"{settings.api_v1_prefix}/openapi.json",
        docs_url=None if is_production else f"{settings.api_v1_prefix}/docs",
        redoc_url=None if is_production else f"{settings.api_v1_prefix}/redoc",
        lifespan=lifespan,
    )
    app.add_exception_handler(RequestValidationError, validation_error_handler)

    # CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Rate limiting (Redis-backed, user-keyed for authenticated requests)
    app.add_middleware(RateLimitMiddleware)

    # nosniff on every response; uploads also get a sandbox CSP
    app.add_middleware(SecurityHeadersMiddleware)

    # Mount OCR uploads for serving cropped images (must be before /static for correct routing)
    ocr_upload_path = Path(settings.ocr_upload_dir).resolve()
    ocr_upload_path.mkdir(parents=True, exist_ok=True)
    app.mount("/static/ocr", StaticFiles(directory=str(ocr_upload_path)), name="ocr_static")

    # Mount user uploads (may live on a persistent volume outside the image)
    uploads_path = Path(os.getenv("UPLOAD_DIR", "static/uploads")).resolve()
    uploads_path.mkdir(parents=True, exist_ok=True)
    app.mount("/static/uploads", StaticFiles(directory=str(uploads_path)), name="uploads_static")

    # Mount static files for uploads
    static_path = Path("static")
    static_path.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

    # Include API router
    app.include_router(api_router, prefix=settings.api_v1_prefix)

    # Health check - MUST be registered before the SPA catch-all below, otherwise
    # Starlette matches "/{full_path:path}" first and answers it with index.html,
    # which makes the platform healthcheck always green regardless of app state.
    @app.get("/health")
    async def health_check():
        """Health check endpoint."""
        return {"status": "healthy", "version": settings.app_version}

    # The public invite leaderboard in Uzbek, a standalone page next to the SPA
    from fastapi.responses import FileResponse, RedirectResponse

    reyting_page = Path(__file__).parent / "web" / "reyting.html"

    @app.get("/reyting", include_in_schema=False)
    async def reyting():
        return FileResponse(str(reyting_page), headers={"Cache-Control": "no-cache"})

    if settings.home_redirect:
        # A deployment whose visitors only come for one page (e.g. /reyting) sends the bare
        # domain there; the SPA's own routes (/login, /admin) stay reachable

        @app.get("/", include_in_schema=False)
        async def home():
            return RedirectResponse(settings.home_redirect, status_code=307)

    # Serve React SPA for all other routes (must be last)
    dist_dir = Path("static/dist").resolve()
    if dist_dir.exists():
        # Anything ending in one of these is an asset request, not a
        # client-side route. No route in App.tsx contains a dot, so the
        # split is unambiguous.
        ASSET_SUFFIXES = frozenset(
            {
                ".js", ".mjs", ".css", ".map", ".json", ".txt", ".xml",
                ".webmanifest", ".jpg", ".jpeg", ".png", ".gif", ".svg",
                ".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf",
                ".otf", ".eot", ".pdf", ".mp4", ".webm",
            }
        )

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            target = (dist_dir / full_path).resolve()
            if target.is_relative_to(dist_dir) and target.is_file():
                return FileResponse(str(target))

            # A MISSING ASSET MUST 404, NOT FALL THROUGH TO index.html.
            # Falling through returns 200 with an HTML body under a .jpg
            # /.css/.js URL, and Cloudflare caches on extension - so one
            # deploy that drops a file poisons the edge for the full 4h
            # TTL, long after the file is back. That is exactly how
            # /humoyunbek.jpg kept serving a 1322-byte HTML shell from a
            # container that had the real 13778-byte image sitting in
            # static/dist. A 404 also shows up in the logs; the silent
            # fallback did not.
            if Path(full_path).suffix.lower() in ASSET_SUFFIXES:
                raise HTTPException(status_code=404, detail="Not found")

            # Deep links are real routes and must re-fetch, or a cached
            # shell keeps pointing at asset hashes from an older build.
            return FileResponse(
                str(dist_dir / "index.html"),
                headers={"Cache-Control": "no-cache"},
            )

    return app


app = create_application()
_log_config()

