from __future__ import annotations

import logging
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import fitz
from celery.exceptions import MaxRetriesExceededError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import QUEUE_CPU, TASK_CPU_EXTRACT, get_settings
from app.core.exceptions import PDFValidationError
from app.core.metrics import PAGE_DURATION_SECONDS
from app.database.models import Document, Job, Page, ProcessingAttempt
from app.database.session import get_sync_session
from app.services.cpu_extractor import extract_digital_page
from app.storage import get_storage_backend
from app.workers.celery_app import celery_app, compute_retry_countdown
from app.workers.finalizer import reconcile_job_completion

logger = logging.getLogger(__name__)


def _upsert_attempt_status(
    session: Any,
    *,
    attempt_token: UUID,
    page_id: UUID,
    worker_id: str,
    attempt_number: int,
    status: str,
    now: datetime,
    error_message: str | None = None,
) -> None:
    upd = session.execute(
        update(ProcessingAttempt)
        .where(ProcessingAttempt.attempt_token == attempt_token)
        .values(status=status, finished_at=now, error_message=error_message)
    )
    if upd.rowcount == 0:
        session.execute(
            pg_insert(ProcessingAttempt)
            .values(
                attempt_token=attempt_token,
                page_id=page_id,
                worker_type="CPU",
                worker_id=worker_id,
                attempt_number=attempt_number,
                status=status,
                started_at=now,
                finished_at=now,
                error_message=error_message,
            )
            .on_conflict_do_nothing(index_elements=["attempt_token"])
        )


@celery_app.task(
    name=TASK_CPU_EXTRACT,
    bind=True,
    queue=QUEUE_CPU,
    max_retries=10,
    soft_time_limit=180,
    time_limit=240,
)
def extract_cpu_chunk(self: Any, job_id: str, page_ids: list[str]) -> dict[str, Any]:
    settings = get_settings()
    if not page_ids:
        return {"status": "empty", "job_id": job_id, "processed": 0}

    job_uuid = UUID(job_id)
    target_ids = sorted({UUID(pid) for pid in page_ids})
    worker_id = str(getattr(self.request, "hostname", None) or "worker-cpu")
    now = datetime.now(UTC)
    lease_expires = now + timedelta(seconds=settings.WORKER_LEASE_SECONDS)

    claimed: list[tuple[UUID, int, UUID, int]] = []
    exhausted_ids: list[UUID] = []
    doc_storage_key: str | None = None

    with get_sync_session() as session:
        pages = list(
            session.scalars(
                select(Page)
                .where(
                    Page.job_id == job_uuid,
                    Page.page_id.in_(target_ids),
                    Page.classification == "DIGITAL",
                    Page.status.in_(("PENDING", "RETRYING")),
                )
                .order_by(Page.page_id.asc())
                .with_for_update()
            )
        )

        for page_row in pages:
            if page_row.attempt_count > settings.MAX_CPU_RETRIES:
                page_row.status = "FAILED"
                page_row.worker_lease_expires_at = None
                page_row.error_message = "CPU extraction exceeded max retries"
                exhausted_ids.append(page_row.page_id)
                continue

            attempt_token = uuid4()
            page_row.status = "PROCESSING"
            page_row.worker_lease_expires_at = lease_expires
            page_row.attempt_count += 1
            session.add(
                ProcessingAttempt(
                    attempt_token=attempt_token,
                    page_id=page_row.page_id,
                    worker_type="CPU",
                    worker_id=worker_id,
                    attempt_number=page_row.attempt_count,
                    status="STARTED",
                    started_at=now,
                )
            )
            claimed.append(
                (page_row.page_id, page_row.page_number, attempt_token, page_row.attempt_count)
            )

        if exhausted_ids and not claimed:
            reconcile_job_completion(session, job_uuid, settings=settings)

        if claimed:
            doc_storage_key = session.scalar(
                select(Document.storage_key)
                .join(Job, Job.document_id == Document.document_id)
                .where(Job.job_id == job_uuid)
            )

        session.commit()

    if not claimed:
        return {"status": "skipped", "job_id": job_id, "processed": 0}

    if not doc_storage_key:
        with get_sync_session() as session:
            fail_now = datetime.now(UTC)
            for page_id, _pnum, token, attempt_num in claimed:
                session.execute(
                    update(Page)
                    .where(Page.page_id == page_id, Page.status != "COMPLETED")
                    .values(
                        status="FAILED",
                        worker_lease_expires_at=None,
                        error_message="Document storage key missing",
                    )
                )
                _upsert_attempt_status(
                    session,
                    attempt_token=token,
                    page_id=page_id,
                    worker_id=worker_id,
                    attempt_number=attempt_num,
                    status="FAILED",
                    now=fail_now,
                    error_message="Document storage key missing",
                )
            reconcile_job_completion(session, job_uuid, settings=settings)
            session.commit()
        return {"status": "failed", "job_id": job_id, "processed": 0}

    storage = get_storage_backend(settings)

    try:
        extracted_results: list[tuple[UUID, int, UUID, int, str, list[dict[str, Any]], int]] = []
        with tempfile.TemporaryDirectory(prefix="ap0086_cpu_") as tmp_dir:
            local_pdf = Path(tmp_dir) / "original.pdf"
            storage.download_file(doc_storage_key, local_pdf)
            fitz_doc = fitz.open(local_pdf)
            try:
                for page_id, page_number, token, attempt_num in claimed:
                    text_val, segments, duration_ms = extract_digital_page(fitz_doc, page_number)
                    PAGE_DURATION_SECONDS.labels(
                        classification="DIGITAL",
                        extraction_method="CPU_PYMUPDF",
                        execution_device="cpu",
                    ).observe(duration_ms / 1000.0)
                    extracted_results.append(
                        (page_id, page_number, token, attempt_num, text_val, segments, duration_ms)
                    )
            finally:
                fitz_doc.close()

        done_now = datetime.now(UTC)
        with get_sync_session() as session:
            for page_id, _pnum, token, attempt_num, text_val, segments, duration_ms in (
                extracted_results
            ):
                session.execute(
                    update(Page)
                    .where(Page.page_id == page_id, Page.status != "COMPLETED")
                    .values(
                        status="COMPLETED",
                        extraction_method="CPU_PYMUPDF",
                        execution_device="cpu",
                        extracted_text=text_val,
                        extraction_metadata={"embedded_segments": segments},
                        confidence_score=None,
                        processing_duration_ms=duration_ms,
                        worker_lease_expires_at=None,
                        error_message=None,
                    )
                )
                _upsert_attempt_status(
                    session,
                    attempt_token=token,
                    page_id=page_id,
                    worker_id=worker_id,
                    attempt_number=attempt_num,
                    status="SUCCEEDED",
                    now=done_now,
                    error_message=None,
                )
            final_status = reconcile_job_completion(session, job_uuid, settings=settings)
            session.commit()

        return {
            "status": final_status,
            "job_id": job_id,
            "processed": len(extracted_results),
        }

    except PDFValidationError as exc:
        fail_now = datetime.now(UTC)
        with get_sync_session() as session:
            for page_id, _pnum, token, attempt_num in claimed:
                session.execute(
                    update(Page)
                    .where(Page.page_id == page_id, Page.status != "COMPLETED")
                    .values(
                        status="FAILED",
                        worker_lease_expires_at=None,
                        error_message=str(exc)[:2000],
                    )
                )
                _upsert_attempt_status(
                    session,
                    attempt_token=token,
                    page_id=page_id,
                    worker_id=worker_id,
                    attempt_number=attempt_num,
                    status="FAILED",
                    now=fail_now,
                    error_message=str(exc)[:2000],
                )
            reconcile_job_completion(session, job_uuid, settings=settings)
            session.commit()
        return {"status": "FAILED", "job_id": job_id, "error": str(exc)}

    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0))
        can_retry = retries < settings.MAX_CPU_RETRIES
        err_now = datetime.now(UTC)
        any_failed = False
        any_retrying = False
        with get_sync_session() as session:
            for page_id, _pnum, token, attempt_num in claimed:
                is_retrying = can_retry and attempt_num <= settings.MAX_CPU_RETRIES
                target_status = "RETRYING" if is_retrying else "FAILED"
                if is_retrying:
                    any_retrying = True
                else:
                    any_failed = True
                session.execute(
                    update(Page)
                    .where(Page.page_id == page_id, Page.status != "COMPLETED")
                    .values(
                        status=target_status,
                        worker_lease_expires_at=None,
                        error_message=str(exc)[:2000],
                    )
                )
                _upsert_attempt_status(
                    session,
                    attempt_token=token,
                    page_id=page_id,
                    worker_id=worker_id,
                    attempt_number=attempt_num,
                    status="FAILED",
                    now=err_now,
                    error_message=str(exc)[:2000],
                )
            if any_failed:
                reconcile_job_completion(session, job_uuid, settings=settings)
            session.commit()

        if any_retrying:
            countdown = compute_retry_countdown(retries)
            try:
                raise self.retry(
                    exc=exc,
                    countdown=countdown,
                    max_retries=settings.MAX_CPU_RETRIES,
                )
            except MaxRetriesExceededError:
                with get_sync_session() as session:
                    for page_id, _pnum, _token, _attempt_num in claimed:
                        session.execute(
                            update(Page)
                            .where(Page.page_id == page_id, Page.status != "COMPLETED")
                            .values(
                                status="FAILED",
                                worker_lease_expires_at=None,
                                error_message=str(exc)[:2000],
                            )
                        )
                    reconcile_job_completion(session, job_uuid, settings=settings)
                    session.commit()

        return {"status": "FAILED", "job_id": job_id, "error": str(exc)}
