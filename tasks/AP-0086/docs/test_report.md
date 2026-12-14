# Test & Benchmark Report (`docs/test_report.md`)

> **Integrity Policy (Rules 16 & 17)**: Every number below was measured directly from live runs on this host and Docker Compose `Mode A` stack. No figures are fabricated or extrapolated.

---

## 1. Environment Under Test
- **Host OS**: Windows (`Mode A` host venv Python 3.11.5)
- **Target Stack**: Docker Compose (`nginx` `:8088`, `api-1`, `api-2`, `pgbouncer` `:16432`, `postgres` `:15432`, `redis` `:6379`, `minio` `:9000`, `worker-inspect`, `worker-cpu`, `worker-ocr-fallback` (`RapidOCR`, `execution_device="cpu"`), `worker-persist`, `worker-beat`, `prometheus` `:9090`, `grafana` `:3000`)

---

## 2. Host Unit Tests & Static Checks

- **Command**: `.venv\Scripts\python.exe -m pytest tests/unit -v`
- **Status**: **PASSED (`35 passed` in `15.25s`)**
- **Coverage Summary**:
  - `tests/unit/test_admission.py`: 3 passed (Redis Lua concurrent burst ceiling, `429` rate limit & `503` hysteresis, Redis-down serialized PG `admission_state` fallback).
  - `tests/unit/test_cpu_extractor_and_preprocessor.py`: 4 passed (reading-order extraction, DPI clamp `<= MAX_RENDER_PIXELS`, conditional preprocessing, coarse `0°/90°/180°/270°` orientation correction).
  - `tests/unit/test_gate2_regressions.py`: 2 passed (LF bootstrap script check, Mode B GPU batch benchmark non-GPU refusal guard).
  - `tests/unit/test_ocr_engine.py`: 5 passed (`MockOCRProvider` OOM batch-halving & single-image fail, `RapidOCRProvider` mocked, `PaddleOCRProvider` mocked `cuda:0` vs `cpu`, Rule 4 zero DB/storage import check, row-aware `y`-band table & multi-column OCR ordering).
  - `tests/unit/test_pdf_inspector.py`: 3 passed (`BLANK`, `DIGITAL`, `SCANNED`, `UNCERTAIN` mixed & Vera.ttf mojibake, `PDFValidationError` checks).
  - `tests/unit/test_security_and_logging.py`: 4 passed (Bearer SHA-256 + rotation, GPU signer token, filename sanitization, log redaction).
  - `tests/unit/test_text_merger.py`: 2 passed (Rule 10 dual-source preservation, normalized bbox overlap, broken-font OCR supplementation).
  - `tests/unit/test_upload_streaming.py`: 3 passed (`415`, `413`, `408` slow-rate/chunk timeout, temp-file cleanup & lease release).
  - `tests/unit/test_webhook.py`: 3 passed (SSRF IP/scheme/DNS validation, API `422` pre-upload block, idempotent webhook delivery).
  - `tests/unit/test_workbench_and_jobs_list.py`: 3 passed (`/workbench`, `GET /api/v1/jobs`, `GET /api/v1/jobs/{job_id}/pages/{page_number}/preview`, `GET /api/v1/jobs/{job_id}/export`).
  - `tests/unit/test_workers_and_finalizer.py`: 3 passed (atomic `reconcile_job_completion`, `propagate_followers`, `CELERY_WORKER_ROLE=gpu` isolation).
- **Linter**: `.venv\Scripts\ruff.exe check app scripts tests` -> **All checks passed!**

---

## 3. Integration Tests (`tests/integration/test_e2e_pipeline.py`)

- **Command**: `.venv\Scripts\python.exe -m pytest tests/integration -v` (latest run on Terminal Lite stack after schema migration `0002` and API upgrades)
- **Status**: **PASSED (`7 passed` in `119.82s`)**
- **Verified End-to-End Cases**:
  1. `test_three_plus_concurrent_uploads_coalesce_without_spawning_duplicate_pipeline`: Concurrent identical uploads coalesce via `WAITING_DEDUP` without duplicate inspection pipelines.
  2. `test_health_ready_and_metrics_cardinality`: `/api/v1/health`, `/api/v1/ready`, and `/metrics` low-cardinality labels (`job_id`, `document_id`, `page_id`, `filename` absent).
  3. `test_e2e_mixed_digital_scanned_uncertain_blank_rotated_and_pagination`: 5-page mixed PDF (`DIGITAL` -> `CPU_PYMUPDF`/`cpu`, `SCANNED` -> `CPU_OCR_FALLBACK`/`cpu`, `UNCERTAIN` -> `HYBRID_MERGE` preserving `embedded_text` + `ocr_text`, `BLANK` -> `SKIPPED_BLANK`/`none`, rotated `SCANNED` -> `CPU_OCR_FALLBACK`), paginated `GET /api/v1/jobs/{job_id}/result?page_size=2` (`total_items=5`, `total_pages_pagination=3`).
  4. `test_deduplication_reprocess_and_idempotency_key`: `Idempotency-Key` replay (`202` same `job_id`), `Idempotency-Key` hash mismatch (`409 Conflict`), SHA-256 `deduplicated=true` reuse, and `?reprocess=true` fresh execution.
  5. `test_concurrent_waiting_dedup_coalescing`: 4 concurrent identical 4-page scanned uploads coalesced (`WAITING_DEDUP` / `coalesced=true`) and all reached `COMPLETED` with `total_pages=4`.
  6. `test_async_invalid_pdf_transitions_to_failed_and_internal_presign`: corrupt PDF accepted `202` then transitioned `INSPECTING -> FAILED`; `POST /internal/v1/gpu/presign` rejected bad token (`401`), skipped already `COMPLETED` pages, and granted 300 s SigV4 presigned URL for `PENDING` page.
  7. `test_rotated_scan_preview_export_and_ssrf_guard`: 90°-rotated scanned PDF restored and OCR'd E2E, `GET /api/v1/jobs/{job_id}/pages/2/preview?dpi=150` returned `image/png` (`200`), `GET /api/v1/jobs/{job_id}/export?format=txt|json` returned valid downloads (`200`), and SSRF `webhook_url=http://169.254.169.254/...` rejected (`422 invalid_webhook_url`).

---

## 4. Fault-Injection & Recovery Tests (`tests/recovery/test_fault_recovery.py`)

- **Command**: `.venv\Scripts\python.exe -m pytest tests/recovery -v`
- **Status**: **PASSED (`7 passed` in `85.63s`)**
- **Verified Chaos & Recovery Scenarios**:
  1. `test_kill_api1_mid_requests_zero_lost_accepted_jobs`: Killed `api-1`; Nginx routed 4 consecutive `POST /api/v1/documents` requests to `api-2` (`202 Accepted`), and all 4 jobs reached `COMPLETED` with zero loss.
  2. `test_interrupted_upload_stale_staging_orphan_cleanup`: Expired `STAGING` DB row and orphaned MinIO key under `documents/` cleanly purged.
  3. `test_duplicate_celery_delivery_does_not_overwrite_completed_page`: Re-delivering `persist_ocr_results` (with altered text) and `extract_cpu_chunk` against a `COMPLETED` page produced zero overwrites.
  4. `test_partial_page_failure_retains_failed_png_and_marks_partially_completed`: Job reached `PARTIALLY_COMPLETED` (`completed_pages=1`, `failed_pages=1`); completed page 1 PNG deleted from MinIO while failed page 2 PNG retained (Rule 14).
  5. `test_worker_cpu_crash_lease_expiry_recovery`: Killed `worker-cpu` with an expired `PROCESSING` lease, ran `reconcile_stale_leases`, restarted `worker-cpu`, and verified page recovered to `COMPLETED`.
  6. `test_redis_flushall_reconciler_recovers_published_but_lost_task`: Executed Redis `FLUSHALL` on a `PENDING` job whose `outbox_events` row was already marked `PUBLISHED`, ran `reconcile_stale_leases`, and verified the job re-enqueued and reached `COMPLETED`.
  7. `test_stop_ocr_worker_api_still_accepts_and_drains_on_restart`: Stopped `worker-ocr-fallback`, confirmed API continued returning `202` for scanned PDFs, restarted `worker-ocr-fallback`, and verified the queued job drained to `COMPLETED`.

---

## 5. PostgreSQL Backup & Restore Verification (`scripts/verify_backup_restore.py`)

- **Command**: `.venv\Scripts\python.exe scripts/verify_backup_restore.py --host 127.0.0.1 --port 15432 --use-docker always`
- **Status**: **PASSED**
- **Measured Evidence**:
  - Backend: `docker` (`postgres:16-alpine` container binaries matching server PG 16)
  - Dump size: `1,737,986` bytes
  - Exact source & restored row-count parity across all 6 tables: `documents=429`, `jobs=420`, `pages=720`, `processing_attempts=501`, `outbox_events=644`, `admission_state=1`
  - Alembic verification: `current=0002_add_job_webhook_url == head=0002_add_job_webhook_url`

---

## 6. Empirical Accuracy, Latency & Memory (`scripts/evaluate_accuracy.py`)

- **Commands**:
  - `.venv\Scripts\python.exe scripts/generate_dataset.py --out sample_data`
  - `.venv\Scripts\python.exe scripts/evaluate_accuracy.py --dataset sample_data --output sample_outputs/accuracy_report.json`
- **Status**: **PASSED** (`sample_outputs/accuracy_report.json`, at `DEFAULT_OCR_DPI=300`)
- **Provider & Device**: `rapidocr` (`ocr_use_gpu=false`, observed devices: `{'cpu': 13, 'none': 3}`)
- **Overall Metrics (16 Pages across 7 Synthetic PDFs)**:
  - **Page Routing Accuracy**: `100.00%` (`16/16` pages routed accurately across `DIGITAL`, `SCANNED`, `BLANK`, `UNCERTAIN`)
  - **Overall CER**: `0.92%` (`0.0092`)
  - **Overall WER**: `10.46%` (`0.1046`)
  - **Per-Page Latency (ms)**: `Mean=4879.35`, `P50=6070.75`, `P95=10219.20`, `Max=11202.90`
  - **Memory**: `tracemalloc_peak=218.51 MB`, `process_peak_rss=392.22 MB`

| Archetype | Pages | Routing Accuracy | CER | WER |
|---|---|---|---|---|
| `blank` | 3 | 100.0% | 0.00% | 0.00% |
| `digital` | 3 | 100.0% | 0.00% | 0.00% |
| `scanned_clean` | 3 | 100.0% | 1.96% | 23.26% |
| `scanned_noisy_skewed` | 2 | 100.0% | 0.43% | 3.23% |
| `uncertain_mixed` | 3 | 100.0% | 1.21% | 15.00% |
| `uncertain_mojibake` | 2 | 100.0% | 1.30% | 17.86% |

> **Mode B Cloud CUDA Boundary**: Local hardware has no dedicated NVIDIA GPU (`is_genuine_gpu=false`). `scripts/benchmark_gpu_batches.py` explicitly blocks non-GPU runs unless `--allow-non-gpu` is passed and measures real `batch_size=1,2,4,8` throughput and VRAM once executed on a remote CUDA host via `scripts/gpu_worker_bootstrap.sh`.

---

## 7. Locust Load & Backpressure Sweeps (`tests/load/locustfile.py`)

- **Command**: `.venv\Scripts\locust.exe -f tests/load/locustfile.py --headless -u <users> -r <spawn_rate> -t 15s --host http://localhost:8088`
- **Status**: **PASSED (`0` unexpected errors across all 6 steps)**
- **Behaviour Observed**: Under single-tenant burst load (`RATE_LIMIT_PER_TOKEN=120/min`, `RATE_LIMIT_BURST=30`), atomic admission control cleanly admitted initial bursts (`202 Accepted`) and rejected excess submissions with `429 Too Many Requests` (`Retry-After`) before reaching `MAX_PENDING_JOBS=500` or `MAX_INFLIGHT_UPLOADS=40`, keeping `GET /api/v1/jobs/{job_id}` responsive and avoiding DB/API crashes.

| Concurrency (`u`) | Spawn (`r`) | Total Reqs | `GET /jobs/{id}` (`200`) | Accepted (`202`) | Rate-Limited (`429`) | Backpressure (`503`) | Unexpected Errors | `POST 202` P50 / P95 (ms) | Aggregated P50 / P95 (ms) |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 10 | 200 | 71 | 56 | 73 | 0 | 0 | 140 / 310 | 31 / 260 |
| 50 | 50 | 768 | 123 | 35 | 610 | 0 | 0 | 260 / 600 | 37 / 270 |
| 100 | 100 | 1,278 | 129 | 35 | 1,114 | 0 | 0 | 540 / 1,200 | 59 / 710 |
| 250 | 100 | 1,752 | 69 | 42 | 1,641 | 0 | 0 | 3,900 / 5,100 | 650 / 2,100 |
| 500 | 100 | 2,243 | 59 | 35 | 2,149 | 0 | 0 | 2,200 / 3,700 | 930 / 4,200 |
| 1000 | 100 | 1,973 | 59 | 37 | 1,877 | 0 | 0 | 1,300 / 3,100 | 1,100 / 2,300 |

- **Totals Across Sweep**: `240` accepted `POST /api/v1/documents` (`202`), `7,464` rate-limited (`429`), `0` `503` capacity rejections, `510` `GET /api/v1/jobs/{job_id}` (`200`), and **`0` unexpected HTTP errors**.
- **Async Job Processing Post-Sweep**: Immediately after the sweep, PostgreSQL recorded `201` `COMPLETED`, `66` `PENDING`, `20` `WAITING_DEDUP`, `2` `PROCESSING`, `3` `FAILED` (expected from earlier negative/partial tests), draining steadily to `277` `COMPLETED` within 40 s (`8` `PENDING`, `1` `INSPECTING`, `2` `PROCESSING`, `1` `WAITING_DEDUP`, `3` `FAILED`).
