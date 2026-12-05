# Architectural Decision Log (`docs/decision_log.md`)

All 15 architectural comparisons plus core infrastructure, upload atomicity, admission control, and recovery decisions implemented in `tasks/AP-0086/`.

---

## 1. The 15 Mandatory Architectural Comparisons

| # | Comparison | Chosen Option | Rationale |
|---|---|---|---|
| 1 | **Single API Server vs. Multiple API Servers** | **Multiple stateless FastAPI replicas** (`api-1`, `api-2`) | Survives single-replica crashes (`test_kill_api1_mid_requests`), utilizes multi-core CPU, proves zero reliance on in-process memory or local disk. |
| 2 | **Nginx vs. Managed Load Balancer** | **Nginx (Mode A local)** / **Managed ALB/NLB (production)** | Open-source Nginx provides `least_conn`, passive failure handling (`max_fails=3 fail_timeout=15s`), `limit_conn`/`limit_req`, and unbuffered upload streaming locally at $0. Production cloud deployments should use a managed ALB/NLB for multi-AZ HA and active health checks. |
| 3 | **Local Filesystem vs. Object Storage (MinIO/S3)** | **S3-compatible Object Storage (MinIO locally, S3/R2 in cloud)** | Shared across stateless API replicas and isolated remote GPU workers via presigned URLs. `LocalStorageBackend` is strictly reserved for fast host unit tests. |
| 4 | **Single PostgreSQL vs. Primary / Standby** | **Single PostgreSQL + PgBouncer (Mode A)** / **Managed Multi-AZ Primary+Standby + PITR (production)** | Avoids fragile hand-rolled Patroni HA locally while keeping `pg_dump`/restore verified (`scripts/verify_backup_restore.py`). Managed standby in production still requires separate backups against accidental `DROP`/`DELETE`. |
| 5 | **Redis + Celery vs. RabbitMQ + Celery** | **Redis 7.4 (AOF `everysec` + ACLs) + Celery** | Doubles as atomic Lua admission/rate-limit store and Celery broker with `task_acks_late=True` and `visibility_timeout=1800`; PostgreSQL transactional `outbox_events` + DB-lease reconciler compensates for Redis volatility. |
| 6 | **Combined Workers vs. Separate CPU and GPU Workers** | **Separate CPU (`q.inspect`, `q.cpu`, `q.persist`) & GPU (`q.gpu_ocr`) workers** | Keeps CPU workers lightweight and cheap, isolates CUDA/OCR memory from PyMuPDF/API/DB work, and enforces Rule 4 zero DB credentials on GPU hosts. |
| 7 | **Fixed Worker Counts vs. Autoscaling** | **Configurable fixed pools (v1)** + Prometheus metrics | Predictable DB connection & memory ceilings (`54–84` connections) without autoscaler oscillation or GPU cold-start jitter; exposes `queue_depth` and task metrics for future KEDA/ASG integration and supports Mode B idle GPU shutdown. |
| 8 | **Single GPU Worker vs. Multiple GPU Workers** | **Single bounded GPU worker (`concurrency=1`, micro-batched)** | Avoids cross-process VRAM contention on 8–16 GB GPUs while remaining horizontally compatible with `N` workers on `q.gpu_ocr`. |
| 9 | **Page-Level Tasks vs. Document-Level Tasks** | **Bounded Page-Chunk Tasks (`CPU_CHUNK_SIZE=20`, `GPU_BATCH_SIZE=6`) + Page-Level DB Checkpoints** | Eliminates Redis task storms on 500-page PDFs while preserving surgical page-level retries, interleaving, and `PARTIALLY_COMPLETED` outcomes. |
| 10 | **Small OCR Batches vs. Large OCR Batches** | **Small micro-batches (`GPU_BATCH_SIZE=6`) + CUDA OOM halving** | Bounds peak VRAM on variable-aspect-ratio pages; `_run_with_oom_halving` recursively halves batches down to 1 image on OOM (`GPU_OOM_TOTAL`). |
| 11 | **Local OCR vs. Remote GPU OCR** | **Dual-mode (`Mode A` local CPU fallback `cpu` + `Mode B` remote CUDA `cuda:0`)** | Local Windows/CI stacks run `RapidOCR` (`CPU_OCR_FALLBACK`, `execution_device="cpu"`); production/cloud burst attaches Mode B `PaddleOCR` (`GPU_PADDLEOCR`, `execution_device="cuda:0"`). Never disguises CPU/mock as GPU (Rule 5). |
| 12 | **Immediate GPU Startup vs. On-Demand GPU Startup** | **On-demand / idle-shutdown capable (`GPU_IDLE_SHUTDOWN_SECONDS=900`)** | Eliminates idle GPU cloud spend while `q.gpu_ocr` tasks remain durably tracked in PostgreSQL and queued in Redis until a GPU worker connects. |
| 13 | **Full Extracted Text vs. Filtered Content** | **Preserve full ordered extracted text** | Avoids heuristic stripping of headers/footers that could silently delete totals, clauses, or references (Rule 10). |
| 14 | **Original Text Storage vs. Embedding-Only Storage** | **Original extracted text in PostgreSQL (`TOAST` compressed)** | Guarantees human-readable, auditable `GET /result` retrieval without out-of-scope embeddings or LLMs (Rule 19). |
| 15 | **Full-Document Retry vs. Page-Level Retry** | **Page-level retry (`MAX_CPU_RETRIES=4`, `MAX_GPU_RETRIES=4`)** | Preserves completed sibling pages and prevents re-running healthy pages on isolated failures. |

---

## 2. Infrastructure, Upload, Admission & Recovery Decisions

- **Nginx LB, Health & Buffering (`deploy/nginx/nginx.conf`)**: Uses `least_conn` (handles heterogeneous PDF sizes better than round-robin), passive health checks (`max_fails=3 fail_timeout=15s`, `proxy_next_upstream error timeout http_502 http_503`) paired with `/api/v1/ready`, `proxy_request_buffering off` + `proxy_buffering off` (prevents double-buffering 50 MiB PDFs to Nginx disk), and aligned timeouts (`client_body_timeout 30s`, `proxy_read_timeout 120s`, `client_max_body_size 52m`).
- **6-Step Atomic Upload Lifecycle (`app/api/documents.py`)**: (1) Insert `STAGING` row -> (2) stream to `documents/{document_id}/original.pdf` -> (3) `head_object` exact size check -> (4) single transaction checking `Idempotency-Key` + `pg_advisory_xact_lock(tenant:sha256)` dedup/coalescing -> `ACTIVE` + `Job(PENDING)` + `OutboxEvent(PENDING)` -> (5) best-effort `send_task` marking `PUBLISHED` only on broker ACK -> (6) `202 Accepted`, with `finally` unlinking temp file & releasing admission lease.
- **Admission & Disk Math (`app/services/admission.py`)**: `MAX_INFLIGHT_UPLOADS=40` x `MAX_UPLOAD_BYTES=50 MiB` (`1.953 GiB`) fits strictly within `MAX_TEMP_DISK_BYTES=2 GiB`, plus `MIN_FREE_DISK_BYTES=1 GiB` (`>= 3 GiB` staging volume). Redis Lua enforces rate limits (`429`) and capacity/hysteresis latches (`503` + `Retry-After`). On Redis outage, replicas never bypass limits with unlocked `COUNT(*)`; they enforce per-replica `asyncio.Semaphore` + short-lived serialized `admission_state WHERE id = 1 FOR UPDATE` transactions (or `503` if `REDIS_REQUIRED_FOR_ADMISSION=true`).
- **DB-Lease Recovery & Just-In-Time Presigning (`app/workers/tasks_maintenance.py`, `app/api/internal.py`)**: Expired leases are verified `FOR UPDATE` (`status NOT IN ('COMPLETED', 'FAILED')`) before retrying, preventing late-worker overwrites. `q.gpu_ocr` messages contain no expiring URLs; `W_GPU` calls `POST /internal/v1/gpu/presign` after claiming the task to obtain fresh 300 s presigned S3 GET URLs.
