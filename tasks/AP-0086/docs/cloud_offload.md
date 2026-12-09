# Lightweight Execution Modes: Terminal Lite & Zero-Docker Cloud Offload

Running the full 14-container `docker-compose.yml` stack locally mirrors multi-replica Nginx + PgBouncer + Prometheus + Grafana, which can consume significant RAM/CPU on a laptop. Use one of these two lightweight options during day-to-day testing.

---

## Option 1: Terminal Lite Mode (Recommended Local Mode)

**Docker runs only 4 tiny infra containers** (`postgres`, `pgbouncer`, `redis`, `minio` in [`docker-compose.lite.yml`](../docker-compose.lite.yml) with strict memory caps), while FastAPI + Celery run natively inside your Windows `.venv` terminal using `--pool=threads`:

```powershell
cd tasks/AP-0086
.\scripts\run_terminal_lite.ps1
```

What it starts:
1. **Docker Infra (`docker-compose.lite.yml`)**: Postgres 16 (`256m`), PgBouncer (`64m`), Redis 7.4 (`128m`), MinIO (`256m`) — zero Python/Prometheus/Grafana containers.
2. **Native FastAPI (`127.0.0.1:8088`)**: Serves API + Swagger (`/docs`) + **3D Testing Workbench (`/workbench`)**.
3. **Native Trusted CPU + Beat Worker**: Consumes `q.inspect,q.cpu,q.persist,q.maintenance` with `--pool=threads`.
4. **Native Isolated OCR Worker (`Rule 3 & Rule 4`)**: Consumes `q.gpu_ocr` via `gpu_worker` Redis ACL with `DATABASE_URL=""` and `S3_ACCESS_KEY=""`.

Stop cleanly anytime:
```powershell
.\scripts\stop_terminal_lite.ps1
```

---

## Option 2: Zero-Docker Cloud Offload

If you want **0 local Docker containers** on your laptop:
1. Provision free-tier cloud data services:
   - **PostgreSQL 16**: [Neon](https://neon.tech) or [Supabase](https://supabase.com)
   - **Redis**: [Upstash](https://upstash.com) (`rediss://...`)
   - **S3 Storage**: [Cloudflare R2](https://www.cloudflare.com/developer-platform/products/r2/) or AWS S3
2. Copy [`.env.cloud.example`](../.env.cloud.example) to `.env` and fill in your cloud URLs/keys.
3. Run Alembic migrations once:
   ```powershell
   .venv\Scripts\alembic.exe upgrade head
   ```
4. Launch the API + native workers without Docker infrastructure:
   ```powershell
   .\scripts\run_terminal_lite.ps1 -SkipDockerInfra
   ```
5. *(Optional CUDA GPU)* Attach a temporary cloud GPU VM using [`scripts/gpu_worker_bootstrap.sh`](../scripts/gpu_worker_bootstrap.sh) or deploy FastAPI + CPU worker containers to Render / Railway / Fly.io.
