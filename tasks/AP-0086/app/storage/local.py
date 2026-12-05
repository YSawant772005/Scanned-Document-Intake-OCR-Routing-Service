from __future__ import annotations

import shutil
from pathlib import Path

from app.core.config import Settings
from app.core.exceptions import StorageError
from app.storage.base import StorageBackend


class LocalStorageBackend(StorageBackend):
    """Local filesystem storage backend for isolated unit tests."""

    def __init__(self, settings: Settings) -> None:
        self.root = Path(settings.LOCAL_STORAGE_DIR).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, key: str) -> Path:
        clean_key = key.lstrip("/").replace("\\", "/")
        if not clean_key:
            raise StorageError("Storage key must not be empty")
        target = (self.root / clean_key).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise StorageError(f"Invalid storage key path: {key}") from exc
        return target

    def upload_file(
        self, key: str, file_path: Path, content_type: str = "application/pdf"
    ) -> int:
        if not file_path.is_file():
            raise StorageError(f"Source file does not exist: {file_path}")
        dest = self._resolve_key(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file_path, dest)
        return dest.stat().st_size

    def upload_bytes(self, key: str, data: bytes, content_type: str = "image/png") -> int:
        dest = self._resolve_key(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return len(data)

    def head_object(self, key: str) -> int | None:
        target = self._resolve_key(key)
        if not target.is_file():
            return None
        return target.stat().st_size

    def download_file(self, key: str, dest_path: Path) -> None:
        src = self._resolve_key(key)
        if not src.is_file():
            raise StorageError(f"Object not found: {key}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest_path)

    def download_bytes(self, key: str) -> bytes:
        src = self._resolve_key(key)
        if not src.is_file():
            raise StorageError(f"Object not found: {key}")
        return src.read_bytes()

    def delete_object(self, key: str) -> None:
        target = self._resolve_key(key)
        target.unlink(missing_ok=True)

    def list_keys(self, prefix: str) -> list[str]:
        normalized_prefix = prefix.lstrip("/").replace("\\", "/")
        keys: list[str] = []
        if not self.root.exists():
            return keys
        for path in self.root.rglob("*"):
            if path.is_file():
                rel = path.relative_to(self.root).as_posix()
                if rel.startswith(normalized_prefix):
                    keys.append(rel)
        return sorted(keys)

    def generate_presigned_get_url(self, key: str, expires_seconds: int = 300) -> str:
        target = self._resolve_key(key)
        return target.as_uri()

    def health_check(self) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return self.root.is_dir()
        except OSError:
            return False

    def ensure_bucket(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
