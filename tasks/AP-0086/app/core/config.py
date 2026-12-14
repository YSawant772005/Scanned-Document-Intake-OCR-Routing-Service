from __future__ import annotations

import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

QUEUE_INSPECT = "q.inspect"
QUEUE_CPU = "q.cpu"
QUEUE_GPU_OCR = "q.gpu_ocr"
QUEUE_PERSIST = "q.persist"
QUEUE_MAINTENANCE = "q.maintenance"

TASK_INSPECT_DOCUMENT = "app.workers.tasks_inspect.inspect_document"
TASK_CPU_EXTRACT = "app.workers.tasks_cpu.extract_cpu_chunk"
TASK_GPU_OCR = "app.workers.tasks_gpu.run_gpu_ocr_batch"
TASK_PERSIST_OCR = "app.workers.tasks_persist.persist_ocr_results"
TASK_DELIVER_WEBHOOK = "app.workers.tasks_maintenance.deliver_job_webhook"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App & Auth
    APP_ENV: str = "development"
    LOG_LEVEL: str = "INFO"
    API_TOKENS_JSON: str = '{"tenant-default": ["dev-token-ap0086"]}'
    GPU_SIGNER_TOKENS: str = "dev-gpu-signer-token"
    INTERNAL_API_BASE_URL: str = "http://nginx:80"

    # Database & PgBouncer
    DATABASE_URL: str = "postgresql+asyncpg://app_user:app_password@pgbouncer:6432/ap0086"
    DATABASE_SYNC_URL: str = "postgresql+psycopg://app_user:app_password@pgbouncer:6432/ap0086"
    DATABASE_DIRECT_URL: str | None = None
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    WORKER_DB_POOL_SIZE: int = 4
    WORKER_DB_MAX_OVERFLOW: int = 2

    # Redis & Celery
    REDIS_URL: str = "redis://:app_redis_pass@redis:6379/0"
    CELERY_BROKER_URL: str = "redis://:app_redis_pass@redis:6379/0"
    CELERY_RESULT_BACKEND: str = "redis://:app_redis_pass@redis:6379/1"
    CELERY_VISIBILITY_TIMEOUT: int = 1800
    CELERY_WORKER_ROLE: Literal["all", "inspect", "cpu", "gpu", "persist", "beat"] = "all"
    WORKER_INCLUDE_MODULES: str | None = None
    CPU_CHUNK_SIZE: int = 20
    GPU_BATCH_SIZE: int = 6

    # Storage
    STORAGE_BACKEND: Literal["s3", "local"] = "s3"
    S3_ENDPOINT_URL: str = "http://minio:9000"
    S3_PUBLIC_ENDPOINT_URL: str | None = None
    S3_ACCESS_KEY: str = "minioadmin"
    S3_SECRET_KEY: str = "minioadmin"
    S3_BUCKET: str = "ap0086-docs"
    S3_REGION: str = "us-east-1"
    S3_USE_SSL: bool = False
    LOCAL_STORAGE_DIR: str = Field(
        default_factory=lambda: str(Path(tempfile.gettempdir()) / "ap0086_storage")
    )
    PRESIGN_TTL_SECONDS: int = 300

    # Upload & Admission Control
    UPLOAD_TEMP_DIR: str = Field(
        default_factory=lambda: str(Path(tempfile.gettempdir()) / "ap0086_uploads")
    )
    MAX_UPLOAD_BYTES: int = 52_428_800
    UPLOAD_CHUNK_TIMEOUT_SEC: float = 15.0
    UPLOAD_TOTAL_TIMEOUT_SEC: float = 90.0
    MIN_UPLOAD_RATE_BPS: int = 65_536
    UPLOAD_RATE_GRACE_SEC: float = 5.0
    MAX_INFLIGHT_UPLOADS: int = 40
    API_REPLICA_COUNT: int = 2
    MAX_TEMP_DISK_BYTES: int = 2_147_483_648
    MIN_FREE_DISK_BYTES: int = 1_073_741_824
    MAX_PENDING_JOBS: int = 500
    RESUME_PENDING_JOBS: int = 425
    MAX_PENDING_PAGES: int = 10_000
    RESUME_PENDING_PAGES: int = 8_500
    MAX_QUEUE_DEPTH: int = 2_000
    RESUME_QUEUE_DEPTH: int = 1_700
    RATE_LIMIT_PER_TOKEN: int = 120
    RATE_LIMIT_BURST: int = 30
    REDIS_REQUIRED_FOR_ADMISSION: bool = False

    # PDF, Classification & OCR
    MAX_PDF_PAGES: int = 500
    MAX_PDF_PAGE_WIDTH_PT: float = 14_400.0
    MAX_PDF_PAGE_HEIGHT_PT: float = 14_400.0
    DEFAULT_OCR_DPI: int = 300
    MAX_OCR_DPI: int = 300
    MAX_RENDER_PIXELS: int = 16_000_000
    OCR_PROVIDER: Literal["paddle", "rapidocr", "mock"] = "paddle"
    OCR_USE_GPU: bool = False
    OCR_LANG: str = "en"
    PREPROCESS_ENABLED: bool = True

    # Retries, Leases & Retention
    MAX_INSPECT_RETRIES: int = 3
    MAX_CPU_RETRIES: int = 4
    MAX_GPU_RETRIES: int = 4
    MAX_PERSIST_RETRIES: int = 5
    INSPECT_LEASE_SECONDS: int = 300
    WORKER_LEASE_SECONDS: int = 300
    STALE_PENDING_SECONDS: int = 120
    OUTBOX_POLL_INTERVAL_SECONDS: float = 5.0
    RECONCILE_INTERVAL_SECONDS: float = 30.0
    STAGING_UPLOAD_TTL_MINUTES: int = 30
    RETENTION_TEMP_IMAGES_HOURS: int = 24
    RETENTION_ORIGINAL_PDF_DAYS: int = 30
    RETENTION_EXTRACTED_TEXT_DAYS: int = 30
    RETENTION_OCR_METADATA_DAYS: int = 30
    RETENTION_FAILED_JOBS_DAYS: int = 14

    WEBHOOK_ALLOW_HTTP: bool = False
    WEBHOOK_ALLOWED_HOSTS: str = ""
    WEBHOOK_TIMEOUT_SECONDS: float = 5.0
    WEBHOOK_MAX_RETRIES: int = 3


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def clear_settings_cache() -> None:
    get_settings.cache_clear()
