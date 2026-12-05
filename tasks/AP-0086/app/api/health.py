from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from app.api.deps import get_admission_controller, get_storage
from app.core.config import QUEUE_CPU, QUEUE_GPU_OCR, QUEUE_INSPECT, QUEUE_PERSIST
from app.core.metrics import QUEUE_DEPTH
from app.database.session import get_async_session_factory
from app.services.admission import AdmissionController
from app.storage import StorageBackend

router = APIRouter()

_METRICS_QUEUES = (QUEUE_INSPECT, QUEUE_CPU, QUEUE_GPU_OCR, QUEUE_PERSIST)
_metrics_refresh_lock = asyncio.Lock()
_last_metrics_refresh_ts: float = 0.0
_METRICS_REFRESH_INTERVAL_SEC = 5.0


@router.get("/api/v1/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/api/v1/ready", tags=["health"])
async def ready(
    admission: AdmissionController = Depends(get_admission_controller),
    storage: StorageBackend = Depends(get_storage),
) -> JSONResponse:
    async def _check_db() -> bool:
        try:
            factory = get_async_session_factory()
            async with factory() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def _check_redis() -> bool:
        try:
            res = await admission.redis_client.ping()
            return bool(res)
        except Exception:
            return False

    async def _check_storage() -> bool:
        try:
            return bool(await asyncio.to_thread(storage.health_check))
        except Exception:
            return False

    async def _with_timeout(coro: object) -> bool:
        try:
            return bool(await asyncio.wait_for(coro, timeout=2.0))  # type: ignore[arg-type]
        except Exception:
            return False

    db_ok, redis_ok, storage_ok = await asyncio.gather(
        _with_timeout(_check_db()),
        _with_timeout(_check_redis()),
        _with_timeout(_check_storage()),
    )

    all_ok = db_ok and redis_ok and storage_ok
    return JSONResponse(
        status_code=200 if all_ok else 503,
        content={
            "status": "ready" if all_ok else "not_ready",
            "checks": {
                "database": db_ok,
                "redis": redis_ok,
                "storage": storage_ok,
            },
        },
    )


@router.get("/metrics", tags=["metrics"])
async def metrics(
    admission: AdmissionController = Depends(get_admission_controller),
) -> Response:
    global _last_metrics_refresh_ts
    now = time.monotonic()
    if now - _last_metrics_refresh_ts >= _METRICS_REFRESH_INTERVAL_SEC:
        async with _metrics_refresh_lock:
            now_inner = time.monotonic()
            if now_inner - _last_metrics_refresh_ts >= _METRICS_REFRESH_INTERVAL_SEC:
                _last_metrics_refresh_ts = now_inner
                try:
                    pipe = admission.redis_client.pipeline()
                    for queue_name in _METRICS_QUEUES:
                        pipe.llen(queue_name)
                    depths = await asyncio.wait_for(pipe.execute(), timeout=0.5)
                    for queue_name, depth in zip(_METRICS_QUEUES, depths, strict=True):
                        QUEUE_DEPTH.labels(queue_name=queue_name).set(int(depth or 0))
                except Exception:
                    pass

    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
