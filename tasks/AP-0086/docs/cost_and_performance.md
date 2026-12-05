# Cost & Performance Analysis (`docs/cost_and_performance.md`)

Per Engineering Rules 16 and 17:
- **Zero fabricated metrics**: No latency, throughput, CER/WER, or VRAM claim is presented as verified unless measured empirically against real runs (recorded in `docs/test_report.md` and `sample_outputs/accuracy_report.json`).
- **Clear separation**: Measured `Mode A` resource usage (`CPU-seconds`, `OCR-seconds`, `storage bytes`) is kept strictly separate from configurable cloud unit-price assumptions.

---

## 1. Cost Optimisation Architecture Mechanisms

1. **Selective Page Routing (Avoiding Unnecessary OCR)**:
   - `BLANK` pages (`printable_char_count <= 10`, `image_coverage <= 0.02`) incur **0** rendering and **0** OCR cost (`SKIPPED_BLANK`).
   - `DIGITAL` pages extract embedded text directly on cheap CPU workers (`CPU_PYMUPDF`) without PNG rendering or GPU OCR.
   - Only `SCANNED` and `UNCERTAIN` pages render PNGs (`DEFAULT_OCR_DPI=200`, clamped to `16 MP`) and enter `q.gpu_ocr`.
2. **SHA-256 Deduplication & In-Progress Coalescing**:
   - Identical PDFs from the same tenant reuse completed page results (`deduplicated=true`) or coalesce onto active jobs (`WAITING_DEDUP`, `coalesced=true`), eliminating duplicate inspection, rendering, and OCR compute.
3. **Ephemeral Mode B GPU Execution**:
   - Remote GPU worker (`scripts/gpu_worker_bootstrap.sh`) connects only when needed and auto-terminates after `GPU_IDLE_SHUTDOWN_SECONDS` (default `900 s`) when `q.gpu_ocr` is empty.
4. **Temporary PNG Lifecycle & Retention Policies**:
   - Rendered PNGs (`pages/{job_id}/{page_number}.png`) are deleted immediately after DB commit (`RETENTION_TEMP_IMAGES_HOURS=24` only for `FAILED` diagnostics); original PDFs, extracted text, and metadata follow configurable retention (`30` days default, `14` days for failed jobs).

---

## 2. Configurable Cost Formula (Measured Usage x Unit-Price Assumptions)

To estimate cloud cost per 1,000 pages from measured Mode A/Mode B timings without fabricating provider rates, parameterize the four unit prices for your target cloud region:

| Input Variable | Description | Example Placeholder Variable |
|---|---|---|
| $P_{\text{cpu}}$ | CPU worker vCPU-hour rate ($/hr) | `UNIT_PRICE_CPU_PER_HOUR` |
| $P_{\text{gpu}}$ | GPU VM hourly rate ($/hr, e.g., T4/L4 instance) | `UNIT_PRICE_GPU_PER_HOUR` |
| $P_{\text{s3}}$ | Object storage rate ($/GB-month) | `UNIT_PRICE_S3_PER_GB_MONTH` |
| $P_{\text{db}}$ | Managed Postgres + Redis hourly amortized share | `UNIT_PRICE_DATA_PLANE_PER_HOUR` |

Given measured workload mix ($f_{\text{dig}}, f_{\text{scan}}, f_{\text{unc}}, f_{\text{blank}}$ summing to 1.0) and measured mean per-page durations ($t_{\text{inspect}}$, $t_{\text{cpu}}$, $t_{\text{ocr}}$ in seconds):

$$\text{Compute Cost per 1,000 pages} = 1000 \times \left[ (t_{\text{inspect}} + f_{\text{dig}} t_{\text{cpu}}) \cdot \frac{P_{\text{cpu}}}{3600} + (f_{\text{scan}} + f_{\text{unc}}) \cdot t_{\text{ocr}} \cdot \frac{P_{\text{ocr\_worker}}}{3600} \right]$$

Where $P_{\text{ocr\_worker}}$ is $P_{\text{cpu}}$ for Mode A (`execution_device="cpu"`) or $P_{\text{gpu}}$ for Mode B (`execution_device="cuda:0"`).

---

## 3. Empirical Measurements

- Measured per-archetype routing accuracy, CER, WER, P50/P95 per-page latency, peak RSS / `tracemalloc` memory, and Locust stepped concurrency results (`accepted`, `429`, `503`, `processed`) are recorded exclusively in [`docs/test_report.md`](test_report.md) and `sample_outputs/accuracy_report.json` after executing against the live stack.
