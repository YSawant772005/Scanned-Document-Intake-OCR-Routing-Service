from __future__ import annotations

import logging
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from uuid import UUID, uuid4

import redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.database.models import Job, Page
from app.services.admission import adjust_backlog_counts_sync
from app.services.webhook import enqueue_job_webhook_outbox_sync

logger = logging.getLogger(__name__)

_TERMINAL_JOB_STATUSES = frozenset({"COMPLETED", "PARTIALLY_COMPLETED", "FAILED"})


@lru_cache(maxsize=4)
def _get_cached_sync_redis(redis_url: str) -> redis.Redis:
    return redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )


def get_sync_redis_client(settings: Settings | None = None) -> redis.Redis | None:
    cfg = settings or get_settings()
    try:
        return _get_cached_sync_redis(cfg.REDIS_URL)
    except Exception as exc:
        logger.warning("Failed initializing sync Redis client: %s", exc)
        return None


def propagate_followers(session: Session, parent_job: Job) -> None:
    """Propagate terminal outcome and cloned pages to coalesced WAITING_DEDUP followers."""
    enqueue_job_webhook_outbox_sync(session, parent_job)
    followers = list(
        session.scalars(
            select(Job)
            .where(Job.parent_job_id == parent_job.job_id, Job.status == "WAITING_DEDUP")
            .order_by(Job.job_id.asc())
            .with_for_update()
        )
    )
    if not followers:
        return

    parent_pages = list(
        session.scalars(
            select(Page)
            .where(Page.job_id == parent_job.job_id)
            .order_by(Page.page_number.asc())
        )
    )
    now = datetime.now(UTC)
    terminal_at = parent_job.completed_at or now

    for follower in followers:
        follower.total_pages = parent_job.total_pages
        follower.completed_pages = parent_job.completed_pages
        follower.failed_pages = parent_job.failed_pages
        follower.status = parent_job.status
        follower.error_message = parent_job.error_message
        follower.started_at = parent_job.started_at
        follower.completed_at = terminal_at
        enqueue_job_webhook_outbox_sync(session, follower)

        if parent_pages:
            for src in parent_pages:
                session.add(
                    Page(
                        page_id=uuid4(),
                        job_id=follower.job_id,
                        page_number=src.page_number,
                        classification=src.classification,
                        extraction_method=src.extraction_method,
                        execution_device=src.execution_device,
                        status=src.status,
                        extracted_text=src.extracted_text,
                        extraction_metadata=src.extraction_metadata,
                        confidence_score=src.confidence_score,
                        image_storage_key=None,
                        attempt_count=0,
                        worker_lease_expires_at=None,
                        error_message=src.error_message,
                        processing_duration_ms=src.processing_duration_ms,
                    )
                )


def reconcile_job_completion(
    session: Session,
    job_id: UUID | str,
    *,
    redis_client: Any | None = None,
    settings: Settings | None = None,
) -> str:
    """Lock job row, recompute authoritative page counts, finalize if pending == 0."""
    job_uuid = job_id if isinstance(job_id, UUID) else UUID(str(job_id))
    cfg = settings or get_settings()

    job = session.scalar(select(Job).where(Job.job_id == job_uuid).with_for_update())
    if job is None:
        return "NOT_FOUND"

    if job.status in _TERMINAL_JOB_STATUSES:
        propagate_followers(session, job)
        return job.status

    row = session.execute(
        select(
            func.count().label("total"),
            func.count().filter(Page.status == "COMPLETED").label("completed"),
            func.count().filter(Page.status == "FAILED").label("failed"),
            func.count()
            .filter(Page.status.in_(("PENDING", "PROCESSING", "RETRYING")))
            .label("pending"),
            func.count()
            .filter(
                (Page.extraction_method.is_(None)) | (Page.extraction_method != "SKIPPED_BLANK")
            )
            .label("dispatched"),
        ).where(Page.job_id == job_uuid)
    ).one()

    total = int(row.total or 0)
    completed = int(row.completed or 0)
    failed = int(row.failed or 0)
    pending = int(row.pending or 0)
    dispatched = int(row.dispatched or 0)

    if total > 0:
        job.total_pages = total
    job.completed_pages = completed
    job.failed_pages = failed

    if pending == 0 and total > 0:
        if failed == 0:
            job.status = "COMPLETED"
        elif completed > 0:
            job.status = "PARTIALLY_COMPLETED"
        else:
            job.status = "FAILED"
            if not job.error_message:
                job.error_message = "All pages failed processing"
        job.completed_at = datetime.now(UTC)

        propagate_followers(session, job)

        client = redis_client if redis_client is not None else get_sync_redis_client(cfg)
        adjust_backlog_counts_sync(
            client,
            jobs_delta=-1,
            pages_delta=-dispatched,
            settings=cfg,
        )

    return job.status
