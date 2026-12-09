from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.database.session import get_async_session
from app.main import create_app


class _FakeResult:
    def __init__(self, scalar_val=None, rows=None) -> None:
        self._scalar = scalar_val
        self._rows = rows or []

    def scalar_one(self):
        return self._scalar

    def all(self):
        return self._rows


class _FakeAsyncSession:
    def __init__(self, count: int, rows: list) -> None:
        self._count = count
        self._rows = rows
        self._calls = 0

    async def execute(self, _stmt):
        self._calls += 1
        if self._calls == 1:
            return _FakeResult(scalar_val=self._count)
        return _FakeResult(rows=self._rows)


def test_workbench_routes_and_sample_path_traversal_guard() -> None:
    app = create_app()
    client = TestClient(app)

    root = client.get("/", follow_redirects=False)
    assert root.status_code == 307
    assert root.headers["location"] == "/workbench"

    wb = client.get("/workbench")
    assert wb.status_code == 200
    assert "AP-0086" in wb.text
    assert "/api/v1/documents" in wb.text

    samples = client.get("/api/v1/workbench/samples")
    assert samples.status_code == 200
    assert "samples" in samples.json()

    bad = client.get("/api/v1/workbench/samples/not_a_pdf.txt")
    assert bad.status_code == 400


def test_list_jobs_requires_auth_and_returns_tenant_items() -> None:
    app = create_app()
    fake_job = SimpleNamespace(
        job_id=uuid4(),
        document_id=uuid4(),
        status="COMPLETED",
        total_pages=4,
        completed_pages=4,
        failed_pages=0,
        created_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )

    async def _override_session():
        yield _FakeAsyncSession(count=1, rows=[(fake_job, "07_mixed_packet.pdf")])

    app.dependency_overrides[get_async_session] = _override_session
    app.dependency_overrides[get_app_settings] = lambda: Settings()

    client = TestClient(app)
    unauth = client.get("/api/v1/jobs")
    assert unauth.status_code == 401

    ok = client.get("/api/v1/jobs", headers={"Authorization": "Bearer dev-token-ap0086"})
    assert ok.status_code == 200
    data = ok.json()
    assert data["total"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["filename"] == "07_mixed_packet.pdf"
    assert data["items"][0]["progress_percent"] == 100.0
