# Database Schema & Connection Budget (`docs/database_schema.md`)

PostgreSQL 16 is the authoritative store for all document, job, page, attempt, outbox, and fallback admission state (Rule 1). Schema migrations are managed by Alembic (`alembic/versions/0001_initial_schema.py`).

---

## 1. Tables

### 1.1 `documents`
| Column | Type | Nullable | Notes |
|---|---|---|---|
| `document_id` | `UUID` | No | Primary key |
| `filename` | `VARCHAR(255)` | No | Sanitized original filename |
| `file_hash` | `CHAR(64)` | Yes | SHA-256 hex (populated once upload completes), indexed |
| `storage_key` | `VARCHAR(512)` | Yes | `documents/{document_id}/original.pdf` (`NULL` after retention purge) |
| `file_size` | `BIGINT` | No | Byte size (`0` while `STAGING`) |
| `upload_status` | `VARCHAR(16)` | No | `STAGING \| ACTIVE \| DEDUPLICATED \| FAILED \| PURGED`, indexed |
| `is_canonical` | `BOOLEAN` | No | `true` for the active deduplication target per `(tenant_id, file_hash)` |
| `total_pages` | `INTEGER` | Yes | Populated by `worker-inspect` |
| `tenant_id` | `VARCHAR(64)` | No | Derived from Bearer token subject, indexed |
| `created_at` | `TIMESTAMPTZ` | No | Server default `now()` |
| `retention_expiry` | `TIMESTAMPTZ` | Yes | Indexed for `cleanup_expired_retention` |

### 1.2 `jobs`
| Column | Type | Nullable | Notes |
|---|---|---|---|
| `job_id` | `UUID` | No | Primary key |
| `document_id` | `UUID` | No | FK -> `documents.document_id`, indexed |
| `tenant_id` | `VARCHAR(64)` | No | Indexed for tenant ownership enforcement |
| `idempotency_key` | `VARCHAR(128)` | Yes | Optional `Idempotency-Key` header |
| `status` | `VARCHAR(32)` | No | `PENDING \| WAITING_DEDUP \| INSPECTING \| PROCESSING \| COMPLETED \| PARTIALLY_COMPLETED \| FAILED` |
| `inspect_attempt_count` | `INTEGER` | No | Default `0` |
| `inspect_lease_expires_at` | `TIMESTAMPTZ` | Yes | Authoritative inspection worker lease |
| `parent_job_id` | `UUID` | Yes | FK -> `jobs.job_id` for `WAITING_DEDUP` followers |
| `reused_from_job_id` | `UUID` | Yes | FK -> `jobs.job_id` when cloned from `COMPLETED` canonical job |
| `total_pages` | `INTEGER` | No | Default `0` |
| `completed_pages` | `INTEGER` | No | Recomputed via `COUNT(*) FILTER (...)` |
| `failed_pages` | `INTEGER` | No | Recomputed via `COUNT(*) FILTER (...)` |
| `error_message` | `TEXT` | Yes | Diagnostic error on failure |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | No | Server timestamps |
| `started_at` / `completed_at` | `TIMESTAMPTZ` | Yes | Lifecycle timestamps |
| `retention_expiry` | `TIMESTAMPTZ` | Yes | Indexed for retention cleanup |

### 1.3 `pages`
| Column | Type | Nullable | Notes |
|---|---|---|---|
| `page_id` | `UUID` | No | Primary key |
| `job_id` | `UUID` | No | FK -> `jobs.job_id` (`ON DELETE CASCADE`), indexed |
| `page_number` | `INTEGER` | No | 1-based page number (`UNIQUE (job_id, page_number)`) |
| `classification` | `VARCHAR(16)` | No | `DIGITAL \| SCANNED \| BLANK \| UNCERTAIN` |
| `extraction_method` | `VARCHAR(32)` | Yes | `CPU_PYMUPDF \| GPU_PADDLEOCR \| CPU_OCR_FALLBACK \| HYBRID_MERGE \| SKIPPED_BLANK` |
| `execution_device` | `VARCHAR(32)` | No | `cpu \| cuda:0 \| mock \| none` (default `"none"`) |
| `status` | `VARCHAR(16)` | No | `PENDING \| PROCESSING \| RETRYING \| COMPLETED \| FAILED`, indexed |
| `extracted_text` | `TEXT` | Yes | TOAST-compressed extracted text |
| `extraction_metadata` | `JSONB` | Yes | Auditable dual-source provenance (`embedded_text`, `ocr_text`, segments, `overlap_flags`, `merge_strategy`, `image_sha256`) |
| `confidence_score` | `DOUBLE PRECISION` | Yes | OCR confidence (`0.0..1.0`) |
| `image_storage_key` | `VARCHAR(512)` | Yes | Temporary PNG key (`pages/{job_id}/{page_number}.png`) |
| `attempt_count` | `INTEGER` | No | Default `0` |
| `worker_lease_expires_at` | `TIMESTAMPTZ` | Yes | Authoritative page processing lease |
| `error_message` | `TEXT` | Yes | Failure message if failed |
| `processing_duration_ms` | `INTEGER` | Yes | Per-page latency |
| `updated_at` | `TIMESTAMPTZ` | No | Server default `now()` |

### 1.4 `processing_attempts`
Audit trail of every CPU, Inspect, and OCR attempt (`attempt_id` PK, `attempt_token` `UUID UNIQUE`, `page_id` FK `ON DELETE CASCADE`, `worker_type`, `worker_id`, `attempt_number`, `status` `STARTED | SUCCEEDED | FAILED | TIMED_OUT`, `started_at`, `finished_at`, `error_message`). `ON CONFLICT (attempt_token) DO NOTHING` guarantees duplicate Celery deliveries never create duplicate attempt records.

### 1.5 `outbox_events`
Transactional outbox (`event_id` PK, `deterministic_task_id` `VARCHAR(128) UNIQUE`, `aggregate_id` `UUID`, `event_type`, `payload` `JSONB`, `status` `PENDING | PUBLISHED | DEAD_LETTER`, `retry_count`, `created_at`, `published_at`).

### 1.6 `admission_state`
Single-row fallback lock table (`id=1` enforced by `ck_admission_state_singleton`, `active_staging_uploads`, `active_staging_bytes`, `updated_at`), seeded in `0001_initial_schema.py` and locked via `SELECT ... FOR UPDATE` only during Redis outages.

---

## 2. Partial & Composite Indexes

- `uq_canonical_active_doc`: `UNIQUE (tenant_id, file_hash) WHERE upload_status = 'ACTIVE' AND is_canonical = true`
- `uq_jobs_tenant_idempotency`: `UNIQUE (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL`
- `idx_jobs_parent_waiting`: `(parent_job_id) WHERE status = 'WAITING_DEDUP'`
- `idx_outbox_pending`: `(created_at) WHERE status = 'PENDING'`
- `idx_jobs_status_updated`: `(status, updated_at)`
- `idx_pages_lease_active`: `(worker_lease_expires_at) WHERE status IN ('PROCESSING', 'RETRYING')`
- `uq_pages_job_page`: `UNIQUE (job_id, page_number)`

---

## 3. PgBouncer Transaction Pooling & Connection Budget

`deploy/pgbouncer/pgbouncer.ini` runs `pool_mode = transaction` for single application role `app_user` against database `ap0086`:
- `max_client_conn = 300`
- `max_db_connections = 60`
- `max_user_connections = 60`
- `default_pool_size = 45`
- `reserve_pool_size = 10` (`45 + 10 = 55 <= 60`)
- Prepared statements disabled in `app/database/session.py` (`statement_cache_size=0`, `prepared_statement_cache_size=0`, `prepared_statement_name_func=lambda: ""` for `asyncpg`; `prepare_threshold=None` for `psycopg`) for transaction-mode compatibility.

**Client Pool Math**:
- `2` API replicas (`DB_POOL_SIZE=10, DB_MAX_OVERFLOW=5`) = `30` max client connections (`4` replicas = `60`)
- `4` CPU/Beat worker services (`WORKER_DB_POOL_SIZE=4, WORKER_DB_MAX_OVERFLOW=2`) = `24` max client connections
- Remote GPU worker (`Mode B` / `worker-ocr-fallback`) = `0` PostgreSQL connections (Rule 4)
- **Total client connections**: `54` (`2` API replicas) to `84` (`4` API replicas) `<< max_client_conn = 300`, multiplexed onto `<= 60` backend PostgreSQL connections (`+ 15` ops/Alembic/`pg_dump` headroom `<= max_connections = 100`).
