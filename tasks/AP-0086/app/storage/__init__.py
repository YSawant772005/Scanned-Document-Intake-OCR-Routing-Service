from __future__ import annotations

from app.core.config import Settings, get_settings
from app.storage.base import StorageBackend
from app.storage.local import LocalStorageBackend
from app.storage.s3 import S3StorageBackend


def get_storage_backend(settings: Settings | None = None) -> StorageBackend:
    resolved = settings or get_settings()
    if resolved.STORAGE_BACKEND == "local":
        return LocalStorageBackend(resolved)
    return S3StorageBackend(resolved)


__all__ = [
    "LocalStorageBackend",
    "S3StorageBackend",
    "StorageBackend",
    "get_storage_backend",
]
