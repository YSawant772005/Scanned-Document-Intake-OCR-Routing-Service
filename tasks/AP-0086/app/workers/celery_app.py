from __future__ import annotations

import logging
import random
import sys
from typing import Any

from celery import Celery
from celery.signals import worker_process_init

from app.core.config import (
    QUEUE_CPU,
    QUEUE_GPU_OCR,
    QUEUE_INSPECT,
    QUEUE_PERSIST,
    TASK_CPU_EXTRACT,
    TASK_DELIVER_WEBHOOK,
    TASK_GPU_OCR,
    TASK_INSPECT_DOCUMENT,
    TASK_PERSIST_OCR,
    Settings,
    get_settings,
)
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)

TASK_RELAY_OUTBOX = "app.workers.tasks_maintenance.relay_outbox_events"
TASK_RECONCILE_LEASES = "app.workers.tasks_maintenance.reconcile_stale_leases"
TASK_CLEANUP_STAGING = "app.workers.tasks_maintenance.cleanup_orphaned_staging"
TASK_CLEANUP_RETENTION = "app.workers.tasks_maintenance.cleanup_expired_retention"
QUEUE_MAINTENANCE = "q.maintenance"

_ROLE_INCLUDES: dict[str, list[str]] = {
    "inspect": ["app.workers.tasks_inspect"],
    "cpu": ["app.workers.tasks_cpu"],
    "gpu": ["app.workers.tasks_gpu"],
    "persist": ["app.workers.tasks_persist"],
    "beat": ["app.workers.tasks_maintenance"],
    "all": [
        "app.workers.tasks_inspect",
        "app.workers.tasks_cpu",
        "app.workers.tasks_gpu",
        "app.workers.tasks_persist",
        "app.workers.tasks_maintenance",
    ],
}


def resolve_worker_includes(settings: Settings) -> list[str]:
    if settings.WORKER_INCLUDE_MODULES:
        return [m.strip() for m in settings.WORKER_INCLUDE_MODULES.split(",") if m.strip()]
    return list(_ROLE_INCLUDES.get(settings.CELERY_WORKER_ROLE, _ROLE_INCLUDES["all"]))


def compute_retry_countdown(attempt: int, *, base: float = 2.0, cap: float = 60.0) -> int:
    delay = min(cap, base * (2 ** max(0, attempt)))
    jitter = random.uniform(0.0, max(1.0, delay * 0.25))
    return max(1, int(round(delay + jitter)))


def _gpu_queue_consumed(settings: Settings) -> bool:
    if settings.CELERY_WORKER_ROLE == "gpu":
        return True
    for idx, arg in enumerate(sys.argv):
        if arg in ("-Q", "--queues") and idx + 1 < len(sys.argv):
            queues = {q.strip() for q in sys.argv[idx + 1].split(",")}
            if QUEUE_GPU_OCR in queues:
                return True
        elif arg.startswith("--queues="):
            queues = {q.strip() for q in arg.split("=", 1)[1].split(",")}
            if QUEUE_GPU_OCR in queues:
                return True
    return False


def create_celery_app(settings: Settings | None = None) -> Celery:
    cfg = settings or get_settings()
    app = Celery(
        "ap0086",
        broker=cfg.CELERY_BROKER_URL,
        backend=cfg.CELERY_RESULT_BACKEND,
        include=resolve_worker_includes(cfg),
    )
    app.conf.update(
        task_default_queue=QUEUE_INSPECT,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_transport_options={"visibility_timeout": cfg.CELERY_VISIBILITY_TIMEOUT},
        worker_max_memory_per_child=100,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        broker_connection_retry_on_startup=True,
        task_routes={
            TASK_INSPECT_DOCUMENT: {"queue": QUEUE_INSPECT},
            TASK_CPU_EXTRACT: {"queue": QUEUE_CPU},
            TASK_GPU_OCR: {"queue": QUEUE_GPU_OCR},
            TASK_PERSIST_OCR: {"queue": QUEUE_PERSIST},
            TASK_DELIVER_WEBHOOK: {"queue": QUEUE_MAINTENANCE},
            TASK_RELAY_OUTBOX: {"queue": QUEUE_MAINTENANCE},
            TASK_RECONCILE_LEASES: {"queue": QUEUE_MAINTENANCE},
            TASK_CLEANUP_STAGING: {"queue": QUEUE_MAINTENANCE},
            TASK_CLEANUP_RETENTION: {"queue": QUEUE_MAINTENANCE},
        },
        beat_schedule={
            "relay-outbox-events": {
                "task": TASK_RELAY_OUTBOX,
                "schedule": cfg.OUTBOX_POLL_INTERVAL_SECONDS,
                "options": {"queue": QUEUE_MAINTENANCE},
            },
            "reconcile-stale-leases": {
                "task": TASK_RECONCILE_LEASES,
                "schedule": cfg.RECONCILE_INTERVAL_SECONDS,
                "options": {"queue": QUEUE_MAINTENANCE},
            },
            "cleanup-orphaned-staging": {
                "task": TASK_CLEANUP_STAGING,
                "schedule": 300.0,
                "options": {"queue": QUEUE_MAINTENANCE},
            },
            "cleanup-expired-retention": {
                "task": TASK_CLEANUP_RETENTION,
                "schedule": 3600.0,
                "options": {"queue": QUEUE_MAINTENANCE},
            },
        },
    )
    return app


celery_app = create_celery_app()


@worker_process_init.connect
def on_worker_process_init(**_kwargs: Any) -> None:
    cfg = get_settings()
    configure_logging(cfg.LOG_LEVEL)
    if _gpu_queue_consumed(cfg):
        from app.services.ocr_engine import get_ocr_provider

        provider = get_ocr_provider(cfg)
        logger.info("Initialized OCR provider for GPU queue (%s)", provider.execution_device)
