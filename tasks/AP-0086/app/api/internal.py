from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings, get_storage, require_gpu_signer
from app.core.config import Settings
from app.database.models import Page, ProcessingAttempt
from app.database.session import get_async_session
from app.schemas.internal import (
    GPUPresignGrantedItem,
    GPUPresignRequest,
    GPUPresignResponse,
)
from app.storage import StorageBackend

router = APIRouter(prefix="/internal/v1/gpu", tags=["internal"])

_SKIP_STATUSES = frozenset({"COMPLETED", "FAILED"})


@router.post("/presign", response_model=GPUPresignResponse)
async def presign_gpu_pages(
    payload: GPUPresignRequest,
    _: None = Depends(require_gpu_signer),
    settings: Settings = Depends(get_app_settings),
    storage: StorageBackend = Depends(get_storage),
    session: AsyncSession = Depends(get_async_session),
) -> GPUPresignResponse:
    if not payload.items:
        return GPUPresignResponse(granted=[], skipped_page_ids=[])

    requested_ids = sorted({item.page_id for item in payload.items})
    now = datetime.now(UTC)
    lease_expires = now + timedelta(seconds=payload.lease_seconds)

    claimed: list[tuple[UUID, UUID, str]] = []
    skipped_page_ids: list[UUID] = []

    async with session.begin():
        res = await session.execute(
            select(Page)
            .where(Page.page_id.in_(requested_ids))
            .order_by(Page.page_id.asc())
            .with_for_update()
        )
        pages_by_id = {p.page_id: p for p in res.scalars()}

        for item in payload.items:
            page_row = pages_by_id.get(item.page_id)
            if page_row is None:
                skipped_page_ids.append(item.page_id)
                continue

            if (
                page_row.status in _SKIP_STATUSES
                or page_row.attempt_count > settings.MAX_GPU_RETRIES
            ):
                skipped_page_ids.append(item.page_id)
                continue

            storage_key = page_row.image_storage_key or item.image_storage_key
            if not storage_key:
                skipped_page_ids.append(item.page_id)
                continue

            page_row.status = "PROCESSING"
            page_row.worker_lease_expires_at = lease_expires
            page_row.attempt_count += 1

            attempt_token = uuid4()
            session.add(
                ProcessingAttempt(
                    attempt_token=attempt_token,
                    page_id=page_row.page_id,
                    worker_type="GPU_OCR",
                    worker_id=payload.worker_id,
                    attempt_number=page_row.attempt_count,
                    status="STARTED",
                    started_at=now,
                )
            )
            claimed.append((page_row.page_id, attempt_token, storage_key))

    granted: list[GPUPresignGrantedItem] = []
    for page_id, attempt_token, storage_key in claimed:
        url = await asyncio.to_thread(
            storage.generate_presigned_get_url,
            storage_key,
            settings.PRESIGN_TTL_SECONDS,
        )
        granted.append(
            GPUPresignGrantedItem(
                page_id=page_id,
                attempt_token=attempt_token,
                presigned_url=url,
                image_storage_key=storage_key,
            )
        )

    return GPUPresignResponse(granted=granted, skipped_page_ids=skipped_page_ids)
