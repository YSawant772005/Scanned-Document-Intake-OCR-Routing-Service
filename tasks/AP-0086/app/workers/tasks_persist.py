from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from celery.exceptions import MaxRetriesExceededError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import QUEUE_PERSIST, TASK_PERSIST_OCR, get_settings
from app.core.metrics import PAGE_DURATION_SECONDS
from app.database.models import Page, ProcessingAttempt
from app.database.session import get_sync_session
from app.services.text_merger import merge_uncertain_page_text
from app.storage import get_storage_backend
from app.workers.celery_app import celery_app, compute_retry_countdown
from app.workers.finalizer import reconcile_job_completion

logger = logging.getLogger(__name__)


def _record_attempt_outcome(
    session: Any,
    *,
    attempt_token: UUID,
    page_id: UUID,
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
                worker_type="GPU_OCR",
                worker_id="worker-persist",
                attempt_number=max(1, attempt_number),
                status=status,
                started_at=now,
                finished_at=now,
                error_message=error_message,
            )
            .on_conflict_do_nothing(index_elements=["attempt_token"])
        )


@celery_app.task(
    name=TASK_PERSIST_OCR,
    bind=True,
    queue=QUEUE_PERSIST,
    max_retries=10,
    soft_time_limit=120,
    time_limit=180,
)
def persist_ocr_results(self: Any, job_id: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    settings = get_settings()
    if not results:
        return {"status": "empty", "job_id": job_id, "persisted": 0}

    job_uuid = UUID(job_id)
    page_ids = sorted({UUID(str(item["page_id"])) for item in results})
    keys_to_delete: list[str] = []
    persisted_count = 0

    try:
        now = datetime.now(UTC)
        with get_sync_session() as session:
            locked_pages = list(
                session.scalars(
                    select(Page)
                    .where(Page.job_id == job_uuid, Page.page_id.in_(page_ids))
                    .order_by(Page.page_id.asc())
                    .with_for_update()
                )
            )
            pages_by_id = {p.page_id: p for p in locked_pages}

            for item in results:
                page_uuid = UUID(str(item["page_id"]))
                page_row = pages_by_id.get(page_uuid)
                if page_row is None:
                    continue

                if page_row.status == "COMPLETED":
                    continue

                token_raw = item.get("attempt_token")
                attempt_token = UUID(str(token_raw)) if token_raw else None

                if item.get("status") == "FAILED":
                    err_msg = str(item.get("error_message") or "OCR processing failed")[:2000]
                    session.execute(
                        update(Page)
                        .where(Page.page_id == page_uuid, Page.status != "COMPLETED")
                        .values(
                            status="FAILED",
                            worker_lease_expires_at=None,
                            error_message=err_msg,
                        )
                    )
                    if attempt_token is not None:
                        _record_attempt_outcome(
                            session,
                            attempt_token=attempt_token,
                            page_id=page_uuid,
                            attempt_number=page_row.attempt_count,
                            status="FAILED",
                            now=now,
                            error_message=err_msg,
                        )
                    persisted_count += 1
                    continue

                classification = str(item.get("classification") or page_row.classification)
                exec_device = str(item.get("execution_device") or "cpu")
                ocr_text = str(item.get("text") or "")
                ocr_segments = list(item.get("segments") or [])
                confidence_score = item.get("confidence_score")
                duration_ms = item.get("duration_ms")
                existing_meta = dict(page_row.extraction_metadata or {})

                if classification == "UNCERTAIN":
                    raw_pt = existing_meta.get("page_size_pt")
                    raw_px = existing_meta.get("image_size_px")
                    emb_size = (
                        (float(raw_pt[0]), float(raw_pt[1]))
                        if isinstance(raw_pt, list) and len(raw_pt) == 2
                        else None
                    )
                    img_size = (
                        (int(raw_px[0]), int(raw_px[1]))
                        if isinstance(raw_px, list) and len(raw_px) == 2
                        else None
                    )
                    merged = merge_uncertain_page_text(
                        embedded_text=str(existing_meta.get("embedded_text") or ""),
                        embedded_segments=list(existing_meta.get("embedded_segments") or []),
                        ocr_text=ocr_text,
                        ocr_segments=ocr_segments,
                        ocr_confidence=confidence_score,
                        embedded_page_size=emb_size,
                        ocr_image_size=img_size,
                    )
                    next_meta = dict(merged.extraction_metadata)
                    if "image_sha256" in existing_meta:
                        next_meta["image_sha256"] = existing_meta["image_sha256"]
                    final_text = merged.extracted_text
                    extraction_method = "HYBRID_MERGE"
                    final_confidence = merged.confidence_score
                else:
                    next_meta = dict(existing_meta)
                    next_meta["ocr_text"] = ocr_text
                    next_meta["ocr_segments"] = ocr_segments
                    final_text = ocr_text
                    extraction_method = str(
                        item.get("extraction_method")
                        or ("GPU_PADDLEOCR" if exec_device == "cuda:0" else "CPU_OCR_FALLBACK")
                    )
                    final_confidence = confidence_score

                session.execute(
                    update(Page)
                    .where(Page.page_id == page_uuid, Page.status != "COMPLETED")
                    .values(
                        status="COMPLETED",
                        extraction_method=extraction_method,
                        execution_device=exec_device,
                        extracted_text=final_text,
                        extraction_metadata=next_meta,
                        confidence_score=final_confidence,
                        processing_duration_ms=duration_ms,
                        worker_lease_expires_at=None,
                        error_message=None,
                    )
                )

                if duration_ms is not None:
                    PAGE_DURATION_SECONDS.labels(
                        classification=classification,
                        extraction_method=extraction_method,
                        execution_device=exec_device,
                    ).observe(max(0, int(duration_ms)) / 1000.0)

                if attempt_token is not None:
                    _record_attempt_outcome(
                        session,
                        attempt_token=attempt_token,
                        page_id=page_uuid,
                        attempt_number=page_row.attempt_count,
                        status="SUCCEEDED",
                        now=now,
                        error_message=None,
                    )

                storage_key = item.get("image_storage_key") or page_row.image_storage_key
                if storage_key:
                    keys_to_delete.append(str(storage_key))
                persisted_count += 1

            final_status = reconcile_job_completion(session, job_uuid, settings=settings)
            session.commit()

        # Rule 14: delete temporary PNGs ONLY AFTER DB commit succeeds
        if keys_to_delete:
            storage = get_storage_backend(settings)
            for key in keys_to_delete:
                try:
                    storage.delete_object(key)
                except Exception as exc:
                    logger.warning("Failed deleting temporary PNG %s post-commit: %s", key, exc)

        return {"status": final_status, "job_id": job_id, "persisted": persisted_count}

    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0))
        if retries < settings.MAX_PERSIST_RETRIES:
            countdown = compute_retry_countdown(retries)
            logger.warning(
                "Persist failed transiently for job %s (retry %s/%s): %s",
                job_id,
                retries + 1,
                settings.MAX_PERSIST_RETRIES,
                exc,
            )
            try:
                raise self.retry(
                    exc=exc,
                    countdown=countdown,
                    max_retries=settings.MAX_PERSIST_RETRIES,
                )
            except MaxRetriesExceededError:
                pass
        raise
