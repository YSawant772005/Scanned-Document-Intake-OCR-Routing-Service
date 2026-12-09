from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


class JobStatusResponse(BaseModel):
    job_id: UUID
    document_id: UUID
    status: str
    total_pages: int
    completed_pages: int
    pending_pages: int
    failed_pages: int
    progress_percent: float
    error_message: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class PageResultItem(BaseModel):
    page_number: int
    classification: str
    extraction_method: str | None = None
    execution_device: str
    status: str
    extracted_text: str | None = None
    extraction_metadata: dict[str, Any] | None = None
    confidence_score: float | None = None
    processing_duration_ms: int | None = None
    error_message: str | None = None


class JobResultResponse(BaseModel):
    document_id: UUID
    filename: str
    job_id: UUID
    status: str
    total_pages: int
    page: int
    page_size: int
    total_items: int
    total_pages_pagination: int
    pages: list[PageResultItem]


class JobSummaryItem(BaseModel):
    job_id: UUID
    document_id: UUID
    filename: str
    status: str
    total_pages: int
    completed_pages: int
    failed_pages: int
    progress_percent: float
    created_at: datetime
    completed_at: datetime | None = None


class JobListResponse(BaseModel):
    items: list[JobSummaryItem]
    total: int
    limit: int
    offset: int
