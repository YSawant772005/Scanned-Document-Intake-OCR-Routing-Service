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


def test_job_page_preview_and_export_endpoints() -> None:
    import fitz

    from app.api.deps import get_storage

    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 72), "PREVIEW TEST CONTENT LINE")
    pdf_bytes = doc.tobytes()
    doc.close()

    job_id = uuid4()
    fake_job = SimpleNamespace(
        job_id=job_id,
        document_id=uuid4(),
        status="COMPLETED",
        total_pages=1,
        completed_pages=1,
        failed_pages=0,
    )
    fake_doc = SimpleNamespace(storage_key="documents/test/original.pdf", upload_status="ACTIVE")
    fake_page = SimpleNamespace(
        page_number=1,
        classification="DIGITAL",
        extraction_method="CPU_PYMUPDF",
        execution_device="cpu",
        status="COMPLETED",
        confidence_score=1.0,
        processing_duration_ms=4,
        extracted_text="PREVIEW TEST CONTENT LINE",
        extraction_metadata={"embedded_text": "PREVIEW TEST CONTENT LINE"},
        error_message=None,
    )

    class _FakeExportSession:
        def __init__(self, calls_mode: str) -> None:
            self._calls = 0
            self._mode = calls_mode

        async def execute(self, _stmt):
            self._calls += 1
            if self._mode == "preview":
                return SimpleNamespace(first=lambda: (fake_job, fake_doc))
            if self._calls == 1:
                return SimpleNamespace(first=lambda: (fake_job, "demo report.pdf"))
            return SimpleNamespace(scalars=lambda: [fake_page])

    class _FakeStorage:
        def download_bytes(self, _key: str) -> bytes:
            return pdf_bytes

    app = create_app()
    app.dependency_overrides[get_app_settings] = lambda: Settings()
    app.dependency_overrides[get_storage] = lambda: _FakeStorage()

    async def _preview_session():
        yield _FakeExportSession("preview")

    app.dependency_overrides[get_async_session] = _preview_session
    client = TestClient(app)
    headers = {"Authorization": "Bearer dev-token-ap0086"}

    png_resp = client.get(f"/api/v1/jobs/{job_id}/pages/1/preview", headers=headers)
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"] == "image/png"
    assert png_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    async def _export_session():
        yield _FakeExportSession("export")

    app.dependency_overrides[get_async_session] = _export_session
    txt_resp = client.get(f"/api/v1/jobs/{job_id}/export?format=txt", headers=headers)
    assert txt_resp.status_code == 200
    assert 'filename="demo report.txt"' in txt_resp.headers["content-disposition"]
    assert "PREVIEW TEST CONTENT LINE" in txt_resp.text

    json_resp = client.get(f"/api/v1/jobs/{job_id}/export?format=json", headers=headers)
    assert json_resp.status_code == 200
    assert 'filename="demo report.json"' in json_resp.headers["content-disposition"]
    assert json_resp.json()["pages"][0]["extracted_text"] == "PREVIEW TEST CONTENT LINE"
