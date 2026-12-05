from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import boto3
import fitz
import httpx
import pytest
import redis
from PIL import Image, ImageDraw
from sqlalchemy import create_engine, text

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
API_BASE_URL = os.getenv("AP0086_BASE_URL", "http://localhost:8088")
API_TOKEN = os.getenv("AP0086_API_TOKEN", "dev-token-ap0086")
PG_DIRECT_URL = os.getenv(
    "AP0086_PG_URL", "postgresql+psycopg://app_user:app_password@localhost:15432/ap0086"
)
REDIS_URL = os.getenv("AP0086_REDIS_URL", "redis://app_user:app_redis_pass@localhost:6379/0")
S3_ENDPOINT = os.getenv("AP0086_S3_URL", "http://localhost:9000")
S3_BUCKET = os.getenv("AP0086_S3_BUCKET", "ap0086-docs")


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {API_TOKEN}"}


def _compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["docker", "compose", *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"docker compose {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stdout}\n{proc.stderr}"
        )
    return proc


def _exec_beat_python(code: str) -> str:
    proc = _compose("exec", "-T", "worker-beat", "python", "-c", code)
    return proc.stdout.strip()


def _s3_client():
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=os.getenv("S3_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.getenv("S3_SECRET_KEY", "minioadmin"),
        region_name="us-east-1",
        use_ssl=False,
    )


def _s3_exists(client, key: str) -> bool:
    try:
        client.head_object(Bucket=S3_BUCKET, Key=key)
        return True
    except Exception:
        return False


def _make_digital_pdf(text_body: str) -> bytes:
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), text_body, fontsize=13)
        return doc.tobytes()
    finally:
        doc.close()


def _make_scanned_pdf(lines: list[str]) -> bytes:
    img = Image.new("RGB", (1200, 1600), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    y = 120
    for line in lines:
        draw.text((80, y), line, fill=(0, 0, 0))
        y += 60
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_image(fitz.Rect(0, 0, 612, 792), stream=buf.getvalue())
        return doc.tobytes()
    finally:
        doc.close()


def _poll_terminal(client: httpx.Client, job_id: str, timeout_sec: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout_sec
    last = {}
    while time.monotonic() < deadline:
        r = client.get(f"{API_BASE_URL}/api/v1/jobs/{job_id}", headers=_headers())
        if r.status_code == 200:
            last = r.json()
            if last["status"] in ("COMPLETED", "PARTIALLY_COMPLETED", "FAILED"):
                return last
        time.sleep(0.5)
    raise TimeoutError(f"Job {job_id} did not finish in {timeout_sec}s: {last}")


@pytest.fixture(scope="module")
def live_compose_ready() -> None:
    r = httpx.get(f"{API_BASE_URL}/api/v1/ready", timeout=5.0)
    assert r.status_code == 200, f"Compose stack not ready: {r.status_code} {r.text}"


def test_kill_api1_mid_requests_zero_lost_accepted_jobs(live_compose_ready: None) -> None:
    accepted_jobs: list[str] = []
    try:
        _compose("kill", "api-1")
        time.sleep(1.0)
        with httpx.Client(timeout=20.0) as client:
            for idx in range(4):
                tag = uuid4().hex[:8]
                pdf = _make_digital_pdf(
                    f"API FAILOVER TEST {idx} {tag} WITH SUFFICIENT DIGITAL CHARACTERS FOR CPU"
                )
                resp = client.post(
                    f"{API_BASE_URL}/api/v1/documents",
                    headers=_headers(),
                    files={"file": (f"failover_{tag}.pdf", pdf, "application/pdf")},
                )
                assert resp.status_code == 202, resp.text
                accepted_jobs.append(resp.json()["job_id"])

            for jid in accepted_jobs:
                done = _poll_terminal(client, jid, timeout_sec=60.0)
                assert done["status"] == "COMPLETED"
    finally:
        _compose("start", "api-1")
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            r = httpx.get(f"{API_BASE_URL}/api/v1/ready", timeout=3.0)
            if r.status_code == 200:
                break
            time.sleep(1.0)


def test_interrupted_upload_stale_staging_orphan_cleanup(live_compose_ready: None) -> None:
    engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
    s3 = _s3_client()
    stale_doc_id = uuid4()
    stale_key = f"documents/{stale_doc_id}/original.pdf"
    orphan_key = f"documents/orphan-{uuid4().hex[:8]}/original.pdf"

    try:
        s3.put_object(Bucket=S3_BUCKET, Key=stale_key, Body=b"%PDF-1.7\nstale")
        s3.put_object(Bucket=S3_BUCKET, Key=orphan_key, Body=b"%PDF-1.7\norphan")

        expired_ts = datetime.now(UTC) - timedelta(minutes=120)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO documents (
                        document_id, filename, file_hash, storage_key,
                        file_size, upload_status, is_canonical, tenant_id, created_at
                    ) VALUES (
                        :did, 'stale.pdf', NULL, :skey,
                        1024, 'STAGING', false, 'tenant-default', :created_at
                    )
                    """
                ),
                {"did": stale_doc_id, "skey": stale_key, "created_at": expired_ts},
            )

        out = _exec_beat_python(
            "import json; from app.workers.tasks_maintenance import cleanup_orphaned_staging; "
            "print(json.dumps(cleanup_orphaned_staging()))"
        )
        res = json.loads(out.splitlines()[-1])
        assert "deleted_docs" in res and "deleted_objects" in res

        with engine.connect() as conn:
            found = conn.execute(
                text("SELECT COUNT(*) FROM documents WHERE document_id = :did"),
                {"did": stale_doc_id},
            ).scalar_one()
            assert found == 0
        assert not _s3_exists(s3, stale_key)
        assert not _s3_exists(s3, orphan_key)
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM documents WHERE document_id = :did"), {"did": stale_doc_id}
            )
        engine.dispose()


def test_duplicate_celery_delivery_does_not_overwrite_completed_page(
    live_compose_ready: None,
) -> None:
    tag = uuid4().hex[:8]
    expected_text = f"IMMUTABLE DIGITAL RECORD {tag} WITH PLENTY OF CHARACTERS FOR ROUTING"
    pdf_bytes = _make_digital_pdf(expected_text)

    with httpx.Client(timeout=30.0) as client:
        up = client.post(
            f"{API_BASE_URL}/api/v1/documents",
            headers=_headers(),
            files={"file": (f"dup_delivery_{tag}.pdf", pdf_bytes, "application/pdf")},
        )
        assert up.status_code == 202
        job_id = up.json()["job_id"]
        done = _poll_terminal(client, job_id, timeout_sec=60.0)
        assert done["status"] == "COMPLETED"

    engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
    try:
        with engine.connect() as conn:
            page_row = conn.execute(
                text("SELECT page_id, extracted_text FROM pages WHERE job_id = :jid"),
                {"jid": job_id},
            ).one()
        page_id = str(page_row.page_id)
        original_text = page_row.extracted_text

        # Simulate duplicate delivery onto q.persist attempting to overwrite COMPLETED page
        _exec_beat_python(
            "from app.workers.tasks_persist import persist_ocr_results; "
            f"persist_ocr_results({job_id!r}, [{{'page_id': {page_id!r}, 'page_number': 1, "
            "'classification': 'SCANNED', 'status': 'SUCCEEDED', 'text': 'CORRUPTED OVERWRITE', "
            "'segments': [], 'confidence_score': 0.1, 'execution_device': 'mock', "
            "'extraction_method': 'CPU_OCR_FALLBACK', 'duration_ms': 1}])"
        )
        # Also simulate duplicate delivery onto extract_cpu_chunk
        _exec_beat_python(
            "from app.workers.tasks_cpu import extract_cpu_chunk; "
            f"extract_cpu_chunk({job_id!r}, [{page_id!r}])"
        )

        with engine.connect() as conn:
            after_text = conn.execute(
                text("SELECT extracted_text FROM pages WHERE page_id = :pid"),
                {"pid": page_id},
            ).scalar_one()
        assert after_text == original_text
        assert "CORRUPTED OVERWRITE" not in (after_text or "")
    finally:
        engine.dispose()


def test_partial_page_failure_retains_failed_png_and_marks_partially_completed(
    live_compose_ready: None,
) -> None:
    engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
    s3 = _s3_client()
    doc_id = uuid4()
    job_id = uuid4()
    p1_id = uuid4()
    p2_id = uuid4()
    p1_key = f"pages/{job_id}/1.png"
    p2_key = f"pages/{job_id}/2.png"

    try:
        s3.put_object(Bucket=S3_BUCKET, Key=p1_key, Body=b"\x89PNG\r\n\x1a\npage1")
        s3.put_object(Bucket=S3_BUCKET, Key=p2_key, Body=b"\x89PNG\r\n\x1a\npage2")

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO documents (
                        document_id, filename, file_hash, storage_key,
                        file_size, upload_status, is_canonical, total_pages, tenant_id
                    ) VALUES (
                        :did, 'partial.pdf', :fh, :skey,
                        256, 'ACTIVE', false, 2, 'tenant-default'
                    )
                    """
                ),
                {
                    "did": doc_id,
                    "fh": uuid4().hex + uuid4().hex,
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
                        :jid, :did, 'tenant-default', 'PROCESSING', 0, 2, 0, 0
                    )
                    """
                ),
                {"jid": job_id, "did": doc_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO pages (
                        page_id, job_id, page_number, classification,
                        execution_device, status, image_storage_key, attempt_count
                    ) VALUES
                    (:p1, :jid, 1, 'SCANNED', 'none', 'PROCESSING', :k1, 1),
                    (:p2, :jid, 2, 'SCANNED', 'none', 'PROCESSING', :k2, 1)
                    """
                ),
                {"p1": p1_id, "p2": p2_id, "jid": job_id, "k1": p1_key, "k2": p2_key},
            )

        payload_json = json.dumps(
            [
                {
                    "page_id": str(p1_id),
                    "page_number": 1,
                    "classification": "SCANNED",
                    "image_storage_key": p1_key,
                    "status": "SUCCEEDED",
                    "text": "GOOD PAGE 1",
                    "segments": [],
                    "confidence_score": 0.96,
                    "execution_device": "cpu",
                    "extraction_method": "CPU_OCR_FALLBACK",
                    "duration_ms": 25,
                },
                {
                    "page_id": str(p2_id),
                    "page_number": 2,
                    "classification": "SCANNED",
                    "image_storage_key": p2_key,
                    "status": "FAILED",
                    "error_message": "Simulated single-page OCR failure",
                },
            ]
        )
        _exec_beat_python(
            "import json; from app.workers.tasks_persist import persist_ocr_results; "
            f"persist_ocr_results({str(job_id)!r}, json.loads({payload_json!r}))"
        )

        with httpx.Client(timeout=10.0) as client:
            st = client.get(f"{API_BASE_URL}/api/v1/jobs/{job_id}", headers=_headers())
            assert st.status_code == 200
            data = st.json()
            assert data["status"] == "PARTIALLY_COMPLETED"
            assert data["completed_pages"] == 1
            assert data["failed_pages"] == 1

        # Rule 14: completed page PNG deleted; failed page PNG retained
        assert not _s3_exists(s3, p1_key)
        assert _s3_exists(s3, p2_key)
    finally:
        for key in (p1_key, p2_key):
            try:
                s3.delete_object(Bucket=S3_BUCKET, Key=key)
            except Exception:
                pass
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM jobs WHERE job_id = :jid"), {"jid": job_id})
            conn.execute(text("DELETE FROM documents WHERE document_id = :did"), {"did": doc_id})
        engine.dispose()


def test_worker_cpu_crash_lease_expiry_recovery(live_compose_ready: None) -> None:
    tag = uuid4().hex[:8]
    pdf_bytes = _make_digital_pdf(
        f"CPU CRASH RECOVERY {tag} WITH ADEQUATE ALPHANUMERIC CONTENT FOR DIGITAL PAGE"
    )
    engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
    s3 = _s3_client()
    doc_id = uuid4()
    job_id = uuid4()
    page_id = uuid4()
    doc_key = f"documents/{doc_id}/original.pdf"

    try:
        s3.put_object(Bucket=S3_BUCKET, Key=doc_key, Body=pdf_bytes)
        expired_lease = datetime.now(UTC) - timedelta(seconds=600)

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO documents (
                        document_id, filename, file_hash, storage_key,
                        file_size, upload_status, is_canonical, total_pages, tenant_id
                    ) VALUES (
                        :did, 'cpu_crash.pdf', :fh, :skey,
                        :fsize, 'ACTIVE', false, 1, 'tenant-default'
                    )
                    """
                ),
                {
                    "did": doc_id,
                    "fh": uuid4().hex + uuid4().hex,
                    "skey": doc_key,
                    "fsize": len(pdf_bytes),
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO jobs (
                        job_id, document_id, tenant_id, status,
                        inspect_attempt_count, total_pages, completed_pages, failed_pages
                    ) VALUES (
                        :jid, :did, 'tenant-default', 'PROCESSING', 0, 1, 0, 0
                    )
                    """
                ),
                {"jid": job_id, "did": doc_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO pages (
                        page_id, job_id, page_number, classification,
                        execution_device, status, attempt_count, worker_lease_expires_at
                    ) VALUES (
                        :pid, :jid, 1, 'DIGITAL', 'cpu', 'PROCESSING', 1, :lease
                    )
                    """
                ),
                {"pid": page_id, "jid": job_id, "lease": expired_lease},
            )

        # Simulate worker-cpu crash, trigger DB-lease reconciler, then bring worker-cpu back
        _compose("kill", "worker-cpu")
        _exec_beat_python(
            "from app.workers.tasks_maintenance import reconcile_stale_leases; "
            "reconcile_stale_leases()"
        )
        _compose("start", "worker-cpu")

        with httpx.Client(timeout=20.0) as client:
            done = _poll_terminal(client, str(job_id), timeout_sec=60.0)
            assert done["status"] == "COMPLETED"
            res = client.get(f"{API_BASE_URL}/api/v1/jobs/{job_id}/result", headers=_headers())
            assert res.status_code == 200
            assert tag in (res.json()["pages"][0]["extracted_text"] or "")
    finally:
        _compose("start", "worker-cpu", check=False)
        try:
            s3.delete_object(Bucket=S3_BUCKET, Key=doc_key)
        except Exception:
            pass
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM jobs WHERE job_id = :jid"), {"jid": job_id})
            conn.execute(text("DELETE FROM documents WHERE document_id = :did"), {"did": doc_id})
        engine.dispose()


def test_redis_flushall_reconciler_recovers_published_but_lost_task(
    live_compose_ready: None,
) -> None:
    tag = uuid4().hex[:8]
    pdf_bytes = _make_digital_pdf(
        f"REDIS FLUSHALL RECOVERY {tag} WITH SUFFICIENT DIGITAL CHARACTERS TO EXTRACT"
    )
    engine = create_engine(PG_DIRECT_URL, connect_args={"prepare_threshold": None})
    s3 = _s3_client()
    r_client = redis.from_url(REDIS_URL, decode_responses=True)
    doc_id = uuid4()
    job_id = uuid4()
    doc_key = f"documents/{doc_id}/original.pdf"

    try:
        s3.put_object(Bucket=S3_BUCKET, Key=doc_key, Body=pdf_bytes)
        stale_ts = datetime.now(UTC) - timedelta(seconds=600)

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO documents (
                        document_id, filename, file_hash, storage_key,
                        file_size, upload_status, is_canonical, tenant_id
                    ) VALUES (
                        :did, 'flush_recover.pdf', :fh, :skey,
                        :fsize, 'ACTIVE', false, 'tenant-default'
                    )
                    """
                ),
                {
                    "did": doc_id,
                    "fh": uuid4().hex + uuid4().hex,
                    "skey": doc_key,
                    "fsize": len(pdf_bytes),
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO jobs (
                        job_id, document_id, tenant_id, status,
                        inspect_attempt_count, total_pages, completed_pages, failed_pages,
                        created_at, updated_at
                    ) VALUES (
                        :jid, :did, 'tenant-default', 'PENDING',
                        0, 0, 0, 0, :ts, :ts
                    )
                    """
                ),
                {"jid": job_id, "did": doc_id, "ts": stale_ts},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO outbox_events (
                        event_id, deterministic_task_id, aggregate_id, event_type,
                        payload, status, retry_count, published_at
                    ) VALUES (
                        :eid, :tid, :jid, 'JOB_INSPECT_REQUESTED',
                        CAST(:payload AS JSONB), 'PUBLISHED', 0, :ts
                    )
                    """
                ),
                {
                    "eid": uuid4(),
                    "tid": f"inspect:{job_id}",
                    "jid": job_id,
                    "payload": json.dumps(
                        {
                            "task_name": "app.workers.tasks_inspect.inspect_document",
                            "queue": "q.inspect",
                            "args": [str(job_id)],
                            "job_id": str(job_id),
                        }
                    ),
                    "ts": stale_ts,
                },
            )

        # Simulate Redis losing all queued tasks even though outbox_events was marked PUBLISHED
        r_client.flushall()

        out = _exec_beat_python(
            "import json; from app.workers.tasks_maintenance import reconcile_stale_leases; "
            "print(json.dumps(reconcile_stale_leases()))"
        )
        summary = json.loads(out.splitlines()[-1])
        assert summary["inspect_requeued"] >= 1

        with httpx.Client(timeout=20.0) as client:
            done = _poll_terminal(client, str(job_id), timeout_sec=60.0)
            assert done["status"] == "COMPLETED"
    finally:
        try:
            s3.delete_object(Bucket=S3_BUCKET, Key=doc_key)
        except Exception:
            pass
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM outbox_events WHERE aggregate_id = :jid"), {"jid": job_id}
            )
            conn.execute(text("DELETE FROM jobs WHERE job_id = :jid"), {"jid": job_id})
            conn.execute(text("DELETE FROM documents WHERE document_id = :did"), {"did": doc_id})
        engine.dispose()


def test_stop_ocr_worker_api_still_accepts_and_drains_on_restart(
    live_compose_ready: None,
) -> None:
    tag = uuid4().hex[:8]
    scanned_pdf = _make_scanned_pdf(["OCR WORKER OUTAGE TEST", f"TAG-{tag}"])
    try:
        _compose("stop", "worker-ocr-fallback")
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                f"{API_BASE_URL}/api/v1/documents",
                headers=_headers(),
                files={"file": (f"ocr_stop_{tag}.pdf", scanned_pdf, "application/pdf")},
            )
            assert resp.status_code == 202, resp.text
            job_id = resp.json()["job_id"]

            # Wait briefly to confirm inspection progressed to PROCESSING while OCR worker is down
            time.sleep(3.0)
            st = client.get(f"{API_BASE_URL}/api/v1/jobs/{job_id}", headers=_headers()).json()
            assert st["status"] in ("PENDING", "INSPECTING", "PROCESSING")

        _compose("start", "worker-ocr-fallback")
        with httpx.Client(timeout=20.0) as client:
            done = _poll_terminal(client, job_id, timeout_sec=90.0)
            assert done["status"] == "COMPLETED"
    finally:
        _compose("start", "worker-ocr-fallback", check=False)
