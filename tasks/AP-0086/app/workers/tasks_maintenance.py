from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, exists, func, select, update

from app.core.config import (
    QUEUE_CPU,
    QUEUE_GPU_OCR,
    QUEUE_INSPECT,
    QUEUE_MAINTENANCE,
    QUEUE_PERSIST,
    TASK_CPU_EXTRACT,
    TASK_DELIVER_WEBHOOK,
    TASK_GPU_OCR,
    TASK_INSPECT_DOCUMENT,
    get_settings,
)
from app.database.models import AdmissionState, Document, Job, Page, ProcessingAttempt
from app.database.session import get_sync_session
from app.services.admission import sync_backlog_counts_sync
from app.services.outbox import OutboxService
from app.services.webhook import WebhookValidationError, deliver_job_webhook_sync
from app.storage import get_storage_backend
from app.workers.celery_app import (
    TASK_CLEANUP_RETENTION,
    TASK_CLEANUP_STAGING,
    TASK_RECONCILE_LEASES,
    TASK_RELAY_OUTBOX,
    celery_app,
    compute_retry_countdown,
)
from app.workers.finalizer import (
    get_sync_redis_client,
    propagate_followers,
    reconcile_job_completion,
)

logger = logging.getLogger(__name__)


def _chunk_list(items: list[Any], size: int) -> list[list[Any]]:
    step = max(1, int(size))
    return [items[i : i + step] for i in range(0, len(items), step)]


@celery_app.task(name=TASK_RELAY_OUTBOX)
def relay_outbox_events(limit: int = 100) -> int:
    settings = get_settings()
    outbox = OutboxService(settings, celery_app=celery_app)
    with get_sync_session() as session:
        return outbox.relay_pending_batch(session, limit=limit)


@celery_app.task(name=TASK_RECONCILE_LEASES)
def reconcile_stale_leases() -> dict[str, int]:
    settings = get_settings()
    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=settings.STALE_PENDING_SECONDS)

    inspect_requeued: list[str] = []
    cpu_requeued: list[tuple[str, list[str]]] = []
    gpu_requeued: list[tuple[str, list[dict[str, Any]]]] = []
    affected_job_ids: set[UUID] = set()
    finalized_jobs = 0

    with get_sync_session() as session:
        # 1. Sweep expired INSPECTING leases
        expired_inspect = list(
            session.scalars(
                select(Job)
                .where(
                    Job.status == "INSPECTING",
                    Job.inspect_lease_expires_at.is_not(None),
                    Job.inspect_lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for job in expired_inspect:
            if job.inspect_attempt_count > settings.MAX_INSPECT_RETRIES:
                job.status = "FAILED"
                job.completed_at = now
                job.inspect_lease_expires_at = None
                job.error_message = "Inspection lease expired after max retries"
                propagate_followers(session, job)
            else:
                job.status = "PENDING"
                job.inspect_lease_expires_at = None
                job.updated_at = now
                inspect_requeued.append(str(job.job_id))

        # 2. Sweep expired PROCESSING/RETRYING page leases
        expired_pages = list(
            session.scalars(
                select(Page)
                .where(
                    Page.status.in_(("PROCESSING", "RETRYING")),
                    Page.worker_lease_expires_at.is_not(None),
                    Page.worker_lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
        )
        expired_cpu_by_job: dict[UUID, list[str]] = {}
        expired_gpu_by_job: dict[UUID, list[dict[str, Any]]] = {}
        for page in expired_pages:
            if page.status in ("COMPLETED", "FAILED"):
                continue

            session.execute(
                update(ProcessingAttempt)
                .where(
                    ProcessingAttempt.page_id == page.page_id,
                    ProcessingAttempt.status == "STARTED",
                )
                .values(
                    status="TIMED_OUT",
                    finished_at=now,
                    error_message="Worker lease expired",
                )
            )

            max_retries = (
                settings.MAX_CPU_RETRIES
                if page.classification == "DIGITAL"
                else settings.MAX_GPU_RETRIES
            )
            if page.attempt_count > max_retries:
                page.status = "FAILED"
                page.worker_lease_expires_at = None
                page.error_message = "Worker lease expired after max retries"
                affected_job_ids.add(page.job_id)
            else:
                page.status = "RETRYING"
                page.worker_lease_expires_at = None
                page.updated_at = now
                if page.classification == "DIGITAL":
                    expired_cpu_by_job.setdefault(page.job_id, []).append(str(page.page_id))
                elif page.image_storage_key:
                    expired_gpu_by_job.setdefault(page.job_id, []).append(
                        {
                            "page_id": str(page.page_id),
                            "page_number": page.page_number,
                            "image_storage_key": page.image_storage_key,
                            "image_sha256": (page.extraction_metadata or {}).get(
                                "image_sha256", ""
                            ),
                            "classification": page.classification,
                        }
                    )

        for jid, pids in expired_cpu_by_job.items():
            for chunk in _chunk_list(pids, settings.CPU_CHUNK_SIZE):
                cpu_requeued.append((str(jid), chunk))
        for jid, items in expired_gpu_by_job.items():
            for batch in _chunk_list(items, settings.GPU_BATCH_SIZE):
                gpu_requeued.append((str(jid), batch))

        # 3. Sweep stale unclaimed PENDING jobs
        stale_jobs = list(
            session.scalars(
                select(Job)
                .where(
                    Job.status == "PENDING",
                    Job.inspect_lease_expires_at.is_(None),
                    Job.updated_at < stale_cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for job in stale_jobs:
            job.updated_at = now
            inspect_requeued.append(str(job.job_id))

        # 4. Sweep stale unclaimed PENDING/RETRYING pages
        stale_pages = list(
            session.scalars(
                select(Page)
                .where(
                    Page.status.in_(("PENDING", "RETRYING")),
                    Page.worker_lease_expires_at.is_(None),
                    Page.updated_at < stale_cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        )
        stale_cpu_by_job: dict[UUID, list[str]] = {}
        stale_gpu_by_job: dict[UUID, list[dict[str, Any]]] = {}
        for page in stale_pages:
            max_retries = (
                settings.MAX_CPU_RETRIES
                if page.classification == "DIGITAL"
                else settings.MAX_GPU_RETRIES
            )
            if page.attempt_count > max_retries:
                page.status = "FAILED"
                page.worker_lease_expires_at = None
                page.error_message = "Page exceeded max retries"
                affected_job_ids.add(page.job_id)
                continue

            page.updated_at = now
            if page.classification == "DIGITAL":
                stale_cpu_by_job.setdefault(page.job_id, []).append(str(page.page_id))
            elif page.image_storage_key:
                stale_gpu_by_job.setdefault(page.job_id, []).append(
                    {
                        "page_id": str(page.page_id),
                        "page_number": page.page_number,
                        "image_storage_key": page.image_storage_key,
                        "image_sha256": (page.extraction_metadata or {}).get("image_sha256", ""),
                        "classification": page.classification,
                    }
                )

        for jid, pids in stale_cpu_by_job.items():
            for chunk in _chunk_list(pids, settings.CPU_CHUNK_SIZE):
                cpu_requeued.append((str(jid), chunk))
        for jid, items in stale_gpu_by_job.items():
            for batch in _chunk_list(items, settings.GPU_BATCH_SIZE):
                gpu_requeued.append((str(jid), batch))

        # 5. Finalize any PROCESSING jobs with zero non-terminal pages
        non_terminal_exists = exists().where(
            Page.job_id == Job.job_id,
            Page.status.in_(("PENDING", "PROCESSING", "RETRYING")),
        )
        any_page_exists = exists().where(Page.job_id == Job.job_id)
        unfinalized_ids = list(
            session.scalars(
                select(Job.job_id).where(
                    Job.status == "PROCESSING",
                    any_page_exists,
                    ~non_terminal_exists,
                )
            )
        )
        for jid in sorted(affected_job_ids | set(unfinalized_ids)):
            status_after = reconcile_job_completion(session, jid, settings=settings)
            if status_after in ("COMPLETED", "PARTIALLY_COMPLETED", "FAILED"):
                finalized_jobs += 1

        # 6. Re-sync Redis backlog counts and hysteresis latches from PostgreSQL
        pending_jobs = int(
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.status.in_(("PENDING", "INSPECTING", "PROCESSING")))
            )
            or 0
        )
        pending_pages = int(
            session.scalar(
                select(func.count())
                .select_from(Page)
                .where(Page.status.in_(("PENDING", "PROCESSING", "RETRYING")))
            )
            or 0
        )

        session.commit()

    for jid_str in inspect_requeued:
        try:
            celery_app.send_task(TASK_INSPECT_DOCUMENT, args=[jid_str], queue=QUEUE_INSPECT)
        except Exception as exc:
            logger.warning("Failed re-enqueueing inspect task for %s: %s", jid_str, exc)

    for jid_str, chunk in cpu_requeued:
        try:
            celery_app.send_task(TASK_CPU_EXTRACT, args=[jid_str, chunk], queue=QUEUE_CPU)
        except Exception as exc:
            logger.warning("Failed re-enqueueing CPU chunk for %s: %s", jid_str, exc)

    for jid_str, batch in gpu_requeued:
        try:
            celery_app.send_task(TASK_GPU_OCR, args=[jid_str, batch], queue=QUEUE_GPU_OCR)
        except Exception as exc:
            logger.warning("Failed re-enqueueing GPU batch for %s: %s", jid_str, exc)

    redis_client = get_sync_redis_client(settings)
    queue_depth: int | None = None
    if redis_client is not None:
        try:
            pipe = redis_client.pipeline()
            for q_name in (QUEUE_INSPECT, QUEUE_CPU, QUEUE_GPU_OCR, QUEUE_PERSIST):
                pipe.llen(q_name)
            queue_depth = sum(int(v or 0) for v in pipe.execute())
        except Exception:
            queue_depth = None

    sync_backlog_counts_sync(
        redis_client,
        pending_jobs=pending_jobs,
        pending_pages=pending_pages,
        queue_depth=queue_depth,
        settings=settings,
    )

    return {
        "inspect_requeued": len(inspect_requeued),
        "cpu_requeued": len(cpu_requeued),
        "gpu_requeued": len(gpu_requeued),
        "finalized_jobs": finalized_jobs,
        "pending_jobs": pending_jobs,
        "pending_pages": pending_pages,
    }


@celery_app.task(name=TASK_CLEANUP_STAGING)
def cleanup_orphaned_staging() -> dict[str, int]:
    settings = get_settings()
    storage = get_storage_backend(settings)
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=settings.STAGING_UPLOAD_TTL_MINUTES)

    deleted_docs = 0
    deleted_objects = 0
    keys_to_delete: list[str] = []

    with get_sync_session() as session:
        job_ref_exists = exists().where(Job.document_id == Document.document_id)
        expired_docs = list(
            session.scalars(
                select(Document)
                .where(
                    Document.upload_status.in_(("STAGING", "FAILED")),
                    Document.created_at < cutoff,
                    ~job_ref_exists,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for doc in expired_docs:
            if doc.storage_key:
                keys_to_delete.append(doc.storage_key)
            session.delete(doc)
            deleted_docs += 1

        session.flush()

        # Reconcile AdmissionState against live STAGING uploads
        live_row = session.execute(
            select(
                func.count().label("cnt"),
                func.coalesce(func.sum(Document.file_size), 0).label("total_bytes"),
            ).where(Document.upload_status == "STAGING")
        ).one()
        state = session.scalar(
            select(AdmissionState).where(AdmissionState.id == 1).with_for_update()
        )
        if state is not None:
            state.active_staging_uploads = int(live_row.cnt or 0)
            state.active_staging_bytes = int(live_row.total_bytes or 0)

        known_doc_keys = set(
            session.scalars(
                select(Document.storage_key).where(Document.storage_key.is_not(None))
            )
        )
        session.commit()

    # Delete storage keys for expired STAGING/FAILED docs and orphan document objects
    for key in keys_to_delete:
        try:
            storage.delete_object(key)
            deleted_objects += 1
        except Exception as exc:
            logger.warning("Failed deleting expired staging object %s: %s", key, exc)

    try:
        for obj_key in storage.list_keys("documents/"):
            if obj_key not in known_doc_keys:
                storage.delete_object(obj_key)
                deleted_objects += 1
    except Exception as exc:
        logger.warning("Failed scanning orphan document storage keys: %s", exc)

    return {"deleted_docs": deleted_docs, "deleted_objects": deleted_objects}


@celery_app.task(name=TASK_CLEANUP_RETENTION)
def cleanup_expired_retention() -> dict[str, int]:
    settings = get_settings()
    storage = get_storage_backend(settings)
    now = datetime.now(UTC)

    temp_cutoff = now - timedelta(hours=settings.RETENTION_TEMP_IMAGES_HOURS)
    pdf_cutoff = now - timedelta(days=settings.RETENTION_ORIGINAL_PDF_DAYS)
    text_cutoff = now - timedelta(days=settings.RETENTION_EXTRACTED_TEXT_DAYS)
    meta_cutoff = now - timedelta(days=settings.RETENTION_OCR_METADATA_DAYS)
    failed_cutoff = now - timedelta(days=settings.RETENTION_FAILED_JOBS_DAYS)

    purged_images = 0
    purged_pdfs = 0
    purged_texts = 0
    purged_metadata = 0
    purged_failed_jobs = 0

    image_keys_to_delete: list[str] = []
    pdf_keys_to_delete: list[str] = []

    with get_sync_session() as session:
        # 1. Expired temporary page PNGs (completed or failed beyond RETENTION_TEMP_IMAGES_HOURS)
        expired_img_pages = list(
            session.scalars(
                select(Page).where(
                    Page.image_storage_key.is_not(None),
                    Page.status.in_(("COMPLETED", "FAILED")),
                    Page.updated_at < temp_cutoff,
                )
            )
        )
        for page in expired_img_pages:
            if page.image_storage_key:
                image_keys_to_delete.append(page.image_storage_key)
                page.image_storage_key = None
                purged_images += 1

        # 2. Expired original PDFs (only when no active jobs remain for the document)
        active_job_exists = exists().where(
            Job.document_id == Document.document_id,
            Job.status.in_(("PENDING", "WAITING_DEDUP", "INSPECTING", "PROCESSING")),
        )
        expired_docs = list(
            session.scalars(
                select(Document).where(
                    Document.storage_key.is_not(None),
                    Document.upload_status == "ACTIVE",
                    ~active_job_exists,
                    (
                        (Document.retention_expiry.is_not(None) & (Document.retention_expiry < now))
                        | (Document.retention_expiry.is_(None) & (Document.created_at < pdf_cutoff))
                    ),
                )
            )
        )
        for doc in expired_docs:
            if doc.storage_key:
                pdf_keys_to_delete.append(doc.storage_key)
                doc.storage_key = None
            doc.upload_status = "PURGED"
            doc.is_canonical = False
            purged_pdfs += 1

        # 3. Expired extracted text
        expired_text_jobs = select(Job.job_id).where(
            Job.status.in_(("COMPLETED", "PARTIALLY_COMPLETED", "FAILED")),
            (
                (Job.retention_expiry.is_not(None) & (Job.retention_expiry < now))
                | (
                    Job.retention_expiry.is_(None)
                    & Job.completed_at.is_not(None)
                    & (Job.completed_at < text_cutoff)
                )
            ),
        )
        res_text = session.execute(
            update(Page)
            .where(Page.job_id.in_(expired_text_jobs), Page.extracted_text.is_not(None))
            .values(extracted_text=None)
        )
        purged_texts = int(res_text.rowcount or 0)

        # 4. Expired OCR metadata
        res_meta = session.execute(
            update(Page)
            .where(Page.extraction_metadata.is_not(None), Page.updated_at < meta_cutoff)
            .values(extraction_metadata=None)
        )
        purged_metadata = int(res_meta.rowcount or 0)

        # 5. Expired failed jobs
        expired_failed_ids = list(
            session.scalars(
                select(Job.job_id).where(
                    Job.status == "FAILED",
                    Job.completed_at.is_not(None),
                    Job.completed_at < failed_cutoff,
                )
            )
        )
        if expired_failed_ids:
            session.execute(
                update(Job)
                .where(Job.parent_job_id.in_(expired_failed_ids))
                .values(parent_job_id=None)
            )
            session.execute(
                update(Job)
                .where(Job.reused_from_job_id.in_(expired_failed_ids))
                .values(reused_from_job_id=None)
            )
            res_failed = session.execute(
                delete(Job).where(Job.job_id.in_(expired_failed_ids))
            )
            purged_failed_jobs = int(res_failed.rowcount or 0)

        session.commit()

    for key in image_keys_to_delete + pdf_keys_to_delete:
        try:
            storage.delete_object(key)
        except Exception as exc:
            logger.warning("Failed deleting retention-expired object %s: %s", key, exc)

    return {
        "purged_images": purged_images,
        "purged_pdfs": purged_pdfs,
        "purged_texts": purged_texts,
        "purged_metadata": purged_metadata,
        "purged_failed_jobs": purged_failed_jobs,
    }


@celery_app.task(
    name=TASK_DELIVER_WEBHOOK,
    bind=True,
    queue=QUEUE_MAINTENANCE,
    max_retries=5,
    soft_time_limit=30,
    time_limit=45,
)
def deliver_job_webhook(self: Any, job_id: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        return deliver_job_webhook_sync(UUID(job_id), settings=settings)
    except WebhookValidationError as exc:
        logger.warning("Webhook SSRF/validation blocked for job %s: %s", job_id, exc)
        return {"status": "BLOCKED", "reason": str(exc)}
    except Exception as exc:
        if self.request.retries >= max(0, settings.WEBHOOK_MAX_RETRIES - 1):
            logger.error("Webhook delivery permanently failed for job %s: %s", job_id, exc)
            return {"status": "FAILED", "reason": str(exc)}
        countdown = compute_retry_countdown(self.request.retries, base_seconds=2, cap_seconds=30)
        raise self.retry(exc=exc, countdown=countdown) from exc
