from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field


class GPUPresignItemRequest(BaseModel):
    page_id: UUID
    image_storage_key: str = Field(..., min_length=1, max_length=512)


class GPUPresignRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    items: list[GPUPresignItemRequest]
    lease_seconds: int = Field(default=300, ge=30, le=3600)


class GPUPresignGrantedItem(BaseModel):
    page_id: UUID
    attempt_token: UUID
    presigned_url: str
    image_storage_key: str


class GPUPresignResponse(BaseModel):
    granted: list[GPUPresignGrantedItem]
    skipped_page_ids: list[UUID]
