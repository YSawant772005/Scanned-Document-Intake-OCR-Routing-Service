from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.exceptions import StorageError
from app.storage.base import StorageBackend

try:
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover - allows importing package on minimal hosts
    boto3 = None  # type: ignore[assignment]
    BotoConfig = None  # type: ignore[assignment,misc]
    BotoCoreError = Exception  # type: ignore[assignment,misc]
    ClientError = Exception  # type: ignore[assignment,misc]


def _is_not_found_error(exc: Exception) -> bool:
    if not hasattr(exc, "response"):
        return False
    response = getattr(exc, "response", {}) or {}
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 404 or code in {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}


class S3StorageBackend(StorageBackend):
    """MinIO / S3 storage backend with a dedicated SigV4 presign client."""

    def __init__(self, settings: Settings) -> None:
        if boto3 is None or BotoConfig is None:
            raise StorageError("boto3 is required for S3StorageBackend")

        self.bucket = settings.S3_BUCKET
        self.region = settings.S3_REGION
        s3_config = BotoConfig(signature_version="s3v4")

        self._client: Any = boto3.client(
            "s3",
            endpoint_url=settings.S3_ENDPOINT_URL,
            aws_access_key_id=settings.S3_ACCESS_KEY,
            aws_secret_access_key=settings.S3_SECRET_KEY,
            region_name=settings.S3_REGION,
            use_ssl=settings.S3_USE_SSL,
            config=s3_config,
        )

        presign_endpoint = settings.S3_PUBLIC_ENDPOINT_URL or settings.S3_ENDPOINT_URL
        presign_ssl = (
            presign_endpoint.lower().startswith("https://")
            if settings.S3_PUBLIC_ENDPOINT_URL
            else settings.S3_USE_SSL
        )
        self._presign_client: Any = boto3.client(
            "s3",
            endpoint_url=presign_endpoint,
            aws_access_key_id=settings.S3_ACCESS_KEY,
            aws_secret_access_key=settings.S3_SECRET_KEY,
            region_name=settings.S3_REGION,
            use_ssl=presign_ssl,
            config=s3_config,
        )

    def ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            if not _is_not_found_error(exc):
                raise StorageError(f"Failed checking S3 bucket '{self.bucket}': {exc}") from exc
            kwargs: dict[str, Any] = {"Bucket": self.bucket}
            if self.region and self.region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
            try:
                self._client.create_bucket(**kwargs)
            except (ClientError, BotoCoreError) as create_exc:
                raise StorageError(
                    f"Failed creating S3 bucket '{self.bucket}': {create_exc}"
                ) from create_exc
        except BotoCoreError as exc:
            raise StorageError(f"Failed checking S3 bucket '{self.bucket}': {exc}") from exc

    def upload_file(
        self, key: str, file_path: Path, content_type: str = "application/pdf"
    ) -> int:
        if not file_path.is_file():
            raise StorageError(f"Source file does not exist: {file_path}")
        try:
            self._client.upload_file(
                str(file_path),
                self.bucket,
                key,
                ExtraArgs={"ContentType": content_type},
            )
            return file_path.stat().st_size
        except (ClientError, BotoCoreError, OSError) as exc:
            raise StorageError(f"Failed uploading file '{key}': {exc}") from exc

    def upload_bytes(self, key: str, data: bytes, content_type: str = "image/png") -> int:
        try:
            self._client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
            )
            return len(data)
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"Failed uploading bytes '{key}': {exc}") from exc

    def head_object(self, key: str) -> int | None:
        try:
            resp = self._client.head_object(Bucket=self.bucket, Key=key)
            return int(resp["ContentLength"])
        except ClientError as exc:
            if _is_not_found_error(exc):
                return None
            raise StorageError(f"Failed checking object '{key}': {exc}") from exc
        except BotoCoreError as exc:
            raise StorageError(f"Failed checking object '{key}': {exc}") from exc

    def download_file(self, key: str, dest_path: Path) -> None:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._client.download_file(self.bucket, key, str(dest_path))
        except (ClientError, BotoCoreError, OSError) as exc:
            raise StorageError(f"Failed downloading file '{key}': {exc}") from exc

    def download_bytes(self, key: str) -> bytes:
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=key)
            return resp["Body"].read()
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"Failed downloading bytes '{key}': {exc}") from exc

    def delete_object(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"Failed deleting object '{key}': {exc}") from exc

    def list_keys(self, prefix: str) -> list[str]:
        try:
            paginator = self._client.get_paginator("list_objects_v2")
            keys: list[str] = []
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    keys.append(item["Key"])
            return keys
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"Failed listing keys with prefix '{prefix}': {exc}") from exc

    def generate_presigned_get_url(self, key: str, expires_seconds: int = 300) -> str:
        try:
            return self._presign_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_seconds,
            )
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"Failed generating presigned URL for '{key}': {exc}") from exc

    def health_check(self) -> bool:
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return True
        except Exception:
            return False
