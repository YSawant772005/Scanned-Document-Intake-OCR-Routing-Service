from __future__ import annotations

import math
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_tenant
from app.core.exceptions import ConflictError, NotFoundError
from app.database.models import Document, Job, Page
from app.database.session import get_async_session
from app.schemas.jobs import (
    JobListResponse,
    JobResultResponse,
    JobStatusResponse,
    JobSummaryItem,
    PageResultItem,
)

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

_TERMINAL_JOB_STATUSES = frozenset({"COMPLETED", "PARTIALLY_COMPLETED", "FAILED"})


@router.get("", response_model=JobListResponse)
async def list_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    tenant_id: str = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_async_session),
) -> JobListResponse:
    total_res = await session.execute(
        select(func.count()).select_from(Job).where(Job.tenant_id == tenant_id)
    )
    total = int(total_res.scalar_one())

    rows_res = await session.execute(
        select(Job, Document.filename)
        .join(Document, Job.document_id == Document.document_id)
        .where(Job.tenant_id == tenant_id)
        .order_by(Job.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    items: list[JobSummaryItem] = []
    for job, filename in rows_res.all():
        if job.total_pages > 0:
            done_pages = job.completed_pages + job.failed_pages
            progress = round((done_pages / job.total_pages) * 100.0, 2)
        elif job.status in _TERMINAL_JOB_STATUSES:
            progress = 100.0
        else:
            progress = 0.0
        items.append(
            JobSummaryItem(
                job_id=job.job_id,
                document_id=job.document_id,
                filename=filename,
                status=job.status,
                total_pages=job.total_pages,
                completed_pages=job.completed_pages,
                failed_pages=job.failed_pages,
                progress_percent=progress,
                created_at=job.created_at,
                completed_at=job.completed_at,
            )
        )

    return JobListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{job_id}", response_model=JobStatusResponse)
async def get_job_status(
    job_id: UUID,
    tenant_id: str = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_async_session),
) -> JobStatusResponse:
    res = await session.execute(
        select(Job).where(Job.job_id == job_id, Job.tenant_id == tenant_id)
    )
    job = res.scalar_one_or_none()
    if job is None:
        raise NotFoundError(f"Job '{job_id}' not found")

    pending_pages = max(0, job.total_pages - job.completed_pages - job.failed_pages)
    if job.total_pages > 0:
        progress_percent = round(
            ((job.completed_pages + job.failed_pages) / job.total_pages) * 100.0, 2
        )
    elif job.status in _TERMINAL_JOB_STATUSES:
        progress_percent = 100.0
    else:
        progress_percent = 0.0

    return JobStatusResponse(
        job_id=job.job_id,
        document_id=job.document_id,
        status=job.status,
        total_pages=job.total_pages,
        completed_pages=job.completed_pages,
        pending_pages=pending_pages,
        failed_pages=job.failed_pages,
        progress_percent=progress_percent,
        error_message=job.error_message,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


@router.get("/{job_id}/result", response_model=JobResultResponse)
async def get_job_result(
    job_id: UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    include_partial: bool = Query(default=False),
    tenant_id: str = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_async_session),
) -> JobResultResponse:
    res = await session.execute(
        select(Job, Document.filename)
        .join(Document, Job.document_id == Document.document_id)
        .where(Job.job_id == job_id, Job.tenant_id == tenant_id)
    )
    row = res.first()
    if row is None:
        raise NotFoundError(f"Job '{job_id}' not found")

    job, filename = row
    if job.status not in _TERMINAL_JOB_STATUSES and not (
        include_partial and job.status == "PROCESSING"
    ):
        raise ConflictError(f"Job '{job_id}' results are not ready (status={job.status})")

    total_items_res = await session.execute(
        select(func.count()).select_from(Page).where(Page.job_id == job.job_id)
    )
    total_items = int(total_items_res.scalar_one())
    total_pages_pagination = math.ceil(total_items / page_size) if total_items > 0 else 0

    offset = (page - 1) * page_size
    pages_res = await session.execute(
        select(Page)
        .where(Page.job_id == job.job_id)
        .order_by(Page.page_number.asc())
        .offset(offset)
        .limit(page_size)
    )
    page_rows = list(pages_res.scalars())

    items = [
        PageResultItem(
            page_number=p.page_number,
            classification=p.classification,
            extraction_method=p.extraction_method,
            execution_device=p.execution_device,
            status=p.status,
            extracted_text=p.extracted_text,
            extraction_metadata=p.extraction_metadata,
            confidence_score=p.confidence_score,
            processing_duration_ms=p.processing_duration_ms,
            error_message=p.error_message,
        )
        for p in page_rows
    ]

    return JobResultResponse(
        document_id=job.document_id,
        filename=filename,
        job_id=job.job_id,
        status=job.status,
        total_pages=job.total_pages,
        page=page,
        page_size=page_size,
        total_items=total_items,
        total_pages_pagination=total_pages_pagination,
        pages=items,
    )


import asyncio  # noqa: E402
import json  # noqa: E402
from typing import Literal  # noqa: E402

import fitz  # noqa: E402
from fastapi.responses import Response  # noqa: E402

from app.api.deps import get_storage  # noqa: E402
from app.core.security import sanitize_filename  # noqa: E402
from app.services.cpu_extractor import render_page_to_png  # noqa: E402
from app.storage.base import StorageBackend  # noqa: E402


def _render_pdf_preview_png_sync(pdf_bytes: bytes, page_number: int, dpi: int) -> bytes:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if page_number < 1 or page_number > doc.page_count:
            raise NotFoundError(f"Page {page_number} not found in PDF (pages={doc.page_count})")
        png_bytes, _sha = render_page_to_png(
            doc,
            page_number=page_number,
            dpi=dpi,
            max_render_pixels=2_000_000,
        )
        return png_bytes
    finally:
        doc.close()


@router.get("/{job_id}/pages/{page_number}/preview")
async def get_job_page_preview(
    job_id: UUID,
    page_number: int,
    dpi: int = Query(default=150, ge=72, le=300),
    tenant_id: str = Depends(get_current_tenant),
    storage: StorageBackend = Depends(get_storage),
    session: AsyncSession = Depends(get_async_session),
) -> Response:
    if page_number < 1:
        raise NotFoundError(f"Page {page_number} not found")

    res = await session.execute(
        select(Job, Document)
        .join(Document, Job.document_id == Document.document_id)
        .where(Job.job_id == job_id, Job.tenant_id == tenant_id)
    )
    row = res.first()
    if row is None:
        raise NotFoundError(f"Job '{job_id}' not found")

    _job, doc = row
    if not doc.storage_key or doc.upload_status == "PURGED":
        raise NotFoundError(f"Original PDF for job '{job_id}' is no longer available")

    pdf_bytes = await asyncio.to_thread(storage.download_bytes, doc.storage_key)
    png_bytes = await asyncio.to_thread(_render_pdf_preview_png_sync, pdf_bytes, page_number, dpi)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/{job_id}/export")
async def export_job_result(
    job_id: UUID,
    format: Literal["txt", "json"] = Query(default="txt"),
    include_partial: bool = Query(default=False),
    tenant_id: str = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_async_session),
) -> Response:
    res = await session.execute(
        select(Job, Document.filename)
        .join(Document, Job.document_id == Document.document_id)
        .where(Job.job_id == job_id, Job.tenant_id == tenant_id)
    )
    row = res.first()
    if row is None:
        raise NotFoundError(f"Job '{job_id}' not found")

    job, filename = row
    if job.status not in _TERMINAL_JOB_STATUSES and not (
        include_partial and job.status == "PROCESSING"
    ):
        raise ConflictError(f"Job '{job_id}' results are not ready (status={job.status})")

    pages_res = await session.execute(
        select(Page).where(Page.job_id == job.job_id).order_by(Page.page_number.asc())
    )
    page_rows = list(pages_res.scalars())

    safe_name = sanitize_filename(filename)
    stem = safe_name[:-4] if safe_name.lower().endswith(".pdf") else safe_name
    stem = stem or f"job_{job_id}"

    if format == "json":
        payload = {
            "document_id": str(job.document_id),
            "filename": filename,
            "job_id": str(job.job_id),
            "status": job.status,
            "total_pages": job.total_pages,
            "completed_pages": job.completed_pages,
            "failed_pages": job.failed_pages,
            "pages": [
                {
                    "page_number": p.page_number,
                    "classification": p.classification,
                    "extraction_method": p.extraction_method,
                    "execution_device": p.execution_device,
                    "status": p.status,
                    "confidence_score": p.confidence_score,
                    "processing_duration_ms": p.processing_duration_ms,
                    "extracted_text": p.extracted_text,
                    "extraction_metadata": p.extraction_metadata,
                    "error_message": p.error_message,
                }
                for p in page_rows
            ],
        }
        return Response(
            content=json.dumps(payload, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{stem}.json"'},
        )

    blocks = []
    for p in page_rows:
        header = (
            f"=== Page {p.page_number} | {p.classification} | "
            f"{p.extraction_method or p.status} ({p.execution_device}) ==="
        )
        body = p.extracted_text or (
            "[BLANK PAGE]" if p.classification == "BLANK" else (p.error_message or "")
        )
        blocks.append(f"{header}\n{body}")

    txt_content = "\n\n".join(blocks) + ("\n" if blocks else "")
    return Response(
        content=txt_content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}.txt"'},
    )
