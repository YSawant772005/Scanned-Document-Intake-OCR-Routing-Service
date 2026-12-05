from __future__ import annotations

import logging
import struct
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import fitz
from celery.exceptions import MaxRetriesExceededError
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import (
    QUEUE_CPU,
    QUEUE_GPU_OCR,
    QUEUE_INSPECT,
    TASK_CPU_EXTRACT,
    TASK_GPU_OCR,
    TASK_INSPECT_DOCUMENT,
    get_settings,
)
from app.core.exceptions import PDFValidationError
from app.database.models import Document, Job, OutboxEvent, Page
from app.database.session import get_sync_session
from app.services.admission import adjust_backlog_counts_sync
from app.services.cpu_extractor import extract_digital_page, render_page_to_png
from app.services.outbox import OutboxService
from app.services.pdf_inspector import inspect_pdf
from app.storage import get_storage_backend
from app.workers.celery_app import celery_app, compute_retry_countdown
from app.workers.finalizer import (
    get_sync_redis_client,
    propagate_followers,
    reconcile_job_completion,
)

logger = logging.getLogger(__name__)


def _mark_job_inspect_failed(job_uuid: UUID, error_message: str) -> None:
    settings = get_settings()
    now = datetime.now(UTC)
    with get_sync_session() as session:
        job = session.scalar(select(Job).where(Job.job_id == job_uuid).with_for_update())
        if job is not None and job.status not in {"COMPLETED", "PARTIALLY_COMPLETED", "FAILED"}:
            job.status = "FAILED"
            job.completed_at = now
            job.inspect_lease_expires_at = None
            job.error_message = error_message[:2000]
            propagate_followers(session, job)
        session.commit()

    adjust_backlog_counts_sync(
        get_sync_redis_client(settings),
        jobs_delta=-1,
        settings=settings,
    )


def _chunk_list(items: list[Any], chunk_size: int) -> list[list[Any]]:
    size = max(1, int(chunk_size))
    return [items[i : i + size] for i in range(0, len(items), size)]


@celery_app.task(
    name=TASK_INSPECT_DOCUMENT,
    bind=True,
    queue=QUEUE_INSPECT,
    max_retries=10,
    soft_time_limit=240,
    time_limit=300,
)
def inspect_document(self: Any, job_id: str) -> dict[str, Any]:
    settings = get_settings()
    job_uuid = UUID(job_id)
    now = datetime.now(UTC)
    lease_expires = now + timedelta(seconds=settings.INSPECT_LEASE_SECONDS)

    document_id: UUID | None = None
    doc_storage_key: str | None = None

    with get_sync_session() as session:
        claimed_id = session.scalar(
            text(
                """
                UPDATE jobs
                SET status = 'INSPECTING',
                    inspect_lease_expires_at = :lease_expires,
                    inspect_attempt_count = inspect_attempt_count + 1,
                    started_at = COALESCE(started_at, :now),
                    updated_at = :now
                WHERE job_id = :job_id
                  AND (
                    status = 'PENDING'
                    OR (
                      status = 'INSPECTING'
                      AND (inspect_lease_expires_at IS NULL OR inspect_lease_expires_at < :now)
                    )
                  )
                RETURNING job_id
                """
            ),
            {"job_id": job_uuid, "lease_expires": lease_expires, "now": now},
        )
        if claimed_id is None:
            session.commit()
            return {"status": "skipped", "job_id": job_id}

        job_row = session.scalar(select(Job).where(Job.job_id == job_uuid))
        if job_row is None:
            session.commit()
            return {"status": "missing", "job_id": job_id}
        document_id = job_row.document_id
        doc_row = session.scalar(select(Document).where(Document.document_id == document_id))
        doc_storage_key = doc_row.storage_key if doc_row is not None else None
        session.commit()

    if not doc_storage_key:
        _mark_job_inspect_failed(job_uuid, "Document storage key missing")
        return {"status": "failed", "job_id": job_id, "reason": "missing_storage_key"}

    storage = get_storage_backend(settings)

    try:
        with tempfile.TemporaryDirectory(prefix="ap0086_inspect_") as tmp_dir:
            local_pdf = Path(tmp_dir) / "original.pdf"
            storage.download_file(doc_storage_key, local_pdf)
            inspection = inspect_pdf(local_pdf, settings)

            page_rows_to_insert: list[dict[str, Any]] = []
            fitz_doc = fitz.open(local_pdf)
            try:
                for p in inspection.pages:
                    if p.classification == "BLANK":
                        page_rows_to_insert.append(
                            {
                                "job_id": job_uuid,
                                "page_number": p.page_number,
                                "classification": "BLANK",
                                "extraction_method": "SKIPPED_BLANK",
                                "execution_device": "none",
                                "status": "COMPLETED",
                                "extracted_text": "",
                                "extraction_metadata": None,
                                "confidence_score": None,
                                "image_storage_key": None,
                                "processing_duration_ms": 0,
                            }
                        )
                    elif p.classification == "DIGITAL":
                        page_rows_to_insert.append(
                            {
                                "job_id": job_uuid,
                                "page_number": p.page_number,
                                "classification": "DIGITAL",
                                "extraction_method": None,
                                "execution_device": "cpu",
                                "status": "PENDING",
                                "extracted_text": None,
                                "extraction_metadata": None,
                                "confidence_score": None,
                                "image_storage_key": None,
                                "processing_duration_ms": None,
                            }
                        )
                    else:
                        # SCANNED or UNCERTAIN
                        metadata: dict[str, Any] = {}
                        if p.classification == "UNCERTAIN":
                            emb_text, emb_segments, _ = extract_digital_page(
                                fitz_doc, p.page_number
                            )
                            metadata["embedded_text"] = emb_text
                            metadata["embedded_segments"] = emb_segments

                        png_bytes, image_sha256 = render_page_to_png(
                            fitz_doc,
                            p.page_number,
                            settings.DEFAULT_OCR_DPI,
                            settings.MAX_RENDER_PIXELS,
                        )
                        if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                            img_w, img_h = struct.unpack(">II", png_bytes[16:24])
                            metadata["page_size_pt"] = [p.width_pt, p.height_pt]
                            metadata["image_size_px"] = [img_w, img_h]
                        image_key = f"pages/{job_uuid}/{p.page_number}.png"
                        storage.upload_bytes(image_key, png_bytes, content_type="image/png")
                        metadata["image_sha256"] = image_sha256

                        page_rows_to_insert.append(
                            {
                                "job_id": job_uuid,
                                "page_number": p.page_number,
                                "classification": p.classification,
                                "extraction_method": None,
                                "execution_device": "none",
                                "status": "PENDING",
                                "extracted_text": None,
                                "extraction_metadata": metadata,
                                "confidence_score": None,
                                "image_storage_key": image_key,
                                "processing_duration_ms": None,
                            }
                        )
            finally:
                fitz_doc.close()

        outbox_tasks: list[tuple[str, str, str, list[Any]]] = []
        pending_page_count = 0
        final_status = "PROCESSING"

        with get_sync_session() as session:
            if page_rows_to_insert:
                session.execute(
                    pg_insert(Page)
                    .values(page_rows_to_insert)
                    .on_conflict_do_nothing(index_elements=["job_id", "page_number"])
                )

            if document_id is not None:
                session.execute(
                    update(Document)
                    .where(Document.document_id == document_id)
                    .values(total_pages=inspection.total_pages)
                )

            job_row = session.scalar(select(Job).where(Job.job_id == job_uuid).with_for_update())
            if job_row is None:
                session.commit()
                return {"status": "missing", "job_id": job_id}

            job_row.total_pages = inspection.total_pages
            job_row.inspect_lease_expires_at = None
            job_row.status = "PROCESSING"

            db_pages = list(
                session.scalars(
                    select(Page)
                    .where(Page.job_id == job_uuid)
                    .order_by(Page.page_number.asc())
                )
            )
            cpu_page_ids = [
                str(p.page_id)
                for p in db_pages
                if p.classification == "DIGITAL" and p.status == "PENDING"
            ]
            gpu_items = [
                {
                    "page_id": str(p.page_id),
                    "page_number": p.page_number,
                    "image_storage_key": p.image_storage_key,
                    "image_sha256": (p.extraction_metadata or {}).get("image_sha256", ""),
                    "classification": p.classification,
                }
                for p in db_pages
                if p.classification in {"SCANNED", "UNCERTAIN"}
                and p.status == "PENDING"
                and p.image_storage_key
            ]
            pending_page_count = len(cpu_page_ids) + len(gpu_items)

            if pending_page_count == 0:
                final_status = reconcile_job_completion(session, job_uuid, settings=settings)
            else:
                outbox_rows: list[dict[str, Any]] = []
                for idx, chunk in enumerate(_chunk_list(cpu_page_ids, settings.CPU_CHUNK_SIZE)):
                    task_id = f"cpu:{job_uuid}:{idx}"
                    args = [job_id, chunk]
                    outbox_rows.append(
                        {
                            "deterministic_task_id": task_id,
                            "aggregate_id": job_uuid,
                            "event_type": "CPU_CHUNK_REQUESTED",
                            "payload": {
                                "task_name": TASK_CPU_EXTRACT,
                                "queue": QUEUE_CPU,
                                "args": args,
                            },
                            "status": "PENDING",
                        }
                    )
                    outbox_tasks.append((task_id, TASK_CPU_EXTRACT, QUEUE_CPU, args))

                for idx, batch in enumerate(_chunk_list(gpu_items, settings.GPU_BATCH_SIZE)):
                    task_id = f"gpu:{job_uuid}:{idx}"
                    args = [job_id, batch]
                    outbox_rows.append(
                        {
                            "deterministic_task_id": task_id,
                            "aggregate_id": job_uuid,
                            "event_type": "OCR_BATCH_REQUESTED",
                            "payload": {
                                "task_name": TASK_GPU_OCR,
                                "queue": QUEUE_GPU_OCR,
                                "args": args,
                            },
                            "status": "PENDING",
                        }
                    )
                    outbox_tasks.append((task_id, TASK_GPU_OCR, QUEUE_GPU_OCR, args))

                if outbox_rows:
                    session.execute(
                        pg_insert(OutboxEvent)
                        .values(outbox_rows)
                        .on_conflict_do_nothing(index_elements=["deterministic_task_id"])
                    )

            session.commit()

        if outbox_tasks:
            outbox = OutboxService(settings, celery_app=celery_app)
            published_ids: list[str] = []
            for task_id, task_name, queue_name, args in outbox_tasks:
                if outbox.publish_event(task_id, task_name, queue_name, args):
                    published_ids.append(task_id)

            if published_ids:
                try:
                    with get_sync_session() as session:
                        session.execute(
                            update(OutboxEvent)
                            .where(OutboxEvent.deterministic_task_id.in_(published_ids))
                            .values(status="PUBLISHED", published_at=datetime.now(UTC))
                        )
                        session.commit()
                except Exception as exc:
                    logger.warning("Failed marking outbox tasks PUBLISHED: %s", exc)

        if pending_page_count > 0:
            adjust_backlog_counts_sync(
                get_sync_redis_client(settings),
                pages_delta=pending_page_count,
                settings=settings,
            )

        return {
            "status": final_status,
            "job_id": job_id,
            "total_pages": inspection.total_pages,
            "dispatched_pages": pending_page_count,
        }

    except PDFValidationError as exc:
        logger.warning("PDF validation failed for job %s: %s", job_id, exc)
        _mark_job_inspect_failed(job_uuid, str(exc))
        return {"status": "FAILED", "job_id": job_id, "error": str(exc)}
    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0))
        if retries < settings.MAX_INSPECT_RETRIES:
            countdown = compute_retry_countdown(retries)
            logger.warning(
                "Inspect failed transiently for job %s (retry %s/%s): %s",
                job_id,
                retries + 1,
                settings.MAX_INSPECT_RETRIES,
                exc,
            )
            with get_sync_session() as session:
                session.execute(
                    update(Job)
                    .where(Job.job_id == job_uuid, Job.status == "INSPECTING")
                    .values(
                        status="PENDING",
                        inspect_lease_expires_at=None,
                        updated_at=datetime.now(UTC),
                    )
                )
                session.commit()
            try:
                raise self.retry(
                    exc=exc,
                    countdown=countdown,
                    max_retries=settings.MAX_INSPECT_RETRIES,
                )
            except MaxRetriesExceededError:
                pass

        logger.error("Inspect exhausted retries for job %s: %s", job_id, exc)
        _mark_job_inspect_failed(job_uuid, f"Inspection failed: {exc}")
        return {"status": "FAILED", "job_id": job_id, "error": str(exc)}
