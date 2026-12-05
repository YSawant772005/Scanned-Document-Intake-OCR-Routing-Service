from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel


class DocumentUploadResponse(BaseModel):
    job_id: UUID
    document_id: UUID
    status: str
    deduplicated: bool
    coalesced: bool
    status_url: str
