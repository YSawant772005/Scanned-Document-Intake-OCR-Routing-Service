from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.core.config import Settings
from app.database.models import Job, Page
from app.workers.celery_app import create_celery_app, resolve_worker_includes
from app.workers.finalizer import propagate_followers, reconcile_job_completion


class _FakeRedis:
    def eval(self, *_args, **_kwargs):
        return 1


class _FakeSession:
    def __init__(
        self,
        *,
        job: Job | None,
        counts_row: SimpleNamespace | None = None,
        followers: list[Job] | None = None,
        parent_pages: list[Page] | None = None,
    ) -> None:
        self._job = job
        self._counts_row = counts_row
        self._followers = followers or []
        self._parent_pages = parent_pages or []
        self.added: list[object] = []

    def scalar(self, _stmt):
        return self._job

    def execute(self, _stmt):
        return SimpleNamespace(one=lambda: self._counts_row)

    def scalars(self, stmt):
        sql = str(stmt)
        if "FROM jobs" in sql:
            return iter(self._followers)
        return iter(self._parent_pages)

    def add(self, obj: object) -> None:
        self.added.append(obj)


def _make_job(status: str = "PROCESSING", total_pages: int = 3) -> Job:
    return Job(
        job_id=uuid4(),
        document_id=uuid4(),
        tenant_id="tenant-default",
        status=status,
        total_pages=total_pages,
        completed_pages=0,
        failed_pages=0,
        started_at=datetime.now(UTC),
    )


def test_reconcile_job_completion_terminal_states_and_idempotency(unit_settings: Settings) -> None:
    # 1. All completed -> COMPLETED
    job_ok = _make_job("PROCESSING", 3)
    s_ok = _FakeSession(
        job=job_ok,
        counts_row=SimpleNamespace(total=3, completed=3, failed=0, pending=0, dispatched=3),
    )
    assert (
        reconcile_job_completion(
            s_ok,
            job_ok.job_id,
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
            settings=unit_settings,
        )
        == "COMPLETED"
    )
    assert job_ok.completed_pages == 3
    assert job_ok.failed_pages == 0
    assert job_ok.completed_at is not None

    # Idempotent re-run on already terminal job does not alter state
    completed_ts = job_ok.completed_at
    assert (
        reconcile_job_completion(
            s_ok,
            job_ok.job_id,
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
            settings=unit_settings,
        )
        == "COMPLETED"
    )
    assert job_ok.completed_at == completed_ts

    # 2. Mixed completed + failed -> PARTIALLY_COMPLETED
    job_partial = _make_job("PROCESSING", 3)
    s_partial = _FakeSession(
        job=job_partial,
        counts_row=SimpleNamespace(total=3, completed=2, failed=1, pending=0, dispatched=3),
    )
    assert (
        reconcile_job_completion(
            s_partial, job_partial.job_id, redis_client=_FakeRedis(), settings=unit_settings  # type: ignore[arg-type]
        )
        == "PARTIALLY_COMPLETED"
    )
    assert job_partial.completed_pages == 2
    assert job_partial.failed_pages == 1

    # 3. All failed -> FAILED
    job_fail = _make_job("PROCESSING", 2)
    s_fail = _FakeSession(
        job=job_fail,
        counts_row=SimpleNamespace(total=2, completed=0, failed=2, pending=0, dispatched=2),
    )
    assert (
        reconcile_job_completion(
            s_fail, job_fail.job_id, redis_client=_FakeRedis(), settings=unit_settings  # type: ignore[arg-type]
        )
        == "FAILED"
    )
    assert job_fail.error_message == "All pages failed processing"


def test_propagate_followers_clones_pages_cleanly() -> None:
    parent = _make_job("COMPLETED", 2)
    parent.completed_pages = 2
    parent.completed_at = datetime.now(UTC)

    follower = _make_job("WAITING_DEDUP", 0)
    follower.parent_job_id = parent.job_id

    src_pages = [
        Page(
            page_id=uuid4(),
            job_id=parent.job_id,
            page_number=1,
            classification="DIGITAL",
            extraction_method="CPU_PYMUPDF",
            execution_device="cpu",
            status="COMPLETED",
            extracted_text="Page 1 text",
            image_storage_key="pages/x/1.png",
        ),
        Page(
            page_id=uuid4(),
            job_id=parent.job_id,
            page_number=2,
            classification="SCANNED",
            extraction_method="CPU_OCR_FALLBACK",
            execution_device="cpu",
            status="COMPLETED",
            extracted_text="Page 2 OCR",
            confidence_score=0.95,
            image_storage_key="pages/x/2.png",
        ),
    ]

    session = _FakeSession(job=parent, followers=[follower], parent_pages=src_pages)
    propagate_followers(session, parent)  # type: ignore[arg-type]

    assert follower.status == "COMPLETED"
    assert follower.total_pages == 2
    assert follower.completed_pages == 2
    assert len(session.added) == 2
    cloned_p1, cloned_p2 = session.added
    assert isinstance(cloned_p1, Page) and isinstance(cloned_p2, Page)
    assert cloned_p1.job_id == follower.job_id
    assert cloned_p1.page_id != src_pages[0].page_id
    assert cloned_p1.image_storage_key is None
    assert cloned_p2.extracted_text == "Page 2 OCR"


def test_celery_worker_role_gpu_isolation() -> None:
    gpu_settings = Settings(CELERY_WORKER_ROLE="gpu")
    includes = resolve_worker_includes(gpu_settings)
    assert includes == ["app.workers.tasks_gpu"]

    gpu_app = create_celery_app(gpu_settings)
    assert gpu_app.conf.include == ["app.workers.tasks_gpu"]
    assert gpu_app.conf.task_acks_late is True
    assert gpu_app.conf.task_reject_on_worker_lost is True
    assert gpu_app.conf.worker_prefetch_multiplier == 1

    for role, expected in (
        ("inspect", ["app.workers.tasks_inspect"]),
        ("cpu", ["app.workers.tasks_cpu"]),
        ("persist", ["app.workers.tasks_persist"]),
        ("beat", ["app.workers.tasks_maintenance"]),
    ):
        assert resolve_worker_includes(Settings(CELERY_WORKER_ROLE=role)) == expected
