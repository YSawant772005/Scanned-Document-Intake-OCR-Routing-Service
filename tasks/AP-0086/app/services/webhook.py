from __future__ import annotations

import ipaddress
import logging
import socket
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import QUEUE_MAINTENANCE, TASK_DELIVER_WEBHOOK, Settings, get_settings
from app.core.exceptions import AP0086Error
from app.database.models import Document, Job, OutboxEvent
from app.database.session import get_sync_session

logger = logging.getLogger(__name__)

_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
}


class WebhookValidationError(AP0086Error):
    status_code = 422
    error_code = "invalid_webhook_url"


def _ensure_public_ip(ip_str: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        raise WebhookValidationError(
            f"Webhook resolves to disallowed non-public IP address ({ip_str})"
        )


def validate_webhook_url(
    raw_url: str,
    settings: Settings,
    *,
    resolve_dns: bool = True,
) -> str:
    url = raw_url.strip()
    if not url or len(url) > 2048:
        raise WebhookValidationError("Webhook URL must be between 1 and 2048 characters")

    parsed = urlparse(url)
    allowed_schemes = {"https", "http"} if settings.WEBHOOK_ALLOW_HTTP else {"https"}
    if parsed.scheme.lower() not in allowed_schemes:
        scheme_hint = "https (or http when WEBHOOK_ALLOW_HTTP=true)"
        raise WebhookValidationError(f"Webhook URL scheme must be {scheme_hint}")

    if not parsed.hostname:
        raise WebhookValidationError("Webhook URL must contain a valid hostname")

    if parsed.username or parsed.password:
        raise WebhookValidationError("Webhook URL must not include embedded credentials")

    host_lower = parsed.hostname.lower().rstrip(".")
    allowlist = {
        h.strip().lower() for h in settings.WEBHOOK_ALLOWED_HOSTS.split(",") if h.strip()
    }
    if host_lower in allowlist:
        return url

    if (
        host_lower in _BLOCKED_HOSTNAMES
        or host_lower.endswith(".local")
        or host_lower.endswith(".internal")
        or host_lower.endswith(".localhost")
    ):
        raise WebhookValidationError(f"Webhook hostname '{parsed.hostname}' is not allowed")

    try:
        ipaddress.ip_address(host_lower)
        _ensure_public_ip(host_lower)
        return url
    except ValueError:
        pass

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            addrinfo = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise WebhookValidationError(
                f"Webhook host '{parsed.hostname}' could not be resolved"
            ) from exc
        if not addrinfo:
            raise WebhookValidationError(
                f"Webhook host '{parsed.hostname}' resolved to no addresses"
            )
        for _family, _socktype, _proto, _canon, sockaddr in addrinfo:
            if sockaddr:
                _ensure_public_ip(str(sockaddr[0]))

    return url


def enqueue_job_webhook_outbox_sync(session: Session, job: Job) -> bool:
    """Atomically enqueue webhook delivery outbox event once per job if configured."""
    if not getattr(job, "webhook_url", None) or getattr(job, "webhook_status", None) != "PENDING":
        return False

    stmt = (
        pg_insert(OutboxEvent)
        .values(
            deterministic_task_id=f"webhook:{job.job_id}",
            aggregate_id=job.job_id,
            event_type="JOB_WEBHOOK_REQUESTED",
            payload={
                "task_name": TASK_DELIVER_WEBHOOK,
                "queue": QUEUE_MAINTENANCE,
                "args": [str(job.job_id)],
                "job_id": str(job.job_id),
            },
            status="PENDING",
        )
        .on_conflict_do_nothing(index_elements=["deterministic_task_id"])
    )
    res = session.execute(stmt)
    return bool(res.rowcount)


def deliver_job_webhook_sync(
    job_id: UUID,
    *,
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Validate target URL against SSRF, POST terminal job summary, and persist status."""
    cfg = settings or get_settings()
    with get_sync_session() as session:
        row = session.execute(
            select(Job, Document.filename)
            .join(Document, Job.document_id == Document.document_id)
            .where(Job.job_id == job_id)
            .with_for_update()
        ).first()
        if row is None:
            return {"status": "NOT_FOUND"}

        job, filename = row
        if not job.webhook_url:
            return {"status": "NO_WEBHOOK"}
        if job.webhook_status == "DELIVERED":
            return {"status": "ALREADY_DELIVERED"}
        if job.status not in {"COMPLETED", "PARTIALLY_COMPLETED", "FAILED"}:
            return {"status": "JOB_NOT_TERMINAL", "job_status": job.status}

        target_url = validate_webhook_url(job.webhook_url, cfg, resolve_dns=True)
        payload = {
            "event": "job.completed",
            "job_id": str(job.job_id),
            "document_id": str(job.document_id),
            "filename": filename,
            "status": job.status,
            "total_pages": job.total_pages,
            "completed_pages": job.completed_pages,
            "failed_pages": job.failed_pages,
            "result_url": f"/api/v1/jobs/{job.job_id}/result",
            "export_txt_url": f"/api/v1/jobs/{job.job_id}/export?format=txt",
            "export_json_url": f"/api/v1/jobs/{job.job_id}/export?format=json",
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        }

        job.webhook_attempts = int(job.webhook_attempts or 0) + 1
        try:
            with httpx.Client(
                timeout=cfg.WEBHOOK_TIMEOUT_SECONDS,
                follow_redirects=False,
                transport=transport,
            ) as client:
                resp = client.post(
                    target_url,
                    json=payload,
                    headers={"User-Agent": "AP-0086-Webhook/1.0"},
                )
            if 200 <= resp.status_code < 300:
                job.webhook_status = "DELIVERED"
                job.webhook_last_error = None
                job.updated_at = datetime.now(UTC)
                session.commit()
                return {
                    "status": "DELIVERED",
                    "http_status": resp.status_code,
                    "attempts": job.webhook_attempts,
                }
            raise RuntimeError(f"Webhook receiver returned HTTP {resp.status_code}")
        except Exception as exc:
            job.webhook_last_error = str(exc)[:1000]
            if job.webhook_attempts >= cfg.WEBHOOK_MAX_RETRIES:
                job.webhook_status = "FAILED"
            job.updated_at = datetime.now(UTC)
            session.commit()
            raise
