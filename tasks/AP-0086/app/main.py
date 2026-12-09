from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import documents, health, internal, jobs, workbench
from app.core.config import Settings, get_settings
from app.core.exceptions import AP0086Error
from app.core.logging import configure_logging
from app.core.metrics import HTTP_REQUESTS_TOTAL
from app.services.admission import AdmissionController
from app.services.outbox import OutboxService
from app.storage import get_storage_backend

logger = logging.getLogger(__name__)


def _cleanup_stale_temp_files(temp_dir: Path, max_age_seconds: int) -> None:
    if not temp_dir.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    for entry in temp_dir.iterdir():
        if entry.is_file():
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = get_settings()
    configure_logging(settings.LOG_LEVEL)

    temp_dir = Path(settings.UPLOAD_TEMP_DIR)
    temp_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_temp_files(temp_dir, settings.STAGING_UPLOAD_TTL_MINUTES * 60)

    storage = get_storage_backend(settings)
    admission = AdmissionController(settings)
    outbox = OutboxService(settings)

    app.state.settings = settings
    app.state.storage = storage
    app.state.admission = admission
    app.state.outbox = outbox

    try:
        await asyncio.to_thread(storage.ensure_bucket)
    except Exception as exc:
        logger.warning("Storage ensure_bucket skipped during startup: %s", exc)

    try:
        yield
    finally:
        await admission.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title="AP-0086 Scanned Document Intake & OCR Routing Service",
        version="0.1.0",
        description=(
            "Asynchronous PDF intake and intelligent CPU/GPU OCR page-routing service. "
            "Engineered by Yash Sawant (@YSawant772005)."
        ),
        contact={
            "name": "Yash Sawant (@YSawant772005)",
            "url": "https://github.com/YSawant772005/Scanned-Document-Intake-OCR-Routing-Service",
            "email": "yashsawant479@gmail.com",
        },
        license_info={
            "name": "All Rights Reserved — Copyright (c) 2026 Yash Sawant (@YSawant772005)",
        },
        lifespan=lifespan,
    )

    @app.exception_handler(AP0086Error)
    async def handle_ap0086_error(_request: Request, exc: AP0086Error) -> JSONResponse:
        headers = None
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            headers = {"Retry-After": str(retry_after)}
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.error_code, "detail": exc.message},
            headers=headers,
        )

    @app.middleware("http")
    async def record_http_metrics(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        route = request.scope.get("route")
        endpoint = getattr(route, "path", None) or "unmatched"
        HTTP_REQUESTS_TOTAL.labels(
            endpoint=endpoint,
            method=request.method,
            status_code=str(response.status_code),
        ).inc()
        return response

    app.include_router(documents.router)
    app.include_router(jobs.router)
    app.include_router(internal.router)
    app.include_router(health.router)
    app.include_router(workbench.router)

    return app


app = create_app()
