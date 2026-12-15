<p align="center">
  <img src="tasks/AP-0086/docs/assets/hero_banner.png" alt="AP-0086 Scanned Document Intake & OCR Routing Service Banner" width="100%" />
</p>

<h1 align="center">Scanned Document Intake & OCR Routing Service (AP-0086)</h1>

<p align="center">
  <b>Designed &amp; Engineered by <a href="https://github.com/YSawant772005">Yash Sawant (@YSawant772005)</a></b><br/>
  Production-grade asynchronous PDF ingestion, intelligent CPU/GPU page routing, transactional outbox reliability, and fault-tolerant worker orchestration.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11" />
  <img src="https://img.shields.io/badge/FastAPI-OpenAPI_3.1-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-16_+_PgBouncer-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL 16" />
  <img src="https://img.shields.io/badge/Celery-Redis_7.4-DC382D?style=for-the-badge&logo=redis&logoColor=white" alt="Redis & Celery" />
  <img src="https://img.shields.io/badge/Object_Storage-MinIO_%2F_S3-C72E49?style=for-the-badge&logo=minio&logoColor=white" alt="MinIO / S3" />
  <img src="https://img.shields.io/badge/Observability-Prometheus_%2B_Grafana-F46800?style=for-the-badge&logo=grafana&logoColor=white" alt="Prometheus & Grafana" />
</p>

---

## My Role & Product Decisions (@YSawant772005)

- **What I Owned:** Product planning, system design, cost/risk trade-offs, and backend architecture.
- **Problem We Solved:** Companies often run expensive GPU OCR on every page of a PDF—even simple digital text pages or blank sheets—which wastes money and crashes servers during bulk uploads.
- **Key Product Choice:** Built a page-by-page router that checks each page first (`DIGITAL` -> fast CPU text read, `SCANNED` -> GPU OCR, `BLANK` -> skip). When a page looks mixed or unclear (`UNCERTAIN`), it keeps **both** text and OCR results instead of guessing.
- **Planning Docs Written:** [`decision_log.md`](tasks/AP-0086/docs/decision_log.md), [`risk_register.md`](tasks/AP-0086/docs/risk_register.md), [`cost_and_performance.md`](tasks/AP-0086/docs/cost_and_performance.md), and [`api_contracts.md`](tasks/AP-0086/docs/api_contracts.md).

---

## Why This Service Exists

Back-office document pipelines receive PDFs of mixed quality—some purely digital, some pure scans, some blank, and some hybrid pages containing vector text alongside scanned tables or broken fonts. Running full GPU OCR unconditionally on every page wastes scarce GPU compute, while synchronous HTTP processing fails under concurrent bursts.

**AP-0086** solves this with page-level intelligence, strict resource isolation, and durable Postgres-first orchestration:

| Page Classification | Routing Path | Extraction Method | Why |
|---|---|---|---|
| `DIGITAL` | CPU Worker (`q.cpu`) | `CPU_PYMUPDF` | Sub-millisecond text extraction; **zero GPU cost** |
| `SCANNED` | Isolated OCR Worker (`q.gpu_ocr`) | `GPU_PADDLEOCR` (`cuda:0`) / `CPU_OCR_FALLBACK` | Renders PNG on demand and runs micro-batched OCR with OOM halving |
| `BLANK` | Inspect Worker (`q.inspect`) | `SKIPPED_BLANK` | Skipped immediately with zero downstream compute |
| `UNCERTAIN` | Dual-Source Pipeline (`q.persist`) | `HYBRID_MERGE` | Preserves **both** raw embedded text and OCR output in auditable `extraction_metadata` JSONB |

---

## Key Architectural Highlights

- **Stateless Horizontal API Tier**: Multi-replica FastAPI behind Nginx (`least_conn`, unbuffered multipart streaming) with constant-time Bearer token auth and `Idempotency-Key` support.
- **Concurrency-Safe Admission Control**: Atomic Redis Lua lease + rate-limit script (`40` inflight uploads, `2 GiB` temp disk cap + `1 GiB` free reserve, `500` pending jobs / `425` hysteresis resume) plus a serialized PostgreSQL `admission_state` fallback if Redis goes down.
- **Authoritative PostgreSQL + Outbox + DB Leases**: PgBouncer transaction pooling (`max_db_connections=60`), 6-step `STAGING -> ACTIVE` upload verification, SHA-256 deduplication + `WAITING_DEDUP` coalescing, `FOR UPDATE SKIP LOCKED` Outbox Relay, and lease-based State Reconciliation.
- **Zero-DB-Access Remote GPU Worker (`Mode B`)**: Remote CUDA workers authenticate with a scoped `gpu_worker` Redis ACL, claim page leases and fetch **300 s just-in-time presigned S3 URLs** via `POST /internal/v1/gpu/presign`, and never hold PostgreSQL credentials or S3 write keys.

---

## Architecture Walkthrough Video & Live UI Showcase

<p align="center">
  <a href="https://github.com/YSawant772005/Scanned-Document-Intake-OCR-Routing-Service/raw/main/tasks/AP-0086/docs/assets/AP-0086_LinkedIn_Showcase.mp4">
    <img src="tasks/AP-0086/docs/assets/AP-0086_Showcase_Preview.gif" alt="AP-0086 Remotion Walkthrough Video Preview (Click to Watch 1080p MP4 with Audio)" width="100%" />
  </a>
  <br/>
  <sub><b>▶ Click above to play the full 77s 1080p Remotion walkthrough with narration & captions</b> · <a href="tasks/AP-0086/docs/assets/AP-0086_LinkedIn_Showcase.mp4">View MP4 in Repo</a> · <a href="tasks/AP-0086/docs/linkedin_post.md">Read Project Summary Post</a></sub>
</p>

<p align="center">
  <img src="tasks/AP-0086/docs/assets/workbench_3d.png" alt="AP-0086 Interactive 3D Testing & Extraction Workbench" width="100%" />
</p>

<p align="center">
  <img src="tasks/AP-0086/docs/assets/benchmark_results.png" alt="AP-0086 Empirical Verification & Benchmark Summary" width="100%" />
</p>

| Live Swagger UI (OpenAPI 3.1) | Streaming Binary PDF Upload (`Choose File`) |
|---|---|
| ![Swagger UI Overview](tasks/AP-0086/docs/assets/swagger_overview.png) | ![Swagger UI Upload](tasks/AP-0086/docs/assets/swagger_upload.png) |

---

## Quickstart — Lightweight Terminal Mode vs. Full Docker vs. Cloud Offload

All deliverable source code, tests, infrastructure configs, and documentation live inside [`tasks/AP-0086/`](tasks/AP-0086/).

### Option 1: Terminal Lite Mode (Recommended Local — Low Docker Load)
Runs only 4 tiny infra containers (`docker-compose.lite.yml`: Postgres, PgBouncer, Redis, MinIO) while FastAPI + Celery run natively in `.venv`:
```powershell
cd tasks/AP-0086
.\scripts\run_terminal_lite.ps1
```
- **3D Testing & Extraction Workbench**: `http://127.0.0.1:8088/workbench`
- **Swagger UI**: `http://127.0.0.1:8088/docs` (Bearer token: `dev-token-ap0086`)

### Option 2: Zero-Docker Cloud Offload
Point [`.env.cloud.example`](tasks/AP-0086/.env.cloud.example) at Neon Postgres + Upstash Redis + Cloudflare R2 and run `.\scripts\run_terminal_lite.ps1 -SkipDockerInfra` (see [`cloud_offload.md`](tasks/AP-0086/docs/cloud_offload.md)).

### Option 3: Full 14-Container Local Stack (`Mode A`)
```powershell
cd tasks/AP-0086
copy .env.example .env
docker compose up -d --build
```

- **3D Workbench / Swagger UI**: `http://localhost:8088/workbench` · `http://localhost:8088/docs` (Bearer token: `dev-token-ap0086`)
- **Health / Readiness**: `http://localhost:8088/api/v1/health` · `http://localhost:8088/api/v1/ready`
- **Grafana**: `http://localhost:3000` (`admin` / `admin`) · **Prometheus**: `http://localhost:9090` · **MinIO**: `http://localhost:9001`

See the full service manual in [`tasks/AP-0086/README.md`](tasks/AP-0086/README.md) and the engineering documentation under [`tasks/AP-0086/docs/`](tasks/AP-0086/docs/):
- [`architecture.md`](tasks/AP-0086/docs/architecture.md) · [`database_schema.md`](tasks/AP-0086/docs/database_schema.md) · [`api_contracts.md`](tasks/AP-0086/docs/api_contracts.md)
- [`decision_log.md`](tasks/AP-0086/docs/decision_log.md) · [`security.md`](tasks/AP-0086/docs/security.md) · [`risk_register.md`](tasks/AP-0086/docs/risk_register.md)
- [`cost_and_performance.md`](tasks/AP-0086/docs/cost_and_performance.md) · [`cloud_offload.md`](tasks/AP-0086/docs/cloud_offload.md) · [`testing_strategy.md`](tasks/AP-0086/docs/testing_strategy.md) · [`test_report.md`](tasks/AP-0086/docs/test_report.md)

---

## Ownership & Intellectual Property Notice

- **Author**: **Yash Sawant** ([@YSawant772005](https://github.com/YSawant772005))
- **Copyright**: &copy; 2026 Yash Sawant (`@YSawant772005`). **All Rights Reserved** — see [`LICENSE`](LICENSE).
- Unauthorized copying, redistribution, or submission of this codebase, architecture documentation, or visual assets as third-party work is prohibited.
