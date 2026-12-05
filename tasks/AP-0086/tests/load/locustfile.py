from __future__ import annotations

import io
import os
import random
from uuid import uuid4

import fitz
from locust import HttpUser, between, task

API_TOKEN = os.getenv("AP0086_API_TOKEN", "dev-token-ap0086")
DEFAULT_HOST = os.getenv("AP0086_BASE_URL", "http://localhost:8088")


def _build_lightweight_digital_pdf(unique_tag: str) -> bytes:
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text(
            (72, 72),
            (
                f"AP-0086 LOAD TEST INVOICE\n"
                f"Tag: {unique_tag}\n"
                "Customer: Load Validation Tenant\n"
                "Amount Due: 1250.00 USD Net 30 Days"
            ),
            fontsize=12,
        )
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    finally:
        doc.close()


# Pre-generate a pool of distinct small digital PDFs so uploads exercise unique jobs
# as well as occasional SHA-256 hits without inflating client CPU during bursts.
_PDF_POOL = [_build_lightweight_digital_pdf(f"pool-{i}-{uuid4().hex[:6]}") for i in range(64)]


class DocumentIntakeUser(HttpUser):
    host = DEFAULT_HOST
    wait_time = between(0.2, 1.0)

    def on_start(self) -> None:
        self.headers = {"Authorization": f"Bearer {API_TOKEN}"}
        self.submitted_jobs: list[str] = []

    @task(3)
    def upload_document(self) -> None:
        pdf_bytes = random.choice(_PDF_POOL)
        filename = f"load_{uuid4().hex[:8]}.pdf"
        with self.client.post(
            "/api/v1/documents",
            headers=self.headers,
            files={"file": (filename, pdf_bytes, "application/pdf")},
            name="POST /api/v1/documents",
            catch_response=True,
        ) as resp:
            if resp.status_code == 202:
                resp.request_meta["name"] = "POST /api/v1/documents [202 accepted]"
                resp.success()
                try:
                    job_id = resp.json().get("job_id")
                    if job_id:
                        self.submitted_jobs.append(job_id)
                        if len(self.submitted_jobs) > 10:
                            self.submitted_jobs.pop(0)
                except Exception:
                    pass
            elif resp.status_code == 429:
                resp.request_meta["name"] = "POST /api/v1/documents [429 rate_limited]"
                resp.success()
            elif resp.status_code == 503:
                resp.request_meta["name"] = "POST /api/v1/documents [503 backpressure]"
                resp.success()
            else:
                resp.failure(f"Unexpected status {resp.status_code}: {resp.text[:200]}")

    @task(2)
    def poll_job_status(self) -> None:
        if not self.submitted_jobs:
            return
        job_id = random.choice(self.submitted_jobs)
        with self.client.get(
            f"/api/v1/jobs/{job_id}",
            headers=self.headers,
            name="GET /api/v1/jobs/{job_id}",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                resp.request_meta["name"] = "GET /api/v1/jobs/{job_id} [200 ok]"
                resp.success()
            elif resp.status_code == 429:
                resp.request_meta["name"] = "GET /api/v1/jobs/{job_id} [429 rate_limited]"
                resp.success()
            else:
                resp.failure(f"Unexpected poll status {resp.status_code}: {resp.text[:200]}")
