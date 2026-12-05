# Risk Register & Operational Boundaries (`docs/risk_register.md`)

---

## 1. Honest Single-Node Mode A Boundaries vs. Production HA

While `api-1` and `api-2` run as stateless replicas behind Nginx (demonstrating live API failover with zero lost accepted jobs), the Mode A Docker Compose stack runs **single-node** containers for **Nginx, PostgreSQL, PgBouncer, Redis, and MinIO**.

| Component | Mode A (Local Compose) | Production Target | Honest Limitation in Mode A |
|---|---|---|---|
| **Load Balancer** | Single Nginx container (`least_conn`, passive checks) | Managed Cloud ALB/NLB (multi-AZ, active probes) | Nginx container crash interrupts ingress until restarted. |
| **PostgreSQL** | Single `postgres:16-alpine` + PgBouncer | Managed PostgreSQL Primary + Standby + PITR | DB host failure requires container restart or `pg_dump` restore (RPO = backup interval). |
| **Redis** | Single `redis:7.4-alpine` (`appendonly yes`, `everysec`) | Managed Redis HA / Sentinel | Up to ~1 s of recent broker acks can be lost on sudden crash; mitigated by Postgres `outbox_events` + DB-lease reconciler. |
| **Object Storage** | Single MinIO container | Multi-AZ S3 / GCS / replicated MinIO | Single local volume (`minio_data`). |
| **OCR Inference** | `worker-ocr-fallback` (`RapidOCR`, `execution_device="cpu"`) | Mode B CUDA GPU worker (`PaddleOCR`, `execution_device="cuda:0"`) | Local CPU OCR throughput is lower than CUDA GPU; never reported as GPU throughput. |

---

## 2. Technical Risk Register

| ID | Risk | Likelihood | Impact | Mitigation Implemented |
|---|---|---|---|---|
| **R-01** | **Upload burst exhausts API RAM or staging disk** | High under bursts | OOM / disk full | 64 KB chunk streaming to temp disk + Redis Lua `MAX_INFLIGHT_UPLOADS=40`, `MAX_TEMP_DISK_BYTES=2 GiB`, `MIN_FREE_DISK_BYTES=1 GiB` + Nginx `limit_conn`/`max_body 52m`. |
| **R-02** | **Redis outage bypasses admission limits** | Medium | DB/disk overload | `AdmissionController` falls back to per-replica `asyncio.Semaphore` + serialized `admission_state FOR UPDATE` short txn (or `503` if `REDIS_REQUIRED_FOR_ADMISSION=true`). |
| **R-03** | **Redis loses `PUBLISHED` outbox tasks on crash/flush** | Medium | Stuck `PENDING` jobs | `reconcile_stale_leases` sweeps stale `PENDING` jobs/pages and expired leases from authoritative Postgres state and re-enqueues idempotently. |
| **R-04** | **Duplicate Celery delivery corrupts completed pages** | High (acks_late) | Data corruption / count skew | Conditional `UPDATE ... WHERE status != 'COMPLETED'`, `attempt_token` `UNIQUE` + `ON CONFLICT DO NOTHING`, and `COUNT(*) FILTER (...)` inside `jobs ... FOR UPDATE`. |
| **R-05** | **Remote GPU compromises PostgreSQL or S3** | Medium | Data breach | Zero DB packages/creds on GPU host (Rule 4), `gpu_worker` Redis ACL, just-in-time 300 s read-only presigned GET URLs, and SHA-256 verification. |
| **R-06** | **CUDA OOM on large/variable scanned batches** | Medium | Batch failure | `GPU_BATCH_SIZE=6`, `MAX_RENDER_PIXELS=16M` DPI clamp, recursive batch-halving on OOM (`_run_with_oom_halving`), and single-image fault isolation. |
| **R-07** | **Silent text loss on mixed/broken-font pages** | Medium | Accuracy loss | Broken-font mojibake + mixed pages route to `UNCERTAIN`; `HYBRID_MERGE` preserves both raw `embedded_text` and `ocr_text` + normalized bbox overlap flags in `extraction_metadata` JSONB. |
| **R-08** | **Orphaned S3 objects or leaked staging rows** | Medium | Storage bloat | 6-step upload cleanup + periodic `cleanup_orphaned_staging` + `cleanup_expired_retention` + Rule 14 post-commit temp PNG deletion. |
