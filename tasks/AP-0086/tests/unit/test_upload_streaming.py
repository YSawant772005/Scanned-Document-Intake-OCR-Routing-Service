from __future__ import annotations

import asyncio
import pathlib
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from app.api import deps
from app.api.documents import _stream_multipart_pdf_to_temp
from app.core.config import Settings
from app.core.exceptions import (
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    UploadTimeoutError,
)
from app.main import create_app
from app.services.admission import AdmissionLease
from app.storage.local import LocalStorageBackend


class _DummyBegin:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None


class _DummySession:
    def begin(self):
        return _DummyBegin()

    def add(self, _obj):
        pass

    async def execute(self, _stmt):
        return SimpleNamespace(first=lambda: None, scalar_one=lambda: None, scalars=lambda: [])

    async def flush(self):
        pass

    def in_transaction(self):
        return False

    async def rollback(self):
        pass


class _DummyAdmission:
    def __init__(self) -> None:
        self.redis_client = None
        self.acquired = 0
        self.released = 0

    async def acquire_upload_lease(
        self, tenant_id: str, content_length: int | None
    ) -> AdmissionLease:
        self.acquired += 1
        return AdmissionLease(
            lease_id=f"lease-{self.acquired}",
            tenant_id=tenant_id,
            backend="redis",
            reserved_bytes=content_length or 1024,
        )

    async def release_upload_lease(self, lease: AdmissionLease) -> None:
        if not lease.released:
            lease.released = True
            self.released += 1


class _DummyOutbox:
    def publish_event(self, *_args, **_kwargs) -> bool:
        return True


def _build_multipart_body(filename: str, content: bytes, boundary: str = "ap0086boundary") -> bytes:
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()


def _make_streaming_request(
    chunks: list[tuple[float, bytes]], boundary: str = "ap0086boundary"
) -> Request:
    async def receive():
        if not chunks:
            return {"type": "http.request", "body": b"", "more_body": False}
        delay, data = chunks.pop(0)
        if delay > 0:
            await asyncio.sleep(delay)
        return {"type": "http.request", "body": data, "more_body": bool(chunks)}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/documents",
        "headers": [
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
        ],
    }
    return Request(scope, receive=receive)


@pytest.mark.asyncio
async def test_upload_rejects_non_pdf_415_and_cleans_temp_file(
    tmp_path: pathlib.Path, unit_settings: Settings
) -> None:
    app = create_app()
    admission = _DummyAdmission()
    storage = LocalStorageBackend(unit_settings)

    app.dependency_overrides[deps.get_app_settings] = lambda: unit_settings
    app.dependency_overrides[deps.get_admission_controller] = lambda: admission
    app.dependency_overrides[deps.get_storage] = lambda: storage
    app.dependency_overrides[deps.get_outbox_service] = lambda: _DummyOutbox()

    async def _fake_session():
        yield _DummySession()

    from app.database.session import get_async_session

    app.dependency_overrides[get_async_session] = _fake_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/documents",
            headers={"Authorization": "Bearer dev-token-ap0086"},
            files={"file": ("not_a_pdf.txt", b"HELLO NOT A PDF", "text/plain")},
        )

    assert resp.status_code == 415
    assert admission.acquired == 1
    assert admission.released == 1
    assert list(pathlib.Path(unit_settings.UPLOAD_TEMP_DIR).iterdir()) == []


@pytest.mark.asyncio
async def test_upload_rejects_oversized_413_and_cleans_temp_file(
    tmp_path: pathlib.Path, unit_settings: Settings
) -> None:
    small_settings = unit_settings.model_copy(update={"MAX_UPLOAD_BYTES": 100})
    app = create_app()
    admission = _DummyAdmission()
    storage = LocalStorageBackend(small_settings)

    app.dependency_overrides[deps.get_app_settings] = lambda: small_settings
    app.dependency_overrides[deps.get_admission_controller] = lambda: admission
    app.dependency_overrides[deps.get_storage] = lambda: storage
    app.dependency_overrides[deps.get_outbox_service] = lambda: _DummyOutbox()

    async def _fake_session():
        yield _DummySession()

    from app.database.session import get_async_session

    app.dependency_overrides[get_async_session] = _fake_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/documents",
            headers={"Authorization": "Bearer dev-token-ap0086"},
            files={"file": ("big.pdf", b"%PDF-1.7\n" + b"X" * 250, "application/pdf")},
        )

    assert resp.status_code == 413
    assert admission.acquired == 1
    assert admission.released == 1
    assert list(pathlib.Path(small_settings.UPLOAD_TEMP_DIR).iterdir()) == []


@pytest.mark.asyncio
async def test_stream_multipart_slow_rate_and_chunk_timeout_408(
    tmp_path: pathlib.Path, unit_settings: Settings
) -> None:
    # 1. Chunk timeout -> UploadTimeoutError (408)
    timeout_settings = unit_settings.model_copy(
        update={"UPLOAD_CHUNK_TIMEOUT_SEC": 0.05, "UPLOAD_TOTAL_TIMEOUT_SEC": 2.0}
    )
    body = _build_multipart_body("slow.pdf", b"%PDF-1.7\nhello")
    req_timeout = _make_streaming_request([(0.0, body[:20]), (0.2, body[20:])])
    with pytest.raises(UploadTimeoutError) as exc_info:
        await _stream_multipart_pdf_to_temp(
            req_timeout, tmp_path / "timeout.pdf", timeout_settings
        )
    assert exc_info.value.status_code == 408

    # 2. Slow transfer rate below MIN_UPLOAD_RATE_BPS after grace -> UploadTimeoutError (408)
    slow_settings = unit_settings.model_copy(
        update={
            "UPLOAD_CHUNK_TIMEOUT_SEC": 2.0,
            "UPLOAD_TOTAL_TIMEOUT_SEC": 2.0,
            "UPLOAD_RATE_GRACE_SEC": 0.05,
            "MIN_UPLOAD_RATE_BPS": 100_000,
        }
    )
    req_slow = _make_streaming_request([(0.0, body[:30]), (0.1, body[30:40]), (0.1, body[40:])])
    with pytest.raises(UploadTimeoutError, match="minimum threshold"):
        await _stream_multipart_pdf_to_temp(req_slow, tmp_path / "slow.pdf", slow_settings)

    # 3. Direct non-PDF stream raises UnsupportedMediaTypeError (415)
    bad_body = _build_multipart_body("bad.pdf", b"NOTPDF-12345")
    req_bad = _make_streaming_request([(0.0, bad_body)])
    with pytest.raises(UnsupportedMediaTypeError):
        await _stream_multipart_pdf_to_temp(req_bad, tmp_path / "bad.pdf", unit_settings)

    # 4. Direct oversized stream raises PayloadTooLargeError (413)
    tiny_settings = unit_settings.model_copy(update={"MAX_UPLOAD_BYTES": 12})
    big_body = _build_multipart_body("big.pdf", b"%PDF-1.7\n" + b"0" * 50)
    req_big = _make_streaming_request([(0.0, big_body)])
    with pytest.raises(PayloadTooLargeError):
        await _stream_multipart_pdf_to_temp(req_big, tmp_path / "big.pdf", tiny_settings)
