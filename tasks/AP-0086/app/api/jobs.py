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
