# Security Controls & Isolation (`docs/security.md`)

---

## 1. Authentication & Token Rotation
- **Client API (`Authorization: Bearer <token>`)**:
  - `API_TOKENS_JSON` maps `tenant_id -> list[str] | str` allowing zero-downtime token rotation per tenant (`app/core/security.py`).
  - Tokens are hashed with SHA-256 (`hash_token`) and verified with `hmac.compare_digest` in constant time.
  - Every `GET /api/v1/jobs/{job_id}` and `/result` query scopes by `Job.tenant_id == tenant_id`, returning `404` on cross-tenant access.
- **Internal GPU Presign (`X-GPU-Signer-Token`)**:
  - `GPU_SIGNER_TOKENS` supports comma-separated rotated signer tokens verified via `hmac.compare_digest`.

---

## 2. Zero-DB Remote GPU Isolation (Rule 4)
- `app/workers/tasks_gpu.py` contains **zero** imports of `app.database`, `app.storage`, `sqlalchemy`, `psycopg`, `asyncpg`, or `boto3` (verified by AST unit test `test_rule4_gpu_worker_zero_db_or_storage_imports`).
- `app/workers/celery_app.py` scopes `include` by `CELERY_WORKER_ROLE`; when `"gpu"`, only `app.workers.tasks_gpu` is imported.
- `Dockerfile.gpu` and `requirements-gpu.txt` omit all database and S3 SDK packages.
- `docker-compose.yml` explicitly clears `DATABASE_URL`, `DATABASE_SYNC_URL`, `S3_ACCESS_KEY`, and `S3_SECRET_KEY` on `worker-ocr-fallback`, and `scripts/gpu_worker_bootstrap.sh` unsets all DB/S3 credential env vars before launching Mode B over an SSH or WireGuard tunnel.

---

## 3. Scoped Redis ACLs (`deploy/redis/users.acl`)
- `app_user`: full access used by trusted API replicas and CPU/Beat workers.
- `gpu_worker`: restricted to keys `~q.gpu_ocr* ~q.persist* ~_kombu* ~unacked* ~celery* ~*celery.pidbox*` and commands `+@read +@write +@list +@set +@hash +@sortedset +@scripting +@transaction +@keyspace +@connection +@pubsub`, explicitly denying `-@admin -@dangerous` (Redis 7 has no `@server` ACL category).

---

## 4. Just-In-Time Presigned S3 URLs (Rule 13)
- Enqueued `q.gpu_ocr` messages contain only `(page_id, page_number, image_storage_key, image_sha256, classification)`—never expiring URLs.
- `W_GPU` calls `POST /internal/v1/gpu/presign`, which stamps the DB lease and uses `S3StorageBackend._presign_client` (initialized with `S3_PUBLIC_ENDPOINT_URL or S3_ENDPOINT_URL` and `signature_version="s3v4"`) to mint a read-only **300 s** GET URL.
- `W_GPU` verifies `sha256(downloaded_png) == image_sha256` before running OCR.

---

## 5. Input Validation, Bomb Guards & Log Redaction
- **Filename Sanitization**: `sanitize_filename` strips path traversal (`PurePosixPath`), removes control chars `[\x00-\x1f\x7f]`, replaces unsafe characters, and caps length at `255`.
- **Upload Stream Guards**: Streaming 64 KB chunks verify `%PDF-` magic header (`415`), `MAX_UPLOAD_BYTES=50 MiB` (`413`), and chunk/total/min-rate timeouts (`408`).
- **Async PDF Bomb Guards**: `inspect_pdf` rejects encrypted PDFs, corrupt xrefs, `> MAX_PDF_PAGES (500)`, and page dimensions `> 14,400 pt`; `render_page_to_png` clamps DPI so `width_px * height_px <= MAX_RENDER_PIXELS (16,000,000)`.
- **Log Redaction (`app/core/logging.py`)**: `structlog` JSON processor `redact_processor` replaces any key containing `authorization`, `token`, `secret`, `password`, `extracted_text`, `presigned_url`, `x-amz-signature`, or `signature` with `***REDACTED***`, and scrubs signature query parameters from URLs.
