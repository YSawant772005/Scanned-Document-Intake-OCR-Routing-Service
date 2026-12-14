from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from python_multipart.multipart import MultipartParser, parse_options_header
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_admission_controller,
    get_app_settings,
    get_current_tenant,
    get_outbox_service,
    get_storage,
)
from app.core.config import (
    QUEUE_INSPECT,
    QUEUE_MAINTENANCE,
    TASK_DELIVER_WEBHOOK,
    TASK_INSPECT_DOCUMENT,
    Settings,
)
from app.core.exceptions import (
    ConflictError,
    PayloadTooLargeError,
    StorageError,
    UnsupportedMediaTypeError,
    UploadTimeoutError,
)
from app.core.metrics import UPLOAD_BYTES_TOTAL
from app.core.security import sanitize_filename
from app.database.models import Document, Job, OutboxEvent, Page
from app.database.session import get_async_session
from app.schemas.documents import DocumentUploadResponse
from app.services.admission import AdmissionController, adjust_backlog_counts
from app.services.outbox import OutboxService
from app.services.webhook import validate_webhook_url
from app.storage import StorageBackend

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])
logger = logging.getLogger(__name__)

_CHUNK_SIZE = 65_536
_MAX_NON_FILE_FIELD_BYTES = 65_536
_PDF_MAGIC = b"%PDF-"


async def _stream_multipart_pdf_to_temp(
    request: Request,
    temp_path: Path,
    settings: Settings,
) -> tuple[str, str, int]:
    """Stream multipart request body in 64 KB slices directly into temp_path."""
    content_type = request.headers.get("content-type", "")
    ctype, params = parse_options_header(content_type)
    if ctype != b"multipart/form-data" or b"boundary" not in params:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Expected multipart/form-data request with boundary",
        )
    boundary = params[b"boundary"]

    state: dict[str, Any] = {
        "header_name": b"",
        "header_value": b"",
        "content_disposition": b"",
        "is_target_file": False,
        "non_file_bytes": 0,
        "file_found": False,
        "filename": "document.pdf",
        "file_bytes": 0,
        "magic": bytearray(),
        "pending_chunks": [],
        "hasher": hashlib.sha256(),
    }

    def on_part_begin() -> None:
        state["header_name"] = b""
        state["header_value"] = b""
        state["content_disposition"] = b""
        state["is_target_file"] = False
        state["non_file_bytes"] = 0

    def on_header_field(data: bytes, start: int, end: int) -> None:
        state["header_name"] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        state["header_value"] += data[start:end]

    def on_header_end() -> None:
        field = state["header_name"].lower().strip()
        if field == b"content-disposition":
            state["content_disposition"] = state["header_value"]
        state["header_name"] = b""
        state["header_value"] = b""

    def on_headers_finished() -> None:
        _, disp_params = parse_options_header(state["content_disposition"])
        field_name = disp_params.get(b"name", b"").decode("utf-8", errors="replace")
        has_filename = b"filename" in disp_params
        if field_name == "file" or (not state["file_found"] and has_filename):
            if not state["file_found"]:
                state["file_found"] = True
                state["is_target_file"] = True
                raw_name = disp_params.get(b"filename", b"document.pdf").decode(
                    "utf-8", errors="replace"
                )
                state["filename"] = sanitize_filename(raw_name)

    def on_part_data(data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if not chunk:
            return
        if not state["is_target_file"]:
            state["non_file_bytes"] += len(chunk)
            if state["non_file_bytes"] > _MAX_NON_FILE_FIELD_BYTES:
                raise PayloadTooLargeError("Multipart form field exceeds maximum allowed size")
            return

        new_size = state["file_bytes"] + len(chunk)
        if new_size > settings.MAX_UPLOAD_BYTES:
            raise PayloadTooLargeError(
                f"Uploaded file exceeds MAX_UPLOAD_BYTES ({settings.MAX_UPLOAD_BYTES})"
            )

        magic: bytearray = state["magic"]
        if len(magic) < len(_PDF_MAGIC):
            needed = len(_PDF_MAGIC) - len(magic)
            magic.extend(chunk[:needed])
            if len(magic) == len(_PDF_MAGIC) and bytes(magic) != _PDF_MAGIC:
                raise UnsupportedMediaTypeError("Uploaded file is not a valid PDF (%PDF- missing)")

        state["file_bytes"] = new_size
        state["hasher"].update(chunk)
        state["pending_chunks"].append(bytes(chunk))

    def on_part_end() -> None:
        state["is_target_file"] = False

    def on_end() -> None:
        pass

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": on_part_begin,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_end": on_end,
        },
    )

    temp_path.parent.mkdir(parents=True, exist_ok=True)
    stream_iter = request.stream().__aiter__()
    start_ts = time.monotonic()
    total_streamed_bytes = 0

    def _flush_chunks(fh: Any, chunks: list[bytes]) -> None:
        for buf in chunks:
            fh.write(buf)

    with open(temp_path, "wb") as fh:
        while True:
            elapsed = time.monotonic() - start_ts
            remaining = settings.UPLOAD_TOTAL_TIMEOUT_SEC - elapsed
            if remaining <= 0:
                raise UploadTimeoutError("Upload total timeout exceeded")

            chunk_timeout = min(settings.UPLOAD_CHUNK_TIMEOUT_SEC, remaining)
            try:
                raw_chunk = await asyncio.wait_for(anext(stream_iter), timeout=chunk_timeout)
            except StopAsyncIteration:
                break
            except TimeoutError as exc:
                raise UploadTimeoutError("Upload chunk timeout exceeded") from exc

            if not raw_chunk:
                continue

            total_streamed_bytes += len(raw_chunk)
            elapsed_after = time.monotonic() - start_ts
            if (
                elapsed_after > settings.UPLOAD_RATE_GRACE_SEC
                and (total_streamed_bytes / elapsed_after) < settings.MIN_UPLOAD_RATE_BPS
            ):
                raise UploadTimeoutError("Upload transfer rate below minimum threshold")

            for offset in range(0, len(raw_chunk), _CHUNK_SIZE):
                parser.write(raw_chunk[offset : offset + _CHUNK_SIZE])
                if state["pending_chunks"]:
                    to_write = state["pending_chunks"]
                    state["pending_chunks"] = []
                    await asyncio.to_thread(_flush_chunks, fh, to_write)

        parser.finalize()
        if state["pending_chunks"]:
            to_write = state["pending_chunks"]
            state["pending_chunks"] = []
            await asyncio.to_thread(_flush_chunks, fh, to_write)

    if not state["file_found"]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Missing 'file' multipart field",
        )

    file_bytes = int(state["file_bytes"])
    if file_bytes < len(_PDF_MAGIC) or bytes(state["magic"]) != _PDF_MAGIC:
        raise UnsupportedMediaTypeError("Uploaded file is not a valid PDF (%PDF- missing)")

    return state["filename"], state["hasher"].hexdigest(), file_bytes


@router.post(
    "",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {
                                "type": "string",
                                "format": "binary",
                                "description": "PDF document to inspect and extract",
                            }
                        },
                    }
                }
            },
        }
    },
)
async def upload_document(
    request: Request,
    tenant_id: str = Depends(get_current_tenant),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    reprocess: bool = Query(default=False),
    webhook_url: str | None = Query(default=None),
    admission: AdmissionController = Depends(get_admission_controller),
    storage: StorageBackend = Depends(get_storage),
    outbox: OutboxService = Depends(get_outbox_service),
    settings: Settings = Depends(get_app_settings),
    session: AsyncSession = Depends(get_async_session),
) -> DocumentUploadResponse:
    if idempotency_key is not None:
        if len(idempotency_key) == 0:
            idempotency_key = None
        elif len(idempotency_key) > 128:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency-Key must be <= 128 characters",
            )

    validated_webhook_url: str | None = None
    if webhook_url is not None and webhook_url.strip():
        validated_webhook_url = await asyncio.to_thread(
            validate_webhook_url, webhook_url, settings
        )

    raw_cl = request.headers.get("content-length")
    content_length: int | None = None
    if raw_cl is not None:
        try:
            parsed_cl = int(raw_cl)
            if parsed_cl >= 0:
                content_length = parsed_cl
        except ValueError:
            content_length = None

    # Acquire admission control lease BEFORE reading multipart stream
    lease = await admission.acquire_upload_lease(tenant_id, content_length)
    temp_path = Path(settings.UPLOAD_TEMP_DIR) / f"{uuid4()}.pdf"

    document_id = uuid4()
    storage_key = f"documents/{document_id}/original.pdf"
    staging_inserted = False
    uploaded_to_storage = False
    s3_key_to_delete: str | None = None
    conflict_error: ConflictError | None = None
    response_payload: DocumentUploadResponse | None = None
    new_job_id: UUID | None = None
    new_task_id: str | None = None
    webhook_task_info: tuple[str, str, str, list[str]] | None = None

    try:
        try:
            safe_filename, file_hash, file_bytes = await _stream_multipart_pdf_to_temp(
                request, temp_path, settings
            )
        except Exception:
            UPLOAD_BYTES_TOTAL.labels(outcome="rejected").inc()
            raise

        UPLOAD_BYTES_TOTAL.labels(outcome="received").inc(file_bytes)

        # Step 1: Insert STAGING Document row
        async with session.begin():
            session.add(
                Document(
                    document_id=document_id,
                    filename=safe_filename,
                    file_hash=None,
                    storage_key=storage_key,
                    file_size=0,
                    upload_status="STAGING",
                    is_canonical=False,
                    tenant_id=tenant_id,
                )
            )
        staging_inserted = True

        # Step 2: Upload temp PDF to S3/object storage
        try:
            await asyncio.to_thread(
                storage.upload_file, storage_key, temp_path, "application/pdf"
            )
            uploaded_to_storage = True
            # Step 3: Verify exact uploaded size via head_object
            verified_size = await asyncio.to_thread(storage.head_object, storage_key)
            if verified_size != file_bytes:
                raise StorageError("Uploaded PDF verification failed (size mismatch)")
        except Exception as exc:
            async with session.begin():
                await session.execute(
                    update(Document)
                    .where(Document.document_id == document_id)
                    .values(upload_status="FAILED", file_hash=file_hash, file_size=file_bytes)
                )
            if uploaded_to_storage:
                try:
                    await asyncio.to_thread(storage.delete_object, storage_key)
                except Exception:
                    pass
            if isinstance(exc, StorageError):
                raise
            raise StorageError(f"Failed storing PDF: {exc}") from exc

        # Step 4: Single atomic DB transaction for idempotency, dedup, coalescing, and outbox
        now = datetime.now(UTC)
        async with session.begin():
            staging_res = await session.execute(
                select(Document).where(Document.document_id == document_id).with_for_update()
            )
            staging_doc = staging_res.scalar_one()

            # 4a. Idempotency-Key lock & lookup
            if idempotency_key is not None:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": f"idem:{tenant_id}:{idempotency_key}"},
                )
                idem_res = await session.execute(
                    select(Job, Document)
                    .join(Document, Job.document_id == Document.document_id)
                    .where(
                        Job.tenant_id == tenant_id,
                        Job.idempotency_key == idempotency_key,
                    )
                    .limit(1)
                )
                idem_row = idem_res.first()
                if idem_row is not None:
                    existing_job, existing_doc = idem_row
                    s3_key_to_delete = storage_key
                    staging_doc.file_hash = file_hash
                    staging_doc.file_size = file_bytes
                    if existing_doc.file_hash == file_hash:
                        staging_doc.upload_status = "DEDUPLICATED"
                        response_payload = DocumentUploadResponse(
                            job_id=existing_job.job_id,
                            document_id=existing_job.document_id,
                            status=existing_job.status,
                            deduplicated=False,
                            coalesced=False,
                            status_url=f"/api/v1/jobs/{existing_job.job_id}",
                        )
                    else:
                        staging_doc.upload_status = "FAILED"
                        conflict_error = ConflictError(
                            "Idempotency-Key already used with a different document"
                        )

            # 4b. Content deduplication & in-flight coalescing
            if response_payload is None and conflict_error is None:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": f"{tenant_id}:{file_hash}"},
                )

                if not reprocess:
                    canon_doc_res = await session.execute(
                        select(Document)
                        .where(
                            Document.tenant_id == tenant_id,
                            Document.file_hash == file_hash,
                            Document.upload_status == "ACTIVE",
                            Document.is_canonical.is_(True),
                        )
                        .with_for_update()
                    )
                    canon_doc = canon_doc_res.scalar_one_or_none()
                    if canon_doc is not None:
                        canon_job_res = await session.execute(
                            select(Job)
                            .where(
                                Job.document_id == canon_doc.document_id,
                                Job.status != "WAITING_DEDUP",
                                Job.parent_job_id.is_(None),
                            )
                            .order_by(Job.created_at.desc())
                            .limit(1)
                            .with_for_update()
                        )
                        canon_job = canon_job_res.scalar_one_or_none()
                        if canon_job is not None and canon_job.status == "COMPLETED":
                            staging_doc.upload_status = "DEDUPLICATED"
                            staging_doc.file_hash = file_hash
                            staging_doc.file_size = file_bytes
                            s3_key_to_delete = storage_key

                            cloned_job_id = uuid4()
                            session.add(
                                Job(
                                    job_id=cloned_job_id,
                                    document_id=canon_doc.document_id,
                                    tenant_id=tenant_id,
                                    idempotency_key=idempotency_key,
                                    status="COMPLETED",
                                    reused_from_job_id=canon_job.job_id,
                                    total_pages=canon_job.total_pages,
                                    completed_pages=canon_job.completed_pages,
                                    failed_pages=canon_job.failed_pages,
                                    started_at=canon_job.started_at,
                                    completed_at=now,
                                    webhook_url=validated_webhook_url,
                                    webhook_status="PENDING" if validated_webhook_url else None,
                                    retention_expiry=now
                                    + timedelta(days=settings.RETENTION_EXTRACTED_TEXT_DAYS),
                                )
                            )
                            await session.flush()

                            if validated_webhook_url is not None:
                                wh_task_id = f"webhook:{cloned_job_id}"
                                session.add(
                                    OutboxEvent(
                                        deterministic_task_id=wh_task_id,
                                        aggregate_id=cloned_job_id,
                                        event_type="JOB_WEBHOOK_REQUESTED",
                                        payload={
                                            "task_name": TASK_DELIVER_WEBHOOK,
                                            "queue": QUEUE_MAINTENANCE,
                                            "args": [str(cloned_job_id)],
                                            "job_id": str(cloned_job_id),
                                        },
                                        status="PENDING",
                                    )
                                )
                                webhook_task_info = (
                                    wh_task_id,
                                    TASK_DELIVER_WEBHOOK,
                                    QUEUE_MAINTENANCE,
                                    [str(cloned_job_id)],
                                )

                            canon_pages_res = await session.execute(
                                select(Page)
                                .where(Page.job_id == canon_job.job_id)
                                .order_by(Page.page_number.asc())
                            )
                            for src_page in canon_pages_res.scalars():
                                session.add(
                                    Page(
                                        page_id=uuid4(),
                                        job_id=cloned_job_id,
                                        page_number=src_page.page_number,
                                        classification=src_page.classification,
                                        extraction_method=src_page.extraction_method,
                                        execution_device=src_page.execution_device,
                                        status=src_page.status,
                                        extracted_text=src_page.extracted_text,
                                        extraction_metadata=src_page.extraction_metadata,
                                        confidence_score=src_page.confidence_score,
                                        image_storage_key=None,
                                        attempt_count=0,
                                        error_message=src_page.error_message,
                                        processing_duration_ms=src_page.processing_duration_ms,
                                    )
                                )

                            response_payload = DocumentUploadResponse(
                                job_id=cloned_job_id,
                                document_id=canon_doc.document_id,
                                status="COMPLETED",
                                deduplicated=True,
                                coalesced=False,
                                status_url=f"/api/v1/jobs/{cloned_job_id}",
                            )
                        elif canon_job is not None and canon_job.status in (
                            "PENDING",
                            "INSPECTING",
                            "PROCESSING",
                        ):
                            staging_doc.upload_status = "DEDUPLICATED"
                            staging_doc.file_hash = file_hash
                            staging_doc.file_size = file_bytes
                            s3_key_to_delete = storage_key

                            follower_job_id = uuid4()
                            session.add(
                                Job(
                                    job_id=follower_job_id,
                                    document_id=canon_doc.document_id,
                                    tenant_id=tenant_id,
                                    idempotency_key=idempotency_key,
                                    status="WAITING_DEDUP",
                                    parent_job_id=canon_job.job_id,
                                    webhook_url=validated_webhook_url,
                                    webhook_status="PENDING" if validated_webhook_url else None,
                                    retention_expiry=now
                                    + timedelta(days=settings.RETENTION_EXTRACTED_TEXT_DAYS),
                                )
                            )
                            response_payload = DocumentUploadResponse(
                                job_id=follower_job_id,
                                document_id=canon_doc.document_id,
                                status="WAITING_DEDUP",
                                deduplicated=False,
                                coalesced=True,
                                status_url=f"/api/v1/jobs/{follower_job_id}",
                            )
                        else:
                            # Superseded FAILED / PARTIALLY_COMPLETED (or orphaned canonical doc)
                            await session.execute(
                                update(Document)
                                .where(Document.document_id == canon_doc.document_id)
                                .values(is_canonical=False)
                            )
                            await session.flush()

            # 4c. Promote staging document & insert new PENDING Job + OutboxEvent
            if response_payload is None and conflict_error is None:
                staging_doc.upload_status = "ACTIVE"
                staging_doc.is_canonical = not reprocess
                staging_doc.file_hash = file_hash
                staging_doc.file_size = file_bytes
                staging_doc.retention_expiry = now + timedelta(
                    days=settings.RETENTION_ORIGINAL_PDF_DAYS
                )

                new_job_id = uuid4()
                new_task_id = f"inspect:{new_job_id}"
                session.add(
                    Job(
                        job_id=new_job_id,
                        document_id=document_id,
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        status="PENDING",
                        webhook_url=validated_webhook_url,
                        webhook_status="PENDING" if validated_webhook_url else None,
                        retention_expiry=now
                        + timedelta(days=settings.RETENTION_EXTRACTED_TEXT_DAYS),
                    )
                )
                await session.flush()

                session.add(
                    OutboxEvent(
                        deterministic_task_id=new_task_id,
                        aggregate_id=new_job_id,
                        event_type="JOB_INSPECT_REQUESTED",
                        payload={
                            "task_name": TASK_INSPECT_DOCUMENT,
                            "queue": QUEUE_INSPECT,
                            "args": [str(new_job_id)],
                            "job_id": str(new_job_id),
                        },
                        status="PENDING",
                    )
                )
                response_payload = DocumentUploadResponse(
                    job_id=new_job_id,
                    document_id=document_id,
                    status="PENDING",
                    deduplicated=False,
                    coalesced=False,
                    status_url=f"/api/v1/jobs/{new_job_id}",
                )

        # Post-commit S3 cleanup for dedup/idempotency/409
        if s3_key_to_delete is not None:
            try:
                await asyncio.to_thread(storage.delete_object, s3_key_to_delete)
            except Exception as exc:
                logger.warning(
                    "Failed deleting redundant staging object %s: %s", s3_key_to_delete, exc
                )

        if conflict_error is not None:
            raise conflict_error

        # Step 5: Best-effort immediate outbox publish + backlog counter update
        if webhook_task_info is not None:
            wh_tid, wh_tname, wh_queue, wh_args = webhook_task_info
            wh_pub = await asyncio.to_thread(
                outbox.publish_event, wh_tid, wh_tname, wh_queue, wh_args
            )
            if wh_pub:
                try:
                    async with session.begin():
                        await session.execute(
                            update(OutboxEvent)
                            .where(OutboxEvent.deterministic_task_id == wh_tid)
                            .values(status="PUBLISHED", published_at=datetime.now(UTC))
                        )
                except Exception as exc:
                    logger.warning("Failed marking webhook outbox %s PUBLISHED: %s", wh_tid, exc)

        if new_job_id is not None and new_task_id is not None:
            published = await asyncio.to_thread(
                outbox.publish_event,
                new_task_id,
                TASK_INSPECT_DOCUMENT,
                QUEUE_INSPECT,
                [str(new_job_id)],
            )
            if published:
                try:
                    async with session.begin():
                        await session.execute(
                            update(OutboxEvent)
                            .where(OutboxEvent.deterministic_task_id == new_task_id)
                            .values(status="PUBLISHED", published_at=datetime.now(UTC))
                        )
                except Exception as exc:
                    logger.warning(
                        "Failed marking outbox event %s PUBLISHED: %s", new_task_id, exc
                    )

            await adjust_backlog_counts(
                admission.redis_client,
                jobs_delta=1,
                settings=settings,
            )

        assert response_payload is not None
        return response_payload
    except Exception:
        if staging_inserted and response_payload is None and conflict_error is None:
            try:
                if session.in_transaction():
                    await session.rollback()
                async with session.begin():
                    await session.execute(
                        update(Document)
                        .where(
                            Document.document_id == document_id,
                            Document.upload_status == "STAGING",
                        )
                        .values(upload_status="FAILED")
                    )
            except Exception:
                pass
        raise
    finally:
        temp_path.unlink(missing_ok=True)
        await admission.release_upload_lease(lease)
