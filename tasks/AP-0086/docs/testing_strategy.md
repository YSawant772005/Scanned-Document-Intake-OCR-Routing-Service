# Testing Strategy (`docs/testing_strategy.md`)

AP-0086 uses a five-layer verification pyramid designed to validate functional correctness, engineering rule compliance, chaos/fault recovery, empirical accuracy, and backpressure behavior under burst load.

---

## 1. Unit Tests (`tests/unit/`, Host Runnable, Zero Docker)
Run via `.venv\Scripts\python.exe -m pytest tests/unit -v`:
- **PDF Inspection & Validation (`test_pdf_inspector.py`)**: Multi-signal classification (`BLANK`, `DIGITAL`, `SCANNED`, `UNCERTAIN` for mixed text+image, low alnum, broken-font mojibake `\ufffd`/control glyphs) plus `PDFValidationError` guards (missing file, corrupt stream, encrypted PDF, `> MAX_PDF_PAGES`, dimension bomb).
- **CPU Extraction & Conditional Preprocessing (`test_cpu_extractor_and_preprocessor.py`)**: Reading-order text extraction, `render_page_to_png` DPI clamp (`<= MAX_RENDER_PIXELS`), and conditional OpenCV contrast/deskew skipping crisp images.
- **Auditable Dual-Source Merge (`test_text_merger.py`)**: Rule 10 dual-source preservation (`embedded_text`, `ocr_text`, segments, `overlap_flags`), normalized bbox comparison (`embedded_page_size` vs `ocr_image_size`), reading-order composition, and broken-font OCR supplementation.
- **OCR Engine & Rule 4 Isolation (`test_ocr_engine.py`)**: `MockOCRProvider` simulated CUDA OOM recursive batch-halving + `GPU_OOM_TOTAL` + single-image `OCRExecutionError`; mocked `RapidOCRProvider` (`cpu`) and `PaddleOCRProvider` (`cuda:0` vs `cpu` fallback); AST & `requirements-gpu.txt` verification that `tasks_gpu.py` holds zero DB/S3 imports.
- **Security & Log Redaction (`test_security_and_logging.py`)**: Constant-time Bearer token auth & rotation, `X-GPU-Signer-Token` verification, `sanitize_filename`, and `structlog` secret/presigned-URL/text redaction.
- **Atomic Admission Control (`test_admission.py`)**: Concurrent `asyncio.gather` bursts proving `MAX_INFLIGHT_UPLOADS` and `MAX_TEMP_DISK_BYTES` are never exceeded, `429` rate limiting, `503` hysteresis latching/clearing, and Redis-down serialized PostgreSQL `admission_state` fallback.
- **Streaming Upload Validation (`test_upload_streaming.py`)**: FastAPI `415` non-PDF rejection, `413` oversized payload rejection, `408` slow-rate/chunk timeout, and guaranteed temp-file cleanup & lease release.
- **Finalizer & Worker Role Isolation (`test_workers_and_finalizer.py`)**: Atomic `reconcile_job_completion`, follower cloning (`propagate_followers`), and `CELERY_WORKER_ROLE=gpu` queue/module isolation.

## 2. End-to-End Integration Tests (`tests/integration/test_e2e_pipeline.py`)
Run against the full Docker Compose stack (`http://localhost:8088`, configurable via `AP0086_BASE_URL`):
- Upload -> poll -> paginated `/result` across digital, scanned, mixed/uncertain, blank, and rotated PDFs.
- SHA-256 `deduplicated=true`, concurrent `WAITING_DEDUP` `coalesced=true`, `?reprocess=true`, and `Idempotency-Key` `202` replay / `409` conflict.
- Async `INSPECTING -> FAILED` on corrupt PDF after `202 Accepted`.
- `POST /internal/v1/gpu/presign` (lease claim, skipping terminal pages, 300 s URL, `401` on invalid token).
- `/api/v1/health`, `/api/v1/ready`, and `/metrics` low-cardinality label check.

## 3. Fault-Injection & Recovery Tests (`tests/recovery/test_fault_recovery.py`)
Run against live Docker Compose containers:
1. Kill `api-1` mid-requests -> `api-2`/Nginx serves with zero lost accepted jobs.
2. Interrupted upload / stale `STAGING` + orphan S3 cleanup (`cleanup_orphaned_staging`).
3. Duplicate Celery delivery (`persist_ocr_results` & `extract_cpu_chunk`) on `COMPLETED` page -> zero overwrite.
4. Partial page failure -> `PARTIALLY_COMPLETED` with completed PNG deleted and failed PNG retained (Rule 14).
5. Kill `worker-cpu` mid-job -> expired lease recovered by `reconcile_stale_leases` after restart.
6. Redis `FLUSHALL` after `outbox_events` marked `PUBLISHED` -> DB-lease reconciler re-enqueues lost work.
7. Stop `worker-ocr-fallback` -> API continues accepting (`202`), queued scanned job completes once worker restarts.

## 4. Backup & Restore Verification (`scripts/verify_backup_restore.py`)
Runs `pg_dump`, creates a clean temporary database, restores the dump via `psql`, asserts exact row-count parity across all 6 tables (`documents`, `jobs`, `pages`, `processing_attempts`, `outbox_events`, `admission_state`), verifies `alembic current == alembic heads`, and drops the temporary database.

## 5. Synthetic Dataset, Accuracy & Load Tests
- **Accuracy & Latency**: `scripts/generate_dataset.py` builds 7 labelled PDFs (16 pages across digital, clean scanned, noisy/skewed scanned, blank, mixed uncertain, broken-font mojibake, and mixed packet); `scripts/evaluate_accuracy.py` measures page-routing accuracy, CER, WER, P50/P95 latency, and peak memory.
- **Load & Backpressure**: `tests/load/locustfile.py` runs stepped concurrency sweeps against Nginx (`http://localhost:8088`) and reports accepted (`202`), rate-limited (`429`), capacity-rejected (`503`), and unexpected errors separately (Rule 16).
