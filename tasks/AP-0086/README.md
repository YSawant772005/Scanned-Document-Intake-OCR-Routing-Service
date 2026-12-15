<p align="center">
  <img src="docs/assets/hero_banner.png" alt="AP-0086 Scanned Document Intake & OCR Routing Service Banner" width="100%" />
</p>

<h1 align="center">AP-0086: Scalable Scanned Document Intake & OCR Routing Service</h1>

<p align="center">
  <b>Engineered by <a href="https://github.com/YSawant772005">Yash Sawant (@YSawant772005)</a></b> · Asynchronous PDF Intake · Intelligent CPU/GPU Routing · Transactional Outbox &amp; DB-Lease Recovery
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11" />
  <img src="https://img.shields.io/badge/FastAPI-0.115+-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-16_+_PgBouncer-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL 16" />
  <img src="https://img.shields.io/badge/Celery-Redis_7.4-DC382D?style=for-the-badge&logo=redis&logoColor=white" alt="Redis & Celery" />
  <img src="https://img.shields.io/badge/OCR-PaddleOCR_%7C_RapidOCR-0EA5E9?style=for-the-badge" alt="PaddleOCR / RapidOCR" />
  <img src="https://img.shields.io/badge/Author-%40YSawant772005-10B981?style=for-the-badge&logo=github&logoColor=white" alt="Author @YSawant772005" />
</p>

---

An asynchronous, fault-tolerant, cost-optimised PDF intake and intelligent page-routing service built strictly under `tasks/AP-0086/`.

The service ingests PDF uploads via multi-replica FastAPI instances behind Nginx, persists documents in MinIO/S3 and authoritative state in PostgreSQL (via PgBouncer transaction pooling), inspects every page with PyMuPDF (`fitz`), and routes pages selectively:

- **`DIGITAL`** pages -> fast CPU embedded text extraction (`q.cpu`, `CPU_PYMUPDF`, `execution_device="cpu"`).
- **`SCANNED`** pages -> on-demand PNG rendering (`DEFAULT_OCR_DPI=300`, clamped to `MAX_RENDER_PIXELS=16_000_000`) with coarse `0°/90°/180°/270°` + fine `-18°..+18°` orientation correction routed to isolated OCR workers (`q.gpu_ocr`, `GPU_PADDLEOCR` on remote CUDA `cuda:0` in Mode B or `CPU_OCR_FALLBACK` on `cpu` in Mode A) with row-aware table & multi-column ordering.
- **`BLANK`** pages -> skipped immediately during inspection (`SKIPPED_BLANK`, `execution_device="none"`).
- **`UNCERTAIN`** / mixed pages (text + large raster image, low alphanumeric ratio, or broken-font mojibake) -> extracts embedded text during inspection, runs OCR on `q.gpu_ocr`, preserves **both** raw sources and bounding boxes in `extraction_metadata` JSONB, and builds deterministic reading-order text in `q.persist` (`HYBRID_MERGE`).

---

## Architecture Walkthrough Video & Live API Showcase

<p align="center">
  <a href="https://github.com/YSawant772005/Scanned-Document-Intake-OCR-Routing-Service/raw/main/tasks/AP-0086/docs/assets/AP-0086_LinkedIn_Showcase.mp4">
    <img src="docs/assets/AP-0086_Showcase_Preview.gif" alt="AP-0086 Remotion Walkthrough Video Preview (Click to Watch 1080p MP4 with Audio)" width="100%" />
  </a>
  <br/>
  <sub><b>▶ Click above to play the full 77s 1080p Remotion walkthrough with narration & captions</b> · <a href="docs/assets/AP-0086_LinkedIn_Showcase.mp4">View MP4 in Repo</a> · <a href="docs/linkedin_post.md">Read Project Summary Post</a></sub>
</p>

<p align="center">
  <img src="docs/assets/workbench_3d.png" alt="AP-0086 Interactive 3D Testing & Extraction Workbench" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/benchmark_results.png" alt="AP-0086 Empirical Verification & Benchmark Summary" width="100%" />
</p>

<details>
<summary><b>Interactive Swagger / OpenAPI 3.1 Screenshots (Click to Expand)</b></summary>

<p align="center">
  <img src="docs/assets/swagger_overview.png" alt="AP-0086 Live Swagger UI Endpoint Overview" width="95%" />
</p>
<p align="center">
  <img src="docs/assets/swagger_upload.png" alt="POST /api/v1/documents Multipart Binary Upload Field" width="95%" />
</p>

</details>

---

## Architecture Overview

```mermaid
flowchart TB
    Clients["Intake Clients"] -->|"HTTP / Bearer Token + Idempotency-Key"| Nginx["Nginx Reverse Proxy\n(least_conn, passive health, proxy_request_buffering off)"]

    subgraph Core["Stateless API Tier & Core Data Plane"]
        Nginx --> API1["FastAPI Replica 1\n(pool 10+5)"]
        Nginx --> API2["FastAPI Replica 2\n(pool 10+5)"]
        API1 & API2 <-->|"Atomic Lua Admission\n& Token Rate Limit"| Redis[("Redis 7.4\nAOF everysec + ACLs")]
        API1 & API2 -->|"Transaction Pooling"| PgBouncer["PgBouncer\n(max_db=60, default=45, reserve=10)"]
        PgBouncer --> PG[("PostgreSQL 16\nAuthoritative State + Outbox")]
        API1 & API2 -->|"Stream PDF & head_object"| S3[("MinIO / S3\nOriginal PDFs & Temp PNGs")]
        Beat["Maintenance Beat\nOutbox Relay + DB-Lease Reconciler\n+ Orphan & Retention Cleaner"] --> PgBouncer
        Beat --> Redis
        Beat --> S3
    end

    subgraph CPU["Trusted CPU Workers"]
        W_Inspect["worker-inspect (q.inspect)"]
        W_CPU["worker-cpu (q.cpu)"]
        W_Persist["worker-persist (q.persist)"]
    end

    subgraph GPU["Isolated OCR Tier (Zero DB Credentials)"]
        W_GPU["worker-ocr-fallback (Mode A cpu)\nor Remote CUDA Worker (Mode B cuda:0)"]
    end

    Redis --> W_Inspect & W_CPU & W_Persist
    W_Inspect & W_CPU & W_Persist --> PgBouncer
    W_Inspect & W_CPU & W_Persist --> S3
    Redis -->|"q.gpu_ocr (no URLs)"| W_GPU
    W_GPU -->|"POST /internal/v1/gpu/presign\n(X-GPU-Signer-Token)"| Nginx
    W_GPU -->|"300s Presigned S3 GET"| S3
    W_GPU -->|"Compact JSON -> q.persist"| Redis
```

---

## Architectural Decision Log (Key Trade-Offs & Justifications)

Full 15-comparison rationale & recovery notes also live in [`docs/decision_log.md`](docs/decision_log.md):

| # | Decision / Comparison | Chosen Option | Why It Fits AP-0086 & Trade-Offs |
|---|---|---|---|
| 1 | **Single vs. Multi API Replicas** | **2+ stateless FastAPI replicas behind Nginx** | Eliminates single-API SPOF (`test_kill_api1_mid_requests` passes with 0 lost jobs) with no shared local disk state; easily scales horizontally via `API_REPLICA_COUNT`. |
| 2 | **Nginx vs. Managed Load Balancer** | **Nginx (`least_conn`, passive checks) locally** / Managed ALB in cloud | Zero-cost local L7 proxy with `proxy_request_buffering off` so 50 MiB uploads stream once without double disk buffering; trade-off: OSS Nginx uses passive checks (`max_fails=3`) + `/api/v1/ready` instead of active health polling. |
| 3 | **Local Disk vs. Object Storage** | **MinIO/S3 (prod/Mode A+B)** + `LocalStorageBackend` (unit tests) | Required for stateless multi-API replicas and remote GPU workers fetching 300 s presigned GET URLs without DB/S3 keys. |
| 4 | **Single Postgres vs. Primary/Standby** | **Postgres 16 + PgBouncer** (local) / Managed Multi-AZ + PITR (prod) | Avoids brittle DIY Patroni clusters locally while preserving `pg_dump`/restore parity (`scripts/verify_backup_restore.py`); replication alone is never treated as backup. |
| 5 | **Redis + Celery vs. RabbitMQ + Celery** | **Redis 7.4 (AOF `everysec` + ACLs) + Celery** | Serves both atomic Lua admission/rate-limiting (`429`/`503`) and separate Celery queues; PostgreSQL transactional `outbox_events` + lease reconciler recovers lost Redis tasks. |
| 6 | **Combined vs. Separate Workers** | **Separate CPU (`q.inspect`, `q.cpu`, `q.persist`) & GPU (`q.gpu_ocr`)** | Prevents heavyweight OCR runtime/VRAM contention from blocking fast PyMuPDF extraction and enforces Rule 4 zero DB credentials on GPU workers. |
| 7 | **Fixed Pools vs. Autoscaling** | **Configurable fixed pools (`v1`) + Prometheus gauges** | Bounds PgBouncer connections (`54–84` backend slots) and memory deterministically; `queue_depth` exports enable KEDA/ASG scaling plus Mode B idle GPU shutdown. |
| 8 | **Single vs. Multi GPU Workers** | **1 bounded GPU worker (`c=1`, `GPU_BATCH_SIZE=6`) + OOM halving** | Prevents VRAM thrashing on single 8–16 GB GPUs; horizontally scalable by adding GPU nodes to `q.gpu_ocr`. |
| 9 | **Page-Level vs. Chunked Tasks** | **Bounded chunks (`CPU_CHUNK_SIZE=20`, `GPU_BATCH_SIZE=6`) + per-page DB checkpoints** | Avoids Redis fan-out storms on 500-page PDFs while keeping page-level retries, partial completion (`PARTIALLY_COMPLETED`), and idempotency. |
| 10 | **Local CPU OCR vs. Remote CUDA (`Mode B`)** | **Explicit `Mode A` (`RapidOCR` `cpu`) + `Mode B` (`PaddleOCR` `cuda:0`)** | Keeps local Windows dev working cleanly without faking GPU metrics, while attaching ephemeral remote CUDA VMs over SSH/WireGuard when bursts arrive. |
| 11 | **Uncertain/Mixed Page Strategy** | **Dual-source `HYBRID_MERGE` preserving raw text & OCR bboxes** | Never silently discards embedded vector text or scanned table OCR on hybrid/broken-font pages; stores full provenance in `extraction_metadata` JSONB. |
| 12 | **Webhook Delivery Safety** | **SSRF-guarded `webhook_url` + Outbox task on `q.maintenance`** | Validates HTTPS + public IP/DNS resolution both upfront (`422`) and at delivery time with `follow_redirects=False` and bounded retries. |

---

## Quickstart: Terminal Lite Mode (Recommended Low-Load Local Setup)

To avoid running 14 heavy Docker containers locally, **Terminal Lite Mode** runs only 4 tiny infra containers (`docker-compose.lite.yml`: Postgres, PgBouncer, Redis, MinIO) while FastAPI, the CPU+Beat worker, and the isolated OCR worker run natively inside `.venv`:

```powershell
cd tasks/AP-0086
.\scripts\run_terminal_lite.ps1
# Open the interactive 3D Testing & Extraction Workbench:
#   http://127.0.0.1:8088/workbench
# Stop everything cleanly:
.\scripts\stop_terminal_lite.ps1
```

For **zero local Docker containers** using free-tier cloud services (Neon Postgres + Upstash Redis + Cloudflare R2), see [Cloud Offload Guide](docs/cloud_offload.md) and [`.env.cloud.example`](.env.cloud.example).

---

## Quickstart: Mode A (Full Local Docker Compose)

Mode A runs the full multi-replica API, Nginx, PostgreSQL 16, PgBouncer, Redis (AOF + ACLs), MinIO, CPU workers (`inspect`, `cpu`, `persist`, `beat`), local CPU OCR fallback (`worker-ocr-fallback` using `rapidocr`), Prometheus, and Grafana.

### Prerequisites
- Docker Desktop / Docker Engine with `docker compose`
- Python 3.11+ (for Terminal Lite mode, unit tests, scripts, and Locust)

### 1. Start the Stack
```powershell
cd tasks/AP-0086
copy .env.example .env
docker compose up -d --build
```

Exposed host ports (`docker-compose.yml`):
- Nginx API Gateway: `http://localhost:8088` (`NGINX_HOST_PORT=8088` to avoid Windows System `PID 4` conflict on `8080`)
- **3D Testing Workbench**: `http://localhost:8088/workbench`
- **Swagger / OpenAPI UI**: `http://localhost:8088/docs`
- PostgreSQL 16 (direct): `localhost:15432`
- PgBouncer: `localhost:16432`
- Redis 7.4: `localhost:6379` (`app_user` / `app_redis_pass`)
- MinIO API / Console: `http://localhost:9000` / `http://localhost:9001`
- Prometheus: `http://localhost:9090`
- Grafana: `http://localhost:3000` (`admin` / `admin`)

### 2. Verify Readiness
```powershell
curl http://localhost:8088/api/v1/health
curl http://localhost:8088/api/v1/ready
```

### 3. Submit a PDF and Poll Results
```powershell
curl.exe -X POST http://localhost:8088/api/v1/documents `
  -H "Authorization: Bearer dev-token-ap0086" `
  -F "file=@sample_data/07_mixed_packet.pdf"

curl.exe http://localhost:8088/api/v1/jobs/<job_id> -H "Authorization: Bearer dev-token-ap0086"
curl.exe "http://localhost:8088/api/v1/jobs/<job_id>/result?page=1&page_size=50" -H "Authorization: Bearer dev-token-ap0086"
```

---

## Quickstart: Mode B (Remote CUDA GPU Worker)

Mode B attaches an ephemeral remote Linux CUDA VM running `PaddleOCR` (`execution_device="cuda:0"`, `GPU_PADDLEOCR`) over an SSH or WireGuard tunnel without exposing PostgreSQL credentials or S3 write keys (Rule 4).

1. On the control-plane API replicas, set `S3_PUBLIC_ENDPOINT_URL=http://127.0.0.1:9000` (for SSH local-forward) or the WireGuard peer IP so SigV4 presigned URLs match the tunnel `Host` header.
2. On the remote GPU VM, run:
```bash
TUNNEL_MODE=ssh \
CONTROL_PLANE_SSH=ubuntu@<control-plane-host> \
GPU_SIGNER_TOKENS=dev-gpu-signer-token \
GPU_IDLE_SHUTDOWN_SECONDS=900 \
USE_DOCKER=true \
./scripts/gpu_worker_bootstrap.sh
```
The bootstrap script explicitly unsets any `DATABASE_*` / `S3_*` credentials, authenticates to Redis strictly as `gpu_worker`, consumes only `q.gpu_ocr`, calls `POST /internal/v1/gpu/presign` for just-in-time 300 s URLs, and shuts down cleanly after `GPU_IDLE_SHUTDOWN_SECONDS` idle time.

---

## API Summary

| Method & Path | Auth | Success | Description |
|---|---|---|---|
| `POST /api/v1/documents` | Bearer | `202` | Streams PDF in 64 KB chunks, checks `%PDF-` + size (`<= 50 MiB`) + admission control, validates optional SSRF-guarded `webhook_url`, deduplicates/coalesces SHA-256, commits `ACTIVE` + `PENDING` job + `OutboxEvent`. |
| `GET /api/v1/jobs` | Bearer | `200` | Paginated list of recent jobs owned by the authenticated tenant. |
| `GET /api/v1/jobs/{job_id}` | Bearer (owner) | `200` | Returns job status, page counts, progress %, and timestamps (`404` if missing or wrong tenant). |
| `GET /api/v1/jobs/{job_id}/result` | Bearer (owner) | `200` | Paginated (`page`, `page_size<=100`, `include_partial`) ordered page results with `classification`, `extraction_method`, `execution_device`, and `extraction_metadata`. |
| `GET /api/v1/jobs/{job_id}/pages/{page_number}/preview` | Bearer (owner) | `200` | Renders an on-demand visual PNG preview of any page directly from the stored original PDF. |
| `GET /api/v1/jobs/{job_id}/export` | Bearer (owner) | `200` | Downloads full-document extracted results as `format=txt` or `format=json`. |
| `GET /workbench` | Public UI | `200` | Interactive 3D pipeline UI with side-by-side visual PDF page preview, `.txt`/`.json` export, and webhook testing. |
| `POST /internal/v1/gpu/presign` | `X-GPU-Signer-Token` | `200` | Claims/extends DB page lease, skips `COMPLETED`/`FAILED` pages, issues `attempt_token` + fresh 300 s presigned S3 GET URL. |
| `GET /api/v1/health` | Public | `200` | Process liveness (`{"status": "ok"}`). |
| `GET /api/v1/ready` | Public | `200` / `503` | Verifies DB, Redis, and MinIO/S3 connectivity (2 s timeouts). |
| `GET /metrics` | Internal | `200` | Low-cardinality Prometheus metrics (`http_requests_total`, `queue_depth`, `page_duration_seconds`, `ocr_confidence`, `gpu_oom_total`). |

---

## Testing & Verification

```powershell
# 1. Host unit tests (no Docker required)
.venv\Scripts\python.exe -m pytest tests/unit -v

# 2. Linter
.venv\Scripts\ruff.exe check app scripts tests

# 3. Integration & fault-recovery tests (against running Compose stack)
.venv\Scripts\python.exe -m pytest tests/integration -v
.venv\Scripts\python.exe -m pytest tests/recovery -v

# 4. PostgreSQL backup & clean-DB restore parity check
.venv\Scripts\python.exe scripts/verify_backup_restore.py

# 5. Synthetic dataset & empirical accuracy/latency evaluation
.venv\Scripts\python.exe scripts/generate_dataset.py --out sample_data
.venv\Scripts\python.exe scripts/evaluate_accuracy.py --dataset sample_data --output sample_outputs/accuracy_report.json

# 6. Locust load & backpressure sweep
.venv\Scripts\locust.exe -f tests/load/locustfile.py --headless -u 100 -r 20 -t 30s --host http://localhost:8088
```

---

## Project Structure

```text
tasks/AP-0086/
├── alembic/                  # Alembic migrations (0001_initial_schema, 0002_add_job_webhook_url)
├── app/
│   ├── api/                  # FastAPI routes (documents, jobs, internal, health)
│   ├── core/                 # Config, security, logging redaction, metrics, exceptions
│   ├── database/             # SQLAlchemy 2.0 models & PgBouncer-safe engines
│   ├── schemas/              # Pydantic v2 request/response contracts
│   ├── services/             # PDF inspector, CPU extractor, preprocessor, text merger, OCR engine, admission, outbox
│   ├── storage/              # StorageBackend (S3/MinIO + dedicated SigV4 presign client, Local)
│   └── workers/              # Role-scoped Celery app, inspect/cpu/gpu/persist/maintenance tasks, finalizer
├── deploy/                   # Nginx, PgBouncer, Postgres init, Redis ACLs, Prometheus, Grafana
├── docs/                     # Architecture, assets/, schema, API contracts, decision log, security, risks, perf, test report
│   ├── sample_data/              # Generated synthetic evaluation PDFs + manifest.json
│   ├── sample_outputs/           # Measured evaluation (accuracy_report.json) & 07_mixed_packet_sample_output.{json,txt}
├── scripts/                  # Dataset generator, accuracy & GPU batch benchmarks, backup/restore verifier, bootstrap
├── tests/                    # unit/, integration/, recovery/, load/locustfile.py
├── Dockerfile
├── Dockerfile.gpu
├── docker-compose.yml
├── LICENSE
└── postman_collection.json
```

---

## Documentation Index

- [Architecture & Diagrams](docs/architecture.md)
- [Database Schema & Connection Budget](docs/database_schema.md)
- [API Contracts](docs/api_contracts.md)
- [Architectural Decision Log (All 15 Comparisons)](docs/decision_log.md)
- [Security Controls & Isolation](docs/security.md)
- [Risk Register & Operational Boundaries](docs/risk_register.md)
- [Cost & Performance Analysis](docs/cost_and_performance.md)
- [Testing Strategy](docs/testing_strategy.md)
- [Test & Benchmark Report](docs/test_report.md)

---

## Author & Copyright

- **Author**: Yash Sawant ([@YSawant772005](https://github.com/YSawant772005))
- **Repository**: [Scanned-Document-Intake-OCR-Routing-Service](https://github.com/YSawant772005/Scanned-Document-Intake-OCR-Routing-Service)
- **License**: Copyright &copy; 2026 Yash Sawant (`@YSawant772005`). All rights reserved — see [LICENSE](LICENSE).
