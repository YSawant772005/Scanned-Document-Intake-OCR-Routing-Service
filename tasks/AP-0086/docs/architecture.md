# Architecture (`docs/architecture.md`)

## 1. System Architecture

AP-0086 separates stateless HTTP intake, trusted CPU orchestration/persistence, and isolated OCR inference across four dedicated Celery queues (`q.inspect`, `q.cpu`, `q.gpu_ocr`, `q.persist`) backed by PostgreSQL 16 (via PgBouncer transaction pooling), Redis 7.4 (AOF `everysec` + ACLs), and MinIO/S3 object storage.

```mermaid
flowchart TB
    Clients["Intake Clients"] -->|"HTTPS / Bearer Token + Idempotency-Key"| Nginx["Nginx Reverse Proxy\n(least_conn, passive max_fails=3/15s,\nproxy_request_buffering off, max_body 52m)"]

    subgraph Core["Core Stateless Tier & Single-Node Data Plane (Mode A)"]
        Nginx --> API1["FastAPI Replica 1\n(pool_size=10+5)"]
        Nginx --> API2["FastAPI Replica 2\n(pool_size=10+5)"]
        API1 & API2 <-->|"Atomic Lua Admission\n& Rate Limit"| Redis[("Redis 7.4\nAOF everysec + users.acl")]
        API1 & API2 -->|"Transaction Pooling"| PgBouncer["PgBouncer\n(max_client=300, max_db=60,\ndefault=45, reserve=10)"]
        PgBouncer --> PG[("PostgreSQL 16\nmax_connections=100\nDocs, Jobs, Pages, Outbox, Leases")]
        API1 & API2 -->|"Stream PDF & head_object"| S3[("MinIO / S3 Object Storage\nOriginal PDFs & Temp PNGs")]
        Beat["worker-beat (q.maintenance)\nOutbox Relay + DB-Lease Reconciler\n+ Orphan & Retention Cleaner"] -->|"SKIP LOCKED & Lease Check"| PgBouncer
        Beat -->|"Re-enqueue Lost Tasks"| Redis
        Beat -->|"Delete Orphans / Expired"| S3
    end

    subgraph CPU_Pool["Trusted CPU Worker Pool"]
        W_Inspect["worker-inspect (q.inspect, c=2)\nPyMuPDF classify + render PNG"]
        W_CPU["worker-cpu (q.cpu, c=2)\nPyMuPDF ordered text"]
        W_Persist["worker-persist (q.persist, c=2)\nMerge + DB commit + PNG cleanup"]
    end

    subgraph GPU_Pool["Isolated OCR Tier (Zero DB Credentials)"]
        Tunnel["Mode B: SSH / WireGuard Tunnel\n(Redis ACL gpu_worker ONLY)"]
        W_GPU["Mode A: worker-ocr-fallback (RapidOCR, cpu)\nMode B: Remote GPU Worker (PaddleOCR, cuda:0)"]
    end

    Redis --> W_Inspect & W_CPU & W_Persist
    W_Inspect & W_CPU & W_Persist --> PgBouncer
    W_Inspect & W_CPU & W_Persist --> S3
    Redis -->|"q.gpu_ocr (page_ids, image_keys, sha256)"| Tunnel --> W_GPU
    W_GPU -->|"POST /internal/v1/gpu/presign (300s URL)"| Tunnel --> Nginx
    W_GPU -->|"Fresh 300s Presigned S3 GET"| S3
    W_GPU -->|"Compact OCR JSON + attempt_token -> q.persist"| Tunnel --> Redis

    subgraph Obs["Observability"]
        Prom["Prometheus"] -->|"Scrape /metrics"| API1 & API2
        Grafana["Grafana"] --> Prom
    end
```

---

## 2. Document Intake & Processing Sequence

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant N as Nginx LB
    participant A as FastAPI Replica
    participant R as Redis (Lua + Broker)
    participant S as MinIO / S3
    participant DB as PostgreSQL (PgBouncer)
    participant CI as worker-inspect (q.inspect)
    participant CC as worker-cpu (q.cpu)
    participant GO as worker-gpu / fallback (q.gpu_ocr)
    participant CP as worker-persist (q.persist)

    C->>N: POST /api/v1/documents (Bearer, Idempotency-Key?, PDF)
    N->>A: Unbuffered stream (least_conn)
    A->>A: Constant-time Bearer token -> tenant_id
    A->>R: Atomic Lua (or PG admission_state lock if Redis down)
    alt Rate limit exceeded
        A-->>C: 429 Too Many Requests (Retry-After)
    else Capacity exhausted
        A-->>C: 503 Service Unavailable (Retry-After)
    else Lease granted
        A->>A: Stream 64 KB chunks (min-rate/timeouts) -> temp file + SHA-256 + %PDF-
        A->>DB: 1. Insert Document(upload_status='STAGING')
        A->>S: 2. Upload to documents/{document_id}/original.pdf
        A->>S: 3. head_object verify exact byte_size
        A->>DB: 4. TXN: Idempotency-Key & pg_advisory_xact_lock(tenant:sha256)
        alt Duplicate COMPLETED canonical job (reprocess=false)
            A->>DB: Mark staging DEDUPLICATED + create COMPLETED cloned job
            A->>S: Delete redundant staging PDF
            A-->>C: 202 Accepted (deduplicated=true)
        else Duplicate in-progress canonical job (reprocess=false)
            A->>DB: Mark staging DEDUPLICATED + create WAITING_DEDUP follower job
            A->>S: Delete redundant staging PDF
            A-->>C: 202 Accepted (coalesced=true)
        else New or reprocessed job
            A->>DB: Commit ACTIVE doc + Job(PENDING) + OutboxEvent(PENDING, inspect:{job_id})
            A->>R: Best-effort send_task(q.inspect)
            opt Broker ACK succeeded
                A->>DB: Mark OutboxEvent PUBLISHED
            end
            A-->>C: 202 Accepted (async inspect validates pages/xref)
        end
        Note over A: finally: unlink temp file & release admission lease
    end

    R->>CI: Consume q.inspect (claim inspect_lease_expires_at)
    CI->>S: Download PDF + inspect_pdf() limits & classification
    CI->>DB: Bulk insert pages (ON CONFLICT DO NOTHING) + set PROCESSING
    CI->>R: Enqueue q.cpu chunks (DIGITAL)
    CI->>S: Render SCANNED/UNCERTAIN PNGs (DPI clamped)
    CI->>R: Enqueue q.gpu_ocr batches (image_keys + sha256, NO URLs)

    par CPU Path
        R->>CC: Consume q.cpu chunk (claim page leases)
        CC->>S: Read original PDF
        CC->>CC: extract_digital_page()
        CC->>DB: Conditional update (status != COMPLETED) + reconcile_job_completion()
    and Isolated OCR Path
        R->>GO: Consume q.gpu_ocr batch
        GO->>A: POST /internal/v1/gpu/presign (claim lease, skip terminal, 300s URL)
        GO->>S: Fetch PNGs via 300s presigned GET + verify SHA-256
        GO->>GO: preprocess_image_if_needed() + run_batch() (OOM batch-halving)
        GO->>R: Enqueue q.persist JSON + attempt_token
        R->>CP: Consume q.persist
        CP->>DB: merge_uncertain_page_text() + conditional update + reconcile_job_completion()
        CP->>S: Delete temp PNG AFTER DB commit (Rule 14)
    end
```

---

## 3. State Machines

### 3.1 Upload State Machine (`documents.upload_status`)

```mermaid
stateDiagram-v2
    direction LR
    [*] --> STAGING: Step 1 insert STAGING row
    STAGING --> ACTIVE: Step 4 head_object verified & committed
    STAGING --> DEDUPLICATED: SHA-256 / Idempotency-Key matched (staging S3 object deleted)
    STAGING --> FAILED: Stream/S3/409 failure
    STAGING --> [*]: Orphan cleaner deletes expired row > 30m TTL
    FAILED --> [*]: Orphan cleaner deletes expired row > 30m TTL
    ACTIVE --> PURGED: RETENTION_ORIGINAL_PDF_DAYS expired
```

### 3.2 Job State Machine (`jobs.status`)

```mermaid
stateDiagram-v2
    direction LR
    [*] --> PENDING: Committed with OutboxEvent(PENDING)
    PENDING --> WAITING_DEDUP: Coalesced onto active parent_job_id
    PENDING --> INSPECTING: worker-inspect claims inspect_lease_expires_at
    INSPECTING --> PENDING: Lease expired & attempt <= MAX_INSPECT_RETRIES
    INSPECTING --> PROCESSING: Pages inserted & chunks dispatched
    INSPECTING --> COMPLETED: All pages BLANK
    INSPECTING --> FAILED: PDFValidationError or max inspect retries exhausted
    PROCESSING --> COMPLETED: Atomic FOR UPDATE count: failed=0 & pending=0
    PROCESSING --> PARTIALLY_COMPLETED: Atomic FOR UPDATE count: completed>0 & failed>0 & pending=0
    PROCESSING --> FAILED: Atomic FOR UPDATE count: completed=0 & failed>0 & pending=0
    WAITING_DEDUP --> COMPLETED: Parent terminal -> propagate_followers()
    WAITING_DEDUP --> PARTIALLY_COMPLETED: Parent terminal -> propagate_followers()
    WAITING_DEDUP --> FAILED: Parent failed -> propagate_followers()
```

### 3.3 Page State Machine (`pages.status`)

```mermaid
stateDiagram-v2
    direction LR
    [*] --> PENDING: Bulk-inserted by worker-inspect
    PENDING --> COMPLETED: BLANK skipped immediately (SKIPPED_BLANK)
    PENDING --> PROCESSING: Worker/presign claims lease (worker_lease_expires_at)
    PENDING --> FAILED: Presign rejection or exhausted retries before claim
    PROCESSING --> COMPLETED: Conditional UPDATE WHERE status != COMPLETED
    PROCESSING --> RETRYING: Transient failure or expired lease < MAX_RETRIES
    PROCESSING --> FAILED: Non-retryable error or exhausted MAX_RETRIES (24h PNG retained)
    RETRYING --> PROCESSING: Reclaimed by worker or reconciler
    RETRYING --> FAILED: Exhausted MAX_RETRIES / non-retryable error (24h PNG retained)
```
