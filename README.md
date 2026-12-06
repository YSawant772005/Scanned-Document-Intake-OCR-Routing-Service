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

## My Role & Product Management Contributions (@YSawant772005)

- **Role:** Product Architect & Lead Builder (Problem Framing -> Technical Specs -> Cost/Risk Trade-offs -> Implementation)
- **Product Problem Framed:** Prevented blind GPU OCR execution on digital/blank PDF pages and burst-traffic API timeouts by designing a 4-way page triage system (DIGITAL / SCANNED / BLANK / UNCERTAIN).
- **PM & Governance Artifacts Authored:** [decision_log.md](tasks/AP-0086/docs/decision_log.md), [isk_register.md](tasks/AP-0086/docs/risk_register.md), [cost_and_performance.md](tasks/AP-0086/docs/cost_and_performance.md), [pi_contracts.md](tasks/AP-0086/docs/api_contracts.md), and [	esting_strategy.md](tasks/AP-0086/docs/testing_strategy.md).
- **Key Product Judgment:** Instead of guessing on low-confidence hybrid pages, introduced the UNCERTAIN (HYBRID_MERGE) route to preserve both embedded text and OCR output for downstream auditability.

---

## Why This Service Exists

Back-office document pipelines receive PDFs of mixed qualityâ€”some purely digital, some pure scans, some blank, and some hybrid pages containing vector text alongside scanned tables or broken fonts. Running full GPU OCR unconditionally on every page wastes scarce GPU compute, while synchronous HTTP processing fails under concurrent bursts.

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

## Verified Benchmarks & Live UI Showcase

<p align="center">
  <img src="tasks/AP-0086/docs/assets/benchmark_results.png" alt="AP-0086 Empirical Verification & Benchmark Summary" width="100%" />
</p>

| Live Swagger UI (OpenAPI 3.1) | Streaming Binary PDF Upload (`Choose File`) |
|---|---|
| ![Swagger UI Overview](tasks/AP-0086/docs/assets/swagger_overview.png) | ![Swagger UI Upload](tasks/AP-0086/docs/assets/swagger_upload.png) |

---

## Quickstart (`Mode A` â€” Local Docker Compose)

All deliverable source code, tests, infrastructure configs, and documentation live inside [`tasks/AP-0086/`](tasks/AP-0086/).

```powershell
cd tasks/AP-0086
copy .env.example .env
docker compose up -d --build
```

- **Swagger UI**: `http://localhost:8088/docs` (Bearer token: `dev-token-ap0086`)
- **Health / Readiness**: `http://localhost:8088/api/v1/health` Â· `http://localhost:8088/api/v1/ready`
- **Grafana**: `http://localhost:3000` (`admin` / `admin`) Â· **Prometheus**: `http://localhost:9090` Â· **MinIO**: `http://localhost:9001`

See the full service manual in [`tasks/AP-0086/README.md`](tasks/AP-0086/README.md) and the engineering documentation under [`tasks/AP-0086/docs/`](tasks/AP-0086/docs/):
- [`architecture.md`](tasks/AP-0086/docs/architecture.md) Â· [`database_schema.md`](tasks/AP-0086/docs/database_schema.md) Â· [`api_contracts.md`](tasks/AP-0086/docs/api_contracts.md)
- [`decision_log.md`](tasks/AP-0086/docs/decision_log.md) Â· [`security.md`](tasks/AP-0086/docs/security.md) Â· [`risk_register.md`](tasks/AP-0086/docs/risk_register.md)
- [`cost_and_performance.md`](tasks/AP-0086/docs/cost_and_performance.md) Â· [`testing_strategy.md`](tasks/AP-0086/docs/testing_strategy.md) Â· [`test_report.md`](tasks/AP-0086/docs/test_report.md)

---

## Ownership & Intellectual Property Notice

- **Author**: **Yash Sawant** ([@YSawant772005](https://github.com/YSawant772005))
- **Copyright**: &copy; 2026 Yash Sawant (`@YSawant772005`). **All Rights Reserved** â€” see [`LICENSE`](LICENSE).
- Unauthorized copying, redistribution, or submission of this codebase, architecture documentation, or visual assets as third-party work is prohibited.

