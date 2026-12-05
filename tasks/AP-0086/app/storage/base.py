from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class StorageBackend(ABC):
    """Abstract object storage interface for original PDFs and temporary page PNGs."""

    @abstractmethod
    def upload_file(
        self, key: str, file_path: Path, content_type: str = "application/pdf"
    ) -> int:
        """Upload a local file and return uploaded byte size."""

    @abstractmethod
    def upload_bytes(self, key: str, data: bytes, content_type: str = "image/png") -> int:
        """Upload raw bytes and return uploaded byte size."""

    @abstractmethod
    def head_object(self, key: str) -> int | None:
        """Return object byte size if present, or None if missing."""

    @abstractmethod
    def download_file(self, key: str, dest_path: Path) -> None:
        """Download an object to a local destination path."""

    @abstractmethod
    def download_bytes(self, key: str) -> bytes:
        """Download an object directly into memory."""

    @abstractmethod
    def delete_object(self, key: str) -> None:
        """Delete an object (no-op if already absent)."""

    @abstractmethod
    def list_keys(self, prefix: str) -> list[str]:
        """List object keys matching the given prefix."""

    @abstractmethod
    def generate_presigned_get_url(self, key: str, expires_seconds: int = 300) -> str:
        """Generate a short-lived GET URL for an object."""

    @abstractmethod
    def health_check(self) -> bool:
        """Verify storage backend connectivity."""

    @abstractmethod
    def ensure_bucket(self) -> None:
        """Ensure underlying storage container/bucket exists."""
