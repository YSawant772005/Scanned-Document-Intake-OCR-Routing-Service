# API Contracts (`docs/api_contracts.md`)

All `/api/v1/documents` and `/api/v1/jobs/*` endpoints require `Authorization: Bearer <token>`, mapped to a `tenant_id` via SHA-256 constant-time lookup (`app/core/security.py`). `/internal/v1/gpu/presign` requires `X-GPU-Signer-Token`.

---

## 1. Endpoints

### 1.1 `POST /api/v1/documents`
- **Headers**: `Authorization: Bearer <token>` (required), `Idempotency-Key: <string<=128>` (optional).
- **Query Params**: `reprocess: bool = false`.
- **Body**: `multipart/form-data` with field `file` (PDF).
- **Admission Control**: Acquired *before* reading the body stream.
- **Success (`202 Accepted`)**:
  ```json
  {
    "job_id": "uuid",
    "document_id": "uuid",
    "status": "PENDING | COMPLETED | WAITING_DEDUP",
    "deduplicated": false,
    "coalesced": false,
    "status_url": "/api/v1/jobs/<job_id>"
  }
  ```
- **Error Responses**:
  - `400`: Malformed multipart header (`Expected multipart/form-data request with boundary`)
  - `401`: Missing or invalid Bearer token
  - `408`: Upload chunk timeout (`UPLOAD_CHUNK_TIMEOUT_SEC=15s`), total timeout (`UPLOAD_TOTAL_TIMEOUT_SEC=90s`), or slow transfer rate (`< MIN_UPLOAD_RATE_BPS=65536` after `5s` grace)
  - `409`: `Idempotency-Key` reused with a different PDF SHA-256 hash
  - `413`: Payload exceeds `MAX_UPLOAD_BYTES` (`52,428,800` bytes / 50 MiB)
  - `415`: Missing `%PDF-` magic header
  - `422`: Missing `file` field or `Idempotency-Key > 128` chars
  - `429`: Per-token rate limit exceeded (includes `Retry-After` header)
  - `503`: Capacity/disk/Redis-required backpressure or storage error (includes `Retry-After` header on capacity exhaustion)

#### `202 Accepted` Asynchronous Validation Contract
Returning `202 Accepted` guarantees that:
1. The stream passed synchronous transport checks (`%PDF-` header, `<= 50 MiB`).
2. The raw bytes were stored in S3/MinIO and exact size was verified via `head_object`.
3. The `ACTIVE` document, `PENDING` job, and `OutboxEvent` were durably committed in PostgreSQL.

Deeper PDF validation (xref/stream integrity, encrypted/password-protected rejection, `MAX_PDF_PAGES=500`, and media-box dimension limits `14,400 pt`) runs asynchronously in `worker-inspect`. Invalid PDFs transition `INSPECTING -> FAILED` with a descriptive `error_message` observable on `GET /api/v1/jobs/{job_id}`.

#### Deduplication, Coalescing & Idempotency
1. **`Idempotency-Key`**: Serialized via `pg_advisory_xact_lock(hashtextextended('idem:' || tenant_id || ':' || key, 0))`. Same `file_hash` returns the existing job (`202`); different `file_hash` returns `409 Conflict`.
2. **Content SHA-256 (`reprocess=false`)**: Serialized via `pg_advisory_xact_lock(hashtextextended(tenant_id || ':' || file_hash, 0))`.
   - Canonical `COMPLETED` job exists -> clones pages into a new `COMPLETED` job (`deduplicated=true`, `reused_from_job_id`).
   - Canonical `PENDING | INSPECTING | PROCESSING` job exists -> creates `WAITING_DEDUP` follower job (`coalesced=true`, `parent_job_id`), populated atomically when the parent reaches terminal state.
   - `?reprocess=true` -> bypasses dedup lookup and creates a fresh non-canonical job.

### 1.2 `GET /api/v1/jobs`
- **Query Params**: `limit=20` (`1..100`), `offset=0` (`>=0`).
- **Success (`200 OK`)**: `JobListResponse` (`items: JobSummaryItem[]`, `total`, `limit`, `offset`) scoped strictly to the authenticated `tenant_id`, ordered by `created_at DESC`.

### 1.3 `GET /api/v1/jobs/{job_id}`
- **Success (`200 OK`)**: `JobStatusResponse` (`job_id`, `document_id`, `status`, `total_pages`, `completed_pages`, `pending_pages`, `failed_pages`, `progress_percent`, `error_message`, `created_at`, `started_at`, `completed_at`).
- **Errors**: `401` (bad auth), `404` (not found or owned by another tenant).

### 1.4 `GET /api/v1/jobs/{job_id}/result`
- **Query Params**: `page=1` (`>=1`), `page_size=50` (`1..100`), `include_partial=false`.
- **Success (`200 OK`)**: `JobResultResponse` when job is terminal (`COMPLETED`, `PARTIALLY_COMPLETED`, `FAILED`) or `PROCESSING` with `include_partial=true`.
- **Errors**: `401`, `404`, `409` (results not ready yet).

### 1.5 `POST /internal/v1/gpu/presign`
- **Headers**: `X-GPU-Signer-Token` (required).
- **Body**: `GPUPresignRequest` (`worker_id`, `lease_seconds=300`, `items: [{page_id, image_storage_key}]`).
- **Behavior**: Locks target `pages` rows `FOR UPDATE`, skips pages already `COMPLETED`, `FAILED`, or exceeding `MAX_GPU_RETRIES`, transitions `PENDING/RETRYING -> PROCESSING`, sets `worker_lease_expires_at`, inserts `ProcessingAttempt(STARTED, attempt_token)`, and mints fresh 300 s presigned S3 GET URLs via `_presign_client`.

### 1.6 `GET /api/v1/jobs/{job_id}/pages/{page_number}/preview`
- **Auth**: `Authorization: Bearer <token>` (tenant-scoped).
- **Query params**: `dpi` (`72..300`, default `150`).
- **Response (`200 OK`, `image/png`)**: On-demand visual PNG render of `page_number` directly from the stored original PDF (clamped at 2M pixels; works even after temporary OCR page images are cleaned up).

### 1.7 `GET /api/v1/jobs/{job_id}/export`
- **Auth**: `Authorization: Bearer <token>` (tenant-scoped).
- **Query params**: `format` (`txt` or `json`, default `txt`), `include_partial` (`bool`, default `false`).
- **Response (`200 OK`)**: Downloadable `text/plain` or `application/json` full-document export with `Content-Disposition: attachment; filename="..."`.

### 1.8 `POST /api/v1/documents?webhook_url=...` (Optional Callback)
- Optional SSRF-guarded `webhook_url` query parameter validated upfront (`https://` required unless `WEBHOOK_ALLOW_HTTP=true`; private/loopback/link-local/metadata IPs blocked unless listed in `WEBHOOK_ALLOWED_HOSTS`, with DNS re-validation and `follow_redirects=False` at delivery time). Returns `422` (`invalid_webhook_url`) if unsafe.

### 1.9 `GET /api/v1/health`, `GET /api/v1/ready`, `GET /metrics` & `GET /workbench`
- `/api/v1/health`: Public `200 OK` `{"status": "ok"}`.
- `/api/v1/ready`: Public `200`/`503` returning `{"status": "ready"|"not_ready", "checks": {"database": bool, "redis": bool, "storage": bool}}`.
- `/metrics`: Prometheus exposition format (refreshing `queue_depth` at most every 5 s with 0.5 s timeout). Strict low-cardinality labels only.
- `/workbench` (and `/` redirect): Lightweight built-in 3D interactive testing & side-by-side extraction comparison UI (`app/static/workbench.html`), plus read-only `/api/v1/workbench/samples` helper.
