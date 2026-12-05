from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["endpoint", "method", "status_code"],
)

UPLOAD_BYTES_TOTAL = Counter(
    "upload_bytes_total",
    "Uploaded PDF bytes",
    ["outcome"],
)

ADMISSION_REJECTIONS_TOTAL = Counter(
    "admission_rejections_total",
    "Admission control rejections",
    ["reason"],
)

QUEUE_DEPTH = Gauge(
    "queue_depth",
    "Pending tasks per Celery queue",
    ["queue_name"],
)

PAGE_DURATION_SECONDS = Histogram(
    "page_duration_seconds",
    "Page processing duration",
    ["classification", "extraction_method", "execution_device"],
)

OCR_CONFIDENCE = Histogram(
    "ocr_confidence",
    "Page OCR confidence score",
    ["execution_device"],
)

GPU_OOM_TOTAL = Counter(
    "gpu_oom_total",
    "CUDA OOM events and batch-halving outcomes",
    ["outcome"],
)
