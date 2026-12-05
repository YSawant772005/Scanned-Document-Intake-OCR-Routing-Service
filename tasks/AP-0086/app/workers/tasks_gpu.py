from __future__ import annotations

import hashlib
import logging
from typing import Any

import httpx
from celery.exceptions import MaxRetriesExceededError

from app.core.config import (
    QUEUE_GPU_OCR,
    QUEUE_PERSIST,
    TASK_GPU_OCR,
    TASK_PERSIST_OCR,
    Settings,
    get_settings,
)
from app.core.exceptions import OCRExecutionError
from app.core.metrics import OCR_CONFIDENCE
from app.services.ocr_engine import OCRPageOutput, get_ocr_provider
from app.services.preprocessor import preprocess_image_if_needed
from app.workers.celery_app import celery_app, compute_retry_countdown

logger = logging.getLogger(__name__)


class _TransientGPUError(Exception):
    """Internal marker for transient HTTP/presign/download errors."""


def _primary_gpu_signer_token(settings: Settings) -> str:
    for tok in settings.GPU_SIGNER_TOKENS.split(","):
        cleaned = tok.strip()
        if cleaned:
            return cleaned
    return ""


def _build_failed_result(
    item: dict[str, Any],
    error_message: str,
    *,
    attempt_token: str | None = None,
    execution_device: str = "none",
) -> dict[str, Any]:
    return {
        "page_id": str(item["page_id"]),
        "page_number": int(item.get("page_number", 0)),
        "attempt_token": attempt_token,
        "classification": str(item.get("classification", "SCANNED")),
        "image_storage_key": item.get("image_storage_key"),
        "status": "FAILED",
        "text": None,
        "segments": [],
        "confidence_score": None,
        "execution_device": execution_device,
        "extraction_method": None,
        "duration_ms": None,
        "error_message": error_message[:2000],
    }


def _build_success_result(
    item: dict[str, Any],
    attempt_token: str,
    output: OCRPageOutput,
) -> dict[str, Any]:
    return {
        "page_id": str(item["page_id"]),
        "page_number": int(item.get("page_number", 0)),
        "attempt_token": attempt_token,
        "classification": str(item.get("classification", "SCANNED")),
        "image_storage_key": item.get("image_storage_key"),
        "status": "SUCCEEDED",
        "text": output.text,
        "segments": output.segments,
        "confidence_score": output.confidence_score,
        "execution_device": output.execution_device,
        "extraction_method": output.extraction_method,
        "duration_ms": output.duration_ms,
        "error_message": None,
    }


def _dispatch_persist(job_id: str, results: list[dict[str, Any]]) -> None:
    if not results:
        return
    celery_app.send_task(
        TASK_PERSIST_OCR,
        args=[job_id, results],
        queue=QUEUE_PERSIST,
    )


@celery_app.task(
    name=TASK_GPU_OCR,
    bind=True,
    queue=QUEUE_GPU_OCR,
    max_retries=10,
    soft_time_limit=240,
    time_limit=300,
)
def run_gpu_ocr_batch(self: Any, job_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    settings = get_settings()
    if not items:
        return {"status": "empty", "job_id": job_id, "count": 0}

    worker_id = str(getattr(self.request, "hostname", None) or "worker-gpu")
    presign_url = f"{settings.INTERNAL_API_BASE_URL.rstrip('/')}/internal/v1/gpu/presign"
    signer_token = _primary_gpu_signer_token(settings)
    items_by_page_id = {str(item["page_id"]): item for item in items}

    persist_results: list[dict[str, Any]] = []
    ready_for_ocr: list[tuple[dict[str, Any], str, bytes]] = []
    granted_tokens: dict[str, str] = {}

    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
            try:
                presign_resp = client.post(
                    presign_url,
                    headers={"X-GPU-Signer-Token": signer_token},
                    json={
                        "worker_id": worker_id,
                        "lease_seconds": settings.WORKER_LEASE_SECONDS,
                        "items": [
                            {
                                "page_id": str(item["page_id"]),
                                "image_storage_key": str(item["image_storage_key"]),
                            }
                            for item in items
                        ],
                    },
                )
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                raise _TransientGPUError(f"Presign request failed: {exc}") from exc

            if presign_resp.status_code >= 500 or presign_resp.status_code == 429:
                raise _TransientGPUError(
                    f"Presign service returned HTTP {presign_resp.status_code}"
                )
            if presign_resp.status_code >= 400:
                failed = [
                    _build_failed_result(
                        item, f"Presign rejected with HTTP {presign_resp.status_code}"
                    )
                    for item in items
                ]
                _dispatch_persist(job_id, failed)
                return {"status": "presign_rejected", "job_id": job_id, "count": len(failed)}

            presign_data = presign_resp.json()
            skipped_ids = {str(pid) for pid in presign_data.get("skipped_page_ids", [])}
            granted_list = [
                g
                for g in presign_data.get("granted", [])
                if str(g.get("page_id")) not in skipped_ids
            ]

            if not granted_list:
                return {"status": "all_skipped", "job_id": job_id, "count": 0}

            for entry in granted_list:
                granted_tokens[str(entry["page_id"])] = str(entry["attempt_token"])

            for entry in granted_list:
                page_id_str = str(entry["page_id"])
                attempt_token = str(entry["attempt_token"])
                url = str(entry["presigned_url"])
                item = items_by_page_id.get(
                    page_id_str,
                    {
                        "page_id": page_id_str,
                        "page_number": 0,
                        "image_storage_key": entry.get("image_storage_key"),
                        "classification": "SCANNED",
                    },
                )

                try:
                    dl_resp = client.get(url)
                except (httpx.TimeoutException, httpx.RequestError) as exc:
                    raise _TransientGPUError(
                        f"Image download failed for page {page_id_str}: {exc}"
                    ) from exc

                if (
                    dl_resp.status_code >= 500
                    or dl_resp.status_code == 429
                    or dl_resp.status_code == 403
                ):
                    raise _TransientGPUError(
                        f"Image download returned HTTP {dl_resp.status_code} for {page_id_str}"
                    )
                if dl_resp.status_code >= 400:
                    persist_results.append(
                        _build_failed_result(
                            item,
                            f"Image download returned HTTP {dl_resp.status_code}",
                            attempt_token=attempt_token,
                        )
                    )
                    continue

                raw_png = dl_resp.content
                expected_sha = str(item.get("image_sha256") or "").strip().lower()
                if expected_sha:
                    actual_sha = hashlib.sha256(raw_png).hexdigest().lower()
                    if actual_sha != expected_sha:
                        persist_results.append(
                            _build_failed_result(
                                item,
                                "Downloaded PNG failed SHA-256 verification",
                                attempt_token=attempt_token,
                            )
                        )
                        continue

                processed_png, _diag = preprocess_image_if_needed(
                    raw_png, enabled=settings.PREPROCESS_ENABLED
                )
                ready_for_ocr.append((item, attempt_token, processed_png))

        if ready_for_ocr:
            provider = get_ocr_provider(settings)
            images = [entry[2] for entry in ready_for_ocr]
            try:
                outputs = provider.run_batch(images)
                if len(outputs) != len(ready_for_ocr):
                    raise OCRExecutionError(
                        f"OCR output count {len(outputs)} != batch size {len(ready_for_ocr)}"
                    )
                for (item, attempt_token, _png), output in zip(ready_for_ocr, outputs, strict=True):
                    OCR_CONFIDENCE.labels(execution_device=output.execution_device).observe(
                        output.confidence_score
                    )
                    persist_results.append(_build_success_result(item, attempt_token, output))
            except OCRExecutionError as batch_exc:
                if len(ready_for_ocr) == 1:
                    item, attempt_token, _png = ready_for_ocr[0]
                    persist_results.append(
                        _build_failed_result(
                            item,
                            str(batch_exc),
                            attempt_token=attempt_token,
                            execution_device=provider.execution_device,
                        )
                    )
                else:
                    # Isolate faulty single image inside multi-page batch
                    for item, attempt_token, img_bytes in ready_for_ocr:
                        try:
                            single_out = provider.run_batch([img_bytes])[0]
                            OCR_CONFIDENCE.labels(
                                execution_device=single_out.execution_device
                            ).observe(single_out.confidence_score)
                            persist_results.append(
                                _build_success_result(item, attempt_token, single_out)
                            )
                        except OCRExecutionError as single_exc:
                            persist_results.append(
                                _build_failed_result(
                                    item,
                                    str(single_exc),
                                    attempt_token=attempt_token,
                                    execution_device=provider.execution_device,
                                )
                            )

        _dispatch_persist(job_id, persist_results)
        return {"status": "dispatched", "job_id": job_id, "count": len(persist_results)}

    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0))
        if retries < settings.MAX_GPU_RETRIES:
            countdown = compute_retry_countdown(retries)
            logger.warning(
                "GPU batch failed transiently for job %s (retry %s/%s): %s",
                job_id,
                retries + 1,
                settings.MAX_GPU_RETRIES,
                exc,
            )
            try:
                raise self.retry(
                    exc=exc,
                    countdown=countdown,
                    max_retries=settings.MAX_GPU_RETRIES,
                )
            except MaxRetriesExceededError:
                pass

        # Exhausted retries: dispatch FAILED persist payload before exiting
        failed_payload: list[dict[str, Any]] = list(persist_results)
        already_accounted = {str(r["page_id"]) for r in failed_payload}
        for item in items:
            pid = str(item["page_id"])
            if pid in already_accounted:
                continue
            failed_payload.append(
                _build_failed_result(
                    item,
                    f"GPU batch exhausted retries: {exc}",
                    attempt_token=granted_tokens.get(pid),
                )
            )
        _dispatch_persist(job_id, failed_payload)
        return {"status": "FAILED", "job_id": job_id, "count": len(failed_payload)}
