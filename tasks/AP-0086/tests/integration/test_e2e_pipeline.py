from __future__ import annotations

import asyncio
import io
import os
import re
import time
from typing import Any
from uuid import uuid4

import fitz
import httpx
import pytest
import redis
from PIL import Image, ImageDraw
from sqlalchemy import create_engine, text

API_BASE_URL = os.getenv("AP0086_BASE_URL", "http://localhost:8088")
API_TOKEN = os.getenv("AP0086_API_TOKEN", "dev-token-ap0086")
GPU_SIGNER_TOKEN = os.getenv("AP0086_GPU_SIGNER_TOKEN", "dev-gpu-signer-token")
PG_DIRECT_URL = os.getenv(
    "AP0086_PG_URL", "postgresql+psycopg://app_user:app_password@localhost:15432/ap0086"
)
REDIS_URL = os.getenv("AP0086_REDIS_URL", "redis://app_user:app_redis_pass@localhost:6379/0")


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    if extra:
        headers.update(extra)
    return headers


def _make_png(lines: list[str], *, rotate_deg: float = 0.0) -> bytes:
    img = Image.new("RGB", (1400, 1800), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    y = 140
    for line in lines:
        draw.text((100, y), line, fill=(0, 0, 0))
        y += 70
    if rotate_deg:
        img = img.rotate(rotate_deg, resample=Image.Resampling.BICUBIC, fillcolor=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf_bytes(spec: list[dict[str, Any]], *, unique_tag: str) -> bytes:
    doc = fitz.open()
    try:
        for item in spec:
            kind = item["kind"]
            page = doc.new_page(width=612, height=792)
            if kind == "digital":
                page.insert_text((72, 72), f"{item['text']}\nREF_TAG={unique_tag}", fontsize=12)
            elif kind == "scanned":
                png = _make_png(item["lines"], rotate_deg=float(item.get("rotate_deg", 0.0)))
                page.insert_image(fitz.Rect(0, 0, 612, 792), stream=png)
            elif kind == "uncertain":
                page.insert_text(
                    (72, 72),
                    f"{item['embedded_text']}\nREF_TAG={unique_tag}",
                    fontsize=12,
                )
                png = _make_png(item["image_lines"])
                page.insert_image(fitz.Rect(50, 220, 560, 720), stream=png)
            elif kind == "blank":
                pass
        return doc.tobytes()
    finally:
        doc.close()


def _poll_job_terminal(
    client: httpx.Client,
    job_id: str,
    *,
    timeout_sec: float = 120.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"{API_BASE_URL}/api/v1/jobs/{job_id}", headers=_auth_headers())
        assert resp.status_code == 200, resp.text
        last_payload = resp.json()
        if last_payload["status"] in ("COMPLETED", "PARTIALLY_COMPLETED", "FAILED"):
            return last_payload
        time.sleep(0.5)
    raise TimeoutError(f"Job {job_id} did not reach terminal state: {last_payload}")


@pytest.fixture(scope="module")
def live_stack_ready() -> None:
    resp = httpx.get(f"{API_BASE_URL}/api/v1/ready", timeout=5.0)
    assert resp.status_code == 200, f"Stack not ready: {resp.status_code} {resp.text}"
    body = resp.json()
    assert body["checks"] == {"database": True, "redis": True, "storage": True}


def test_health_ready_and_metrics_cardinality(live_stack_ready: None) -> None:
    with httpx.Client(timeout=10.0) as client:
        h = client.get(f"{API_BASE_URL}/api/v1/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        r = client.get(f"{API_BASE_URL}/api/v1/ready")
        assert r.status_code == 200
        assert r.json()["status"] == "ready"

        m = client.get(f"{API_BASE_URL}/metrics")
        assert m.status_code == 200
        text_body = m.text
        assert "http_requests_total" in text_body
        assert "queue_depth" in text_body
        # Strict cardinality guard: forbidden high-cardinality label names must never appear
        for forbidden in ("job_id=", "document_id=", "page_id=", "filename="):
            assert forbidden not in text_body


def test_e2e_mixed_digital_scanned_uncertain_blank_rotated_and_pagination(
    live_stack_ready: None,
) -> None:
    tag = uuid4().hex[:8]
    pdf_bytes = _make_pdf_bytes(
        [
            {
                "kind": "digital",
                "text": (
                    "NORTHSTAR INVOICE HEADER Digital Text Extraction Verified "
                    "Amount Due 4850.00 USD Net 30 Days"
                ),
            },
            {
                "kind": "scanned",
                "lines": ["SCANNED CERTIFICATE", f"REF-{tag}", "PASSED ALL CHECKS"],
            },
            {
                "kind": "uncertain",
                "embedded_text": (
                    "POLICY ADDENDUM EMBEDDED HEADER Clause 101 Effective 2026 "
                    "Verified Across All Zones"
                ),
                "image_lines": ["ATTACHMENT CLAUSE", "LIMIT 250000 USD"],
            },
            {"kind": "blank"},
            {
                "kind": "scanned",
                "lines": ["ROTATED RECEIPT", f"BATCH-{tag}", "CONFIRMED"],
                "rotate_deg": 3.0,
            },
        ],
        unique_tag=tag,
    )

    with httpx.Client(timeout=30.0) as client:
        up = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers(),
            files={"file": (f"mixed_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert up.status_code == 202, up.text
        up_data = up.json()
        assert up_data["deduplicated"] is False
        assert up_data["coalesced"] is False
        job_id = up_data["job_id"]

        final_job = _poll_job_terminal(client, job_id, timeout_sec=120.0)
        assert final_job["status"] == "COMPLETED", final_job
        assert final_job["total_pages"] == 5
        assert final_job["completed_pages"] == 5
        assert final_job["failed_pages"] == 0

        # Paginated /result check (page_size=2 -> 3 pages)
        p1 = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/result?page=1&page_size=2",
            headers=_auth_headers(),
        )
        assert p1.status_code == 200
        p1_data = p1.json()
        assert p1_data["total_items"] == 5
        assert p1_data["total_pages_pagination"] == 3
        assert [p["page_number"] for p in p1_data["pages"]] == [1, 2]

        p2 = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/result?page=2&page_size=2",
            headers=_auth_headers(),
        )
        p3 = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/result?page=3&page_size=2",
            headers=_auth_headers(),
        )
        all_pages = p1_data["pages"] + p2.json()["pages"] + p3.json()["pages"]
        assert [p["page_number"] for p in all_pages] == [1, 2, 3, 4, 5]

        # Page 1: DIGITAL CPU PyMuPDF
        assert all_pages[0]["classification"] == "DIGITAL"
        assert all_pages[0]["extraction_method"] == "CPU_PYMUPDF"
        assert all_pages[0]["execution_device"] == "cpu"
        assert tag in (all_pages[0]["extracted_text"] or "")

        # Page 2: SCANNED CPU OCR fallback
        assert all_pages[1]["classification"] == "SCANNED"
        assert all_pages[1]["extraction_method"] == "CPU_OCR_FALLBACK"
        assert all_pages[1]["execution_device"] == "cpu"

        # Page 3: UNCERTAIN HYBRID_MERGE preserving both sources
        assert all_pages[2]["classification"] == "UNCERTAIN"
        assert all_pages[2]["extraction_method"] == "HYBRID_MERGE"
        assert all_pages[2]["extraction_metadata"] is not None
        assert "embedded_text" in all_pages[2]["extraction_metadata"]
        assert "ocr_text" in all_pages[2]["extraction_metadata"]
        assert tag in (all_pages[2]["extracted_text"] or "")

        # Page 4: BLANK skipped
        assert all_pages[3]["classification"] == "BLANK"
        assert all_pages[3]["extraction_method"] == "SKIPPED_BLANK"
        assert all_pages[3]["execution_device"] == "none"

        # Page 5: Rotated SCANNED
        assert all_pages[4]["classification"] == "SCANNED"
        assert all_pages[4]["extraction_method"] == "CPU_OCR_FALLBACK"


def test_deduplication_reprocess_and_idempotency_key(live_stack_ready: None) -> None:
    tag = uuid4().hex[:8]
    pdf_bytes = _make_pdf_bytes(
        [
            {
                "kind": "digital",
                "text": (
                    "DEDUP TEST DOCUMENT WITH SUFFICIENT ALPHANUMERIC CONTENT "
                    "TO ROUTE AS DIGITAL PAGE SAFELY"
                ),
            }
        ],
        unique_tag=tag,
    )
    other_pdf_bytes = _make_pdf_bytes(
        [
            {
                "kind": "digital",
                "text": (
                    "DIFFERENT DOCUMENT CONTENT FOR IDEMPOTENCY CONFLICT CHECK "
                    "WITH SUFFICIENT LENGTH"
                ),
            }
        ],
        unique_tag=tag + "_diff",
    )

    idem_key = f"idem-{tag}"
    with httpx.Client(timeout=30.0) as client:
        # 1. Initial upload with Idempotency-Key
        r1 = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers({"Idempotency-Key": idem_key}),
            files={"file": (f"dedup_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert r1.status_code == 202
        job1_id = r1.json()["job_id"]

        # 2. Replay same Idempotency-Key + same file -> returns same job_id
        r_idem_replay = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers({"Idempotency-Key": idem_key}),
            files={"file": (f"dedup_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_idem_replay.status_code == 202
        assert r_idem_replay.json()["job_id"] == job1_id

        # 3. Reuse same Idempotency-Key + DIFFERENT file -> 409 Conflict
        r_idem_conflict = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers({"Idempotency-Key": idem_key}),
            files={"file": (f"other_{tag}.pdf", other_pdf_bytes, "application/pdf")},
        )
        assert r_idem_conflict.status_code == 409

        # Wait for job1 to complete
        _poll_job_terminal(client, job1_id, timeout_sec=60.0)

        # 4. Upload identical bytes without Idempotency-Key -> deduplicated=true
        r_dedup = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers(),
            files={"file": (f"dedup_copy_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_dedup.status_code == 202
        d_data = r_dedup.json()
        assert d_data["deduplicated"] is True
        assert d_data["status"] == "COMPLETED"
        assert d_data["job_id"] != job1_id

        # 5. Upload identical bytes with ?reprocess=true -> fresh job
        r_reproc = client.post(
            f"{API_BASE_URL}/api/v1/documents?reprocess=true",
            headers=_auth_headers(),
            files={"file": (f"reproc_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_reproc.status_code == 202
        rp_data = r_reproc.json()
        assert rp_data["deduplicated"] is False
        assert rp_data["coalesced"] is False
        _poll_job_terminal(client, rp_data["job_id"], timeout_sec=60.0)


@pytest.mark.asyncio
async def test_concurrent_waiting_dedup_coalescing(live_stack_ready: None) -> None:
    tag = uuid4().hex[:8]
    # Multi-page scanned PDF gives inspection/processing enough time to coalesce concurrent uploads
    pdf_bytes = _make_pdf_bytes(
        [
            {"kind": "scanned", "lines": [f"COALESCE PAGE {i}", f"TAG-{tag}"]}
            for i in range(1, 5)
        ],
        unique_tag=tag,
    )

    async with httpx.AsyncClient(timeout=30.0) as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    f"{API_BASE_URL}/api/v1/documents",
                    headers=_auth_headers(),
                    files={"file": (f"coal_{tag}.pdf", pdf_bytes, "application/pdf")},
                )
                for _ in range(4)
            )
        )

    assert all(r.status_code == 202 for r in responses)
    payloads = [r.json() for r in responses]
    # Canonical job has coalesced=False, deduplicated=False; others coalesced or deduped
    assert any(not p["coalesced"] and not p["deduplicated"] for p in payloads)
    assert any(p["coalesced"] or p["deduplicated"] for p in payloads)

    with httpx.Client(timeout=30.0) as sync_client:
        for p in payloads:
            done = _poll_job_terminal(sync_client, p["job_id"], timeout_sec=120.0)
            assert done["status"] == "COMPLETED"
            assert done["total_pages"] == 4


def test_async_invalid_pdf_transitions_to_failed_and_internal_presign(
    live_stack_ready: None,
) -> None:
    tag = uuid4().hex[:8]
    corrupt_pdf = b"%PDF-1.7\n%%corrupt-body-" + tag.encode()

    with httpx.Client(timeout=30.0) as client:
        # 202 Accepted on transport check, then INSPECTING -> FAILED asynchronously
        r = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_auth_headers(),
            files={"file": (f"corrupt_{tag}.pdf", corrupt_pdf, "application/pdf")},
        )
        assert r.status_code == 202
        failed_job = _poll_job_terminal(client, r.json()["job_id"], timeout_sec=60.0)
        assert failed_job["status"] == "FAILED"
        assert failed_job["error_message"]

        # Unauthorized internal presign -> 401
        bad_presign = client.post(
            f"{API_BASE_URL}/internal/v1/gpu/presign",
            headers={"X-GPU-Signer-Token": "wrong-token"},
            json={"worker_id": "test-gpu", "items": []},
        )
        assert bad_presign.status_code == 401

        # Create a seeded PENDING page in DB to test valid POST /internal/v1/gpu/presign
        doc_id = uuid4()
        job_id = uuid4()
        completed_pid = uuid4()
        pending_pid = uuid4()
        engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO documents (
                            document_id, filename, file_hash, storage_key,
                            file_size, upload_status, is_canonical, tenant_id
                        ) VALUES (
                            :doc_id, 'presign.pdf', :fhash, :skey,
                            128, 'ACTIVE', false, 'tenant-default'
                        )
                        """
                    ),
                    {
                        "doc_id": doc_id,
                        "fhash": uuid4().hex + uuid4().hex,
                        "skey": f"documents/{doc_id}/original.pdf",
                    },
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO jobs (
                            job_id, document_id, tenant_id, status,
                            inspect_attempt_count, total_pages, completed_pages, failed_pages
                        ) VALUES (
                            :job_id, :doc_id, 'tenant-default', 'PROCESSING', 0, 2, 1, 0
                        )
                        """
                    ),
                    {"job_id": job_id, "doc_id": doc_id},
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO pages (
                            page_id, job_id, page_number, classification,
                            execution_device, status, image_storage_key, attempt_count
                        ) VALUES
                        (:cpid, :job_id, 1, 'SCANNED', 'cpu', 'COMPLETED', :ckey, 1),
                        (:ppid, :job_id, 2, 'SCANNED', 'none', 'PENDING', :pkey, 0)
                        """
                    ),
                    {
                        "cpid": completed_pid,
                        "ppid": pending_pid,
                        "job_id": job_id,
                        "ckey": f"pages/{job_id}/1.png",
                        "pkey": f"pages/{job_id}/2.png",
                    },
                )

            presign_resp = client.post(
                f"{API_BASE_URL}/internal/v1/gpu/presign",
                headers={"X-GPU-Signer-Token": GPU_SIGNER_TOKEN},
                json={
                    "worker_id": "test-gpu-worker",
                    "lease_seconds": 300,
                    "items": [
                        {
                            "page_id": str(completed_pid),
                            "image_storage_key": f"pages/{job_id}/1.png",
                        },
                        {
                            "page_id": str(pending_pid),
                            "image_storage_key": f"pages/{job_id}/2.png",
                        },
                    ],
                },
            )
            assert presign_resp.status_code == 200, presign_resp.text
            pdata = presign_resp.json()
            assert str(completed_pid) in pdata["skipped_page_ids"]
            assert len(pdata["granted"]) == 1
            granted = pdata["granted"][0]
            assert granted["page_id"] == str(pending_pid)
            assert re.search(r"X-Amz-Expires=300", granted["presigned_url"])
            assert "X-Amz-Signature=" in granted["presigned_url"]
        finally:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM jobs WHERE job_id = :jid"), {"jid": job_id})
                conn.execute(
                    text("DELETE FROM documents WHERE document_id = :did"), {"did": doc_id}
                )
            engine.dispose()

        # Verify Redis connection works with ACL credentials
        r_client = redis.from_url(REDIS_URL, decode_responses=True)
        assert r_client.ping() is True


def test_rotated_scan_preview_export_and_ssrf_guard(live_stack_ready: None) -> None:
    tag = f"ROT90-{uuid4().hex[:8]}"
    pdf_bytes = _make_pdf_bytes(
        [
            {"kind": "digital", "text": "ORIENTATION HEADER PAGE ONE"},
            {
                "kind": "scanned",
                "lines": [
                    "ROTATED SCAN REPORT",
                    f"Reference Tag: {tag}",
                    "Alignment: Upright Restored",
                    "Verification Status: Passed",
                ],
                "rotate_deg": 90.0,
            },
        ],
        unique_tag=tag,
    )

    with httpx.Client(timeout=30.0) as client:
        # 1. Unsafe webhook URL blocked by SSRF validation before job creation
        bad_wh = client.post(
            f"{API_BASE_URL}/api/v1/documents?webhook_url=http://169.254.169.254/latest/meta-data",
            headers=_auth_headers(),
            files={"file": ("blocked.pdf", pdf_bytes, "application/pdf")},
        )
        assert bad_wh.status_code == 422, bad_wh.text
        assert bad_wh.json().get("error") == "invalid_webhook_url"

        # 2. Submit rotated packet with reprocess=true
        resp = client.post(
            f"{API_BASE_URL}/api/v1/documents?reprocess=true",
            headers=_auth_headers(),
            files={"file": (f"rotated_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]

        terminal = _poll_job_terminal(client, job_id, timeout_sec=120.0)
        assert terminal["status"] == "COMPLETED", terminal

        res_resp = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/result", headers=_auth_headers()
        )
        assert res_resp.status_code == 200
        pages = res_resp.json()["pages"]
        assert len(pages) == 2
        assert pages[0]["classification"] == "DIGITAL"
        assert pages[1]["classification"] == "SCANNED"
        assert "ROTATED" in (pages[1]["extracted_text"] or "").upper() or tag in (
            pages[1]["extracted_text"] or ""
        )

        # 3. Verify live page preview PNG & export downloads
        prev_resp = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/pages/2/preview?dpi=150",
            headers=_auth_headers(),
        )
        assert prev_resp.status_code == 200
        assert prev_resp.headers["content-type"] == "image/png"
        assert prev_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

        txt_resp = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/export?format=txt",
            headers=_auth_headers(),
        )
        assert txt_resp.status_code == 200
        assert "ORIENTATION HEADER PAGE ONE" in txt_resp.text

        json_resp = client.get(
            f"{API_BASE_URL}/api/v1/jobs/{job_id}/export?format=json",
            headers=_auth_headers(),
        )
        assert json_resp.status_code == 200
        assert json_resp.json()["job_id"] == job_id
