from __future__ import annotations

import socket
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import deps
from app.core.config import Settings
from app.database.session import get_async_session
from app.main import create_app
from app.services.webhook import (
    WebhookValidationError,
    deliver_job_webhook_sync,
    validate_webhook_url,
)


def test_validate_webhook_url_blocks_ssrf_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    strict = Settings(WEBHOOK_ALLOW_HTTP=False, WEBHOOK_ALLOWED_HOSTS="")

    # Disallowed schemes & local hosts
    for bad_url in (
        "http://example.com/hook",
        "ftp://example.com/hook",
        "https://user:pass@example.com/hook",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.8/internal",
        "https://192.168.1.50/hook",
        "https://service.internal/hook",
        "https://printer.local/hook",
    ):
        with pytest.raises(WebhookValidationError):
            validate_webhook_url(bad_url, strict, resolve_dns=True)

    # DNS rebinding / hostname resolving to private IP
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.16.0.4", 443))],
    )
    with pytest.raises(WebhookValidationError, match="non-public IP"):
        validate_webhook_url("https://rebind.example.com/hook", strict, resolve_dns=True)

    # Public IP DNS resolution succeeds
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    assert (
        validate_webhook_url("https://hooks.example.com/ap0086", strict, resolve_dns=True)
        == "https://hooks.example.com/ap0086"
    )

    # Explicit allowlist + HTTP opt-in works
    dev_cfg = Settings(WEBHOOK_ALLOW_HTTP=True, WEBHOOK_ALLOWED_HOSTS="webhook-sink,localhost")
    assert (
        validate_webhook_url("http://webhook-sink:9090/events", dev_cfg, resolve_dns=True)
        == "http://webhook-sink:9090/events"
    )


def test_upload_endpoint_rejects_unsafe_webhook_before_streaming() -> None:
    app = create_app()
    app.dependency_overrides[deps.get_app_settings] = lambda: Settings(WEBHOOK_ALLOW_HTTP=False)

    async def _empty_session():
        yield SimpleNamespace()

    app.dependency_overrides[get_async_session] = _empty_session
    client = TestClient(app)

    resp = client.post(
        "/api/v1/documents?webhook_url=https://169.254.169.254/latest/meta-data",
        headers={"Authorization": "Bearer dev-token-ap0086"},
        files={"file": ("doc.pdf", b"%PDF-1.4 test", "application/pdf")},
    )
    assert resp.status_code == 422
    assert resp.json()["error"] == "invalid_webhook_url"


def test_deliver_job_webhook_sync_posts_payload_and_updates_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    doc_id = uuid4()
    fake_job = SimpleNamespace(
        job_id=job_id,
        document_id=doc_id,
        status="COMPLETED",
        total_pages=3,
        completed_pages=3,
        failed_pages=0,
        webhook_url="https://hooks.example.com/callback",
        webhook_status="PENDING",
        webhook_attempts=0,
        webhook_last_error=None,
        completed_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    class _FakeSyncSession:
        def __init__(self) -> None:
            self.committed = False

        def execute(self, _stmt):
            return SimpleNamespace(first=lambda: (fake_job, "invoice.pdf"))

        def commit(self) -> None:
            self.committed = True

    fake_session = _FakeSyncSession()

    @contextmanager
    def _fake_get_sync_session():
        yield fake_session

    monkeypatch.setattr("app.services.webhook.get_sync_session", _fake_get_sync_session)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"received": True})

    cfg = Settings(WEBHOOK_ALLOW_HTTP=False, WEBHOOK_MAX_RETRIES=3)
    res = deliver_job_webhook_sync(
        job_id,
        settings=cfg,
        transport=httpx.MockTransport(_handler),
    )
    assert res["status"] == "DELIVERED"
    assert fake_job.webhook_status == "DELIVERED"
    assert fake_job.webhook_attempts == 1
    assert fake_session.committed is True
    assert len(captured) == 1
    assert str(captured[0].url) == "https://hooks.example.com/callback"

    # Idempotent re-delivery guard once DELIVERED
    res_again = deliver_job_webhook_sync(
        job_id,
        settings=cfg,
        transport=httpx.MockTransport(_handler),
    )
    assert res_again["status"] == "ALREADY_DELIVERED"
    assert len(captured) == 1
