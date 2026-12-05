from __future__ import annotations

import asyncio
import io
import os
import time
from uuid import uuid4

import fitz
import httpx
import pytest
from PIL import Image, ImageDraw

API_BASE_URL = os.getenv("AP0086_BASE_URL", "http://localhost:8088")
API_TOKEN = os.getenv("AP0086_API_TOKEN", "dev-token-ap0086")


def _make_multi_page_scanned_pdf(unique_tag: str, pages: int = 4) -> bytes:
    img = Image.new("RGB", (1200, 1600), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((100, 140), f"COALESCING REGRESSION {unique_tag}", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    doc = fitz.open()
    try:
        for _ in range(pages):
            page = doc.new_page(width=612, height=792)
            page.insert_image(fitz.Rect(0, 0, 612, 792), stream=png_bytes)
        return doc.tobytes()
    finally:
        doc.close()


@pytest.mark.asyncio
async def test_three_plus_concurrent_uploads_coalesce_without_spawning_duplicate_pipeline() -> None:
    """Regression: 3rd+ concurrent upload while canonical job is in-flight must coalesce."""
    ready = httpx.get(f"{API_BASE_URL}/api/v1/ready", timeout=5.0)
    assert ready.status_code == 200

    tag = uuid4().hex
    pdf_bytes = _make_multi_page_scanned_pdf(tag, pages=4)
    headers = {"Authorization": f"Bearer {API_TOKEN}"}

    async with httpx.AsyncClient(timeout=30.0) as client:
        first = await client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=headers,
            files={"file": (f"coal_reg_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert first.status_code == 202, first.text

        followers = await asyncio.gather(
            *(
                client.post(
                    f"{API_BASE_URL}/api/v1/documents",
                    headers=headers,
                    files={"file": (f"coal_reg_{tag}.pdf", pdf_bytes, "application/pdf")},
                )
                for _ in range(4)
            )
        )

    assert all(r.status_code == 202 for r in followers)
    payloads = [first.json(), *[r.json() for r in followers]]

    fresh_pipelines = [
        p for p in payloads if not p["coalesced"] and not p["deduplicated"]
    ]
    assert len(fresh_pipelines) == 1, (
        f"Expected exactly 1 canonical pipeline, got {len(fresh_pipelines)}: {payloads}"
    )

    canonical_doc_id = fresh_pipelines[0]["document_id"]
    for p in payloads[1:]:
        assert p["coalesced"] or p["deduplicated"], p
        assert p["document_id"] == canonical_doc_id, p

    # Wait for all jobs to reach COMPLETED cleanly
    with httpx.Client(timeout=15.0) as sync_client:
        deadline = time.monotonic() + 120.0
        for p in payloads:
            while time.monotonic() < deadline:
                jr = sync_client.get(
                    f"{API_BASE_URL}/api/v1/jobs/{p['job_id']}", headers=headers
                )
                assert jr.status_code == 200
                body = jr.json()
                if body["status"] in ("COMPLETED", "PARTIALLY_COMPLETED", "FAILED"):
                    assert body["status"] == "COMPLETED", body
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError(f"Job {p['job_id']} timed out")
