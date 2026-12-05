from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from celery import Celery
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    QUEUE_INSPECT,
    TASK_INSPECT_DOCUMENT,
    Settings,
    get_settings,
)
from app.database.models import OutboxEvent

logger = logging.getLogger(__name__)

MAX_OUTBOX_RETRIES = 20


def _resolve_celery_app(settings: Settings) -> Celery:
    try:
        from app.workers.celery_app import celery_app  # type: ignore[import-not-found]

        return celery_app
    except ImportError:
        app = Celery(
            "ap0086",
            broker=settings.CELERY_BROKER_URL,
            backend=settings.CELERY_RESULT_BACKEND,
        )
        app.conf.update(
            task_default_queue=QUEUE_INSPECT,
            broker_connection_retry_on_startup=True,
        )
        return app


class OutboxService:
    """Transactional outbox publisher and relay for Celery task dispatch."""

    def __init__(
        self,
        settings: Settings | None = None,
        celery_app: Any | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._celery_app = celery_app

    @property
    def celery_app(self) -> Any:
        if self._celery_app is None:
            self._celery_app = _resolve_celery_app(self.settings)
        return self._celery_app

    def publish_event(
        self,
        task_id: str,
        task_name: str,
        queue: str,
        args: list[Any],
    ) -> bool:
        try:
            self.celery_app.send_task(
                task_name,
                args=args,
                queue=queue,
                task_id=task_id,
            )
            return True
        except Exception as exc:
            logger.warning(
                "Failed publishing outbox task %s (%s) to %s: %s",
                task_id,
                task_name,
                queue,
                exc,
            )
            return False

    def relay_pending_batch(self, session: Session, limit: int = 50) -> int:
        stmt = (
            select(OutboxEvent)
            .where(OutboxEvent.status == "PENDING")
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        events = list(session.scalars(stmt))
        if not events:
            return 0

        published_count = 0
        now = datetime.now(UTC)
        for event in events:
            payload = event.payload or {}
            task_name = payload.get("task_name")
            queue = payload.get("queue")
            args = payload.get("args")

            if not task_name or not queue or args is None:
                if event.event_type == "JOB_INSPECT_REQUESTED":
                    task_name = TASK_INSPECT_DOCUMENT
                    queue = QUEUE_INSPECT
                    args = [str(payload.get("job_id") or event.aggregate_id)]
                else:
                    event.retry_count += 1
                    if event.retry_count >= MAX_OUTBOX_RETRIES:
                        event.status = "DEAD_LETTER"
                    continue

            if self.publish_event(event.deterministic_task_id, task_name, queue, list(args)):
                event.status = "PUBLISHED"
                event.published_at = now
                published_count += 1
            else:
                event.retry_count += 1
                if event.retry_count >= MAX_OUTBOX_RETRIES:
                    event.status = "DEAD_LETTER"

        session.commit()
        return published_count
