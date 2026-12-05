from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.exceptions import CapacityExhaustedError, RateLimitExceededError
from app.services.admission import (
    KEY_ADMISSION_LEASE_BYTES,
    KEY_ADMISSION_LEASES,
    KEY_ADMISSION_TOTAL_BYTES,
    KEY_BACKLOG_PENDING_JOBS,
    KEY_BACKLOG_PENDING_PAGES,
    KEY_HYSTERESIS_JOBS,
    KEY_HYSTERESIS_PAGES,
    KEY_HYSTERESIS_QUEUE,
    AdmissionController,
)


class _InMemoryLuaRedis:
    """Thread/coroutine-safe in-memory simulation of admission.py's Redis Lua scripts."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.lists: dict[str, list[str]] = {}

    async def eval(self, script: str, numkeys: int, *keys_and_args):
        keys = list(keys_and_args[:numkeys])
        args = list(keys_and_args[numkeys:])
        async with self.lock:
            if "RATE_LIMITED" in script:
                return self._eval_acquire(keys, args)
            if "ZREM" in script:
                return self._eval_release(keys, args)
            raise AssertionError("Unexpected Lua script")

    def _eval_acquire(self, keys: list[str], args: list[str]) -> list[str]:
        now = float(args[0])
        lease_id = args[1]
        reserve_bytes = int(args[2])
        lease_ttl = float(args[3])
        rate_per_min = float(args[4])
        rate_burst = float(args[5])
        max_inflight = int(args[6])
        max_temp_bytes = int(args[7])
        max_jobs = int(args[8])
        resume_jobs = int(args[9])
        max_pages = int(args[10])
        resume_pages = int(args[11])
        max_queue = int(args[12])
        resume_queue = int(args[13])

        # 1. Rate limit
        rate_per_sec = max(0.0, rate_per_min / 60.0)
        rl_key = keys[3]
        rl = self.hashes.get(rl_key, {})
        tokens = rate_burst
        if "tokens" in rl and "ts" in rl:
            prev_tokens = float(rl["tokens"])
            prev_ts = float(rl["ts"])
            tokens = min(rate_burst, prev_tokens + max(0.0, now - prev_ts) * rate_per_sec)
        if tokens < 1.0:
            retry_after = (
                max(1, int(-(-(1.0 - tokens) // rate_per_sec))) if rate_per_sec > 0 else 60
            )
            return ["RATE_LIMITED", str(retry_after)]
        self.hashes[rl_key] = {"tokens": str(tokens - 1.0), "ts": str(now)}

        # 2. Prune expired leases
        zset = self.zsets.setdefault(keys[0], {})
        lbytes = self.hashes.setdefault(keys[1], {})
        cur_total = int(self.kv.get(keys[2], "0"))
        expired = [k for k, score in zset.items() if score <= now]
        for exp_id in expired:
            exp_b = int(lbytes.pop(exp_id, "0"))
            zset.pop(exp_id, None)
            cur_total = max(0, cur_total - exp_b)
        if expired:
            self.kv[keys[2]] = str(cur_total)

        # 3. Inflight & temp bytes
        if len(zset) >= max_inflight:
            return ["CAPACITY", "inflight", "5"]
        if cur_total + reserve_bytes > max_temp_bytes:
            return ["CAPACITY", "temp_disk", "5"]

        # 4. Backlog + hysteresis
        jobs = int(self.kv.get(keys[4], "0"))
        h_jobs = self.kv.get(keys[6])
        if jobs >= max_jobs:
            self.kv[keys[6]] = "1"
            return ["CAPACITY", "backlog_jobs", "5"]
        if h_jobs == "1":
            if jobs <= resume_jobs:
                self.kv[keys[6]] = "0"
            else:
                return ["CAPACITY", "hysteresis_jobs", "5"]

        pages = int(self.kv.get(keys[5], "0"))
        h_pages = self.kv.get(keys[7])
        if pages >= max_pages:
            self.kv[keys[7]] = "1"
            return ["CAPACITY", "backlog_pages", "5"]
        if h_pages == "1":
            if pages <= resume_pages:
                self.kv[keys[7]] = "0"
            else:
                return ["CAPACITY", "hysteresis_pages", "5"]

        qdepth = sum(len(self.lists.get(keys[i], [])) for i in range(9, 13))
        h_queue = self.kv.get(keys[8])
        if qdepth >= max_queue:
            self.kv[keys[8]] = "1"
            return ["CAPACITY", "queue_depth", "5"]
        if h_queue == "1":
            if qdepth <= resume_queue:
                self.kv[keys[8]] = "0"
            else:
                return ["CAPACITY", "hysteresis_queue", "5"]

        # 5. Grant lease
        zset[lease_id] = now + lease_ttl
        lbytes[lease_id] = str(reserve_bytes)
        self.kv[keys[2]] = str(cur_total + reserve_bytes)
        return ["OK", "0"]

    def _eval_release(self, keys: list[str], args: list[str]) -> int:
        lease_id = args[0]
        zset = self.zsets.setdefault(keys[0], {})
        lbytes = self.hashes.setdefault(keys[1], {})
        removed = 1 if lease_id in zset else 0
        zset.pop(lease_id, None)
        exp_b = int(lbytes.pop(lease_id, "0"))
        if exp_b > 0:
            cur = int(self.kv.get(keys[2], "0"))
            self.kv[keys[2]] = str(max(0, cur - exp_b))
        return removed


@pytest.mark.asyncio
async def test_redis_admission_concurrent_burst_never_exceeds_inflight(
    unit_settings: Settings,
) -> None:
    fake_redis = _InMemoryLuaRedis()
    settings = unit_settings.model_copy(
        update={
            "MAX_INFLIGHT_UPLOADS": 5,
            "RATE_LIMIT_PER_TOKEN": 1000,
            "RATE_LIMIT_BURST": 1000,
            "MIN_FREE_DISK_BYTES": 1024,
            "MAX_TEMP_DISK_BYTES": 500_000_000,
        }
    )
    ctrl = AdmissionController(settings, redis_client=fake_redis)  # type: ignore[arg-type]

    results = await asyncio.gather(
        *(ctrl.acquire_upload_lease("tenant-a", 1_000_000) for _ in range(25)),
        return_exceptions=True,
    )
    granted = [r for r in results if not isinstance(r, BaseException)]
    rejected = [r for r in results if isinstance(r, CapacityExhaustedError)]

    assert len(granted) == 5
    assert len(rejected) == 20
    assert all(r.retry_after >= 1 for r in rejected)
    assert len(fake_redis.zsets[KEY_ADMISSION_LEASES]) == 5
    assert int(fake_redis.kv[KEY_ADMISSION_TOTAL_BYTES]) == 5_000_000

    # Release one lease and verify exactly 1 more slot opens
    await ctrl.release_upload_lease(granted[0])
    await ctrl.release_upload_lease(granted[0])  # idempotent second release
    assert len(fake_redis.zsets[KEY_ADMISSION_LEASES]) == 4
    assert len(fake_redis.hashes[KEY_ADMISSION_LEASE_BYTES]) == 4
    assert int(fake_redis.kv[KEY_ADMISSION_TOTAL_BYTES]) == 4_000_000

    extra = await ctrl.acquire_upload_lease("tenant-a", 1_000_000)
    assert extra.backend == "redis"


@pytest.mark.asyncio
async def test_redis_admission_rate_limit_and_hysteresis(unit_settings: Settings) -> None:
    fake_redis = _InMemoryLuaRedis()
    settings = unit_settings.model_copy(
        update={
            "RATE_LIMIT_PER_TOKEN": 60,
            "RATE_LIMIT_BURST": 2,
            "MIN_FREE_DISK_BYTES": 1024,
            "MAX_PENDING_JOBS": 10,
            "RESUME_PENDING_JOBS": 7,
            "MAX_PENDING_PAGES": 100,
            "RESUME_PENDING_PAGES": 70,
            "MAX_QUEUE_DEPTH": 50,
            "RESUME_QUEUE_DEPTH": 35,
        }
    )
    ctrl = AdmissionController(settings, redis_client=fake_redis)  # type: ignore[arg-type]

    l1 = await ctrl.acquire_upload_lease("tenant-rl", 1024)
    l2 = await ctrl.acquire_upload_lease("tenant-rl", 1024)
    with pytest.raises(RateLimitExceededError) as exc_info:
        await ctrl.acquire_upload_lease("tenant-rl", 1024)
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after >= 1
    await ctrl.release_upload_lease(l1)
    await ctrl.release_upload_lease(l2)

    # Backlog hysteresis checked with dedicated tenant (burst=2 allows 2 calls per tenant;
    # use distinct tenants to isolate hysteresis check from rate-limiter burst)
    fake_redis.kv[KEY_BACKLOG_PENDING_JOBS] = "10"
    with pytest.raises(CapacityExhaustedError) as cap_exc:
        await ctrl.acquire_upload_lease("tenant-hyst-1", 1024)
    assert cap_exc.value.status_code == 503
    assert fake_redis.kv[KEY_HYSTERESIS_JOBS] == "1"

    # Drop to 8 (above resume=7) -> still latched
    fake_redis.kv[KEY_BACKLOG_PENDING_JOBS] = "8"
    with pytest.raises(CapacityExhaustedError):
        await ctrl.acquire_upload_lease("tenant-hyst-2", 1024)

    # Drop to 7 (<= resume=7) -> latch clears and lease is granted
    fake_redis.kv[KEY_BACKLOG_PENDING_JOBS] = "7"
    fake_redis.kv[KEY_BACKLOG_PENDING_PAGES] = "0"
    fake_redis.kv[KEY_HYSTERESIS_PAGES] = "0"
    fake_redis.kv[KEY_HYSTERESIS_QUEUE] = "0"
    lease = await ctrl.acquire_upload_lease("tenant-hyst-3", 1024)
    assert lease.backend == "redis"
    assert fake_redis.kv[KEY_HYSTERESIS_JOBS] == "0"


@pytest.mark.asyncio
async def test_redis_down_postgres_admission_fallback_concurrent_burst(
    unit_settings: Settings,
) -> None:
    class _BrokenRedis:
        async def eval(self, *_args, **_kwargs):
            raise RedisError("Redis connection refused")

    # Rejects immediately if REDIS_REQUIRED_FOR_ADMISSION=True
    strict_settings = unit_settings.model_copy(
        update={"REDIS_REQUIRED_FOR_ADMISSION": True, "MIN_FREE_DISK_BYTES": 1024}
    )
    strict_ctrl = AdmissionController(strict_settings, redis_client=_BrokenRedis())  # type: ignore[arg-type]
    with pytest.raises(CapacityExhaustedError, match="Redis unavailable"):
        await strict_ctrl.acquire_upload_lease("tenant-a", 1024)

    # Serialized PG admission_state row simulation
    pg_lock = asyncio.Lock()
    state_row = SimpleNamespace(id=1, active_staging_uploads=0, active_staging_bytes=0)
    active_jobs_count = {"value": 0}

    class _FakeScalarResult:
        def __init__(self, val):
            self._val = val

        def scalar_one_or_none(self):
            return self._val

        def scalar_one(self):
            return self._val

    class _FakeBeginCtx:
        async def __aenter__(self):
            await pg_lock.acquire()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            pg_lock.release()

    class _FakeAsyncSession:
        def begin(self):
            return _FakeBeginCtx()

        async def execute(self, stmt):
            sql = str(stmt)
            if "admission_state" in sql:
                return _FakeScalarResult(state_row)
            return _FakeScalarResult(active_jobs_count["value"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    def _session_factory():
        return lambda: _FakeAsyncSession()

    fb_settings = unit_settings.model_copy(
        update={
            "REDIS_REQUIRED_FOR_ADMISSION": False,
            "MAX_INFLIGHT_UPLOADS": 4,
            "API_REPLICA_COUNT": 1,
            "MAX_TEMP_DISK_BYTES": 100_000_000,
            "MIN_FREE_DISK_BYTES": 1024,
            "MAX_PENDING_JOBS": 5,
        }
    )
    fb_ctrl = AdmissionController(
        fb_settings,
        redis_client=_BrokenRedis(),  # type: ignore[arg-type]
        session_factory=_session_factory,  # type: ignore[arg-type]
    )

    results = await asyncio.gather(
        *(fb_ctrl.acquire_upload_lease("tenant-a", 2_000_000) for _ in range(12)),
        return_exceptions=True,
    )
    granted = [r for r in results if not isinstance(r, BaseException)]
    rejected = [r for r in results if isinstance(r, CapacityExhaustedError)]

    assert len(granted) == 4
    assert len(rejected) == 8
    assert state_row.active_staging_uploads == 4
    assert state_row.active_staging_bytes == 8_000_000

    for lease in granted:
        await fb_ctrl.release_upload_lease(lease)
    assert state_row.active_staging_uploads == 0
    assert state_row.active_staging_bytes == 0

    # Active pending jobs ceiling blocks PG fallback even when inflight slots are free
    active_jobs_count["value"] = 5
    with pytest.raises(CapacityExhaustedError, match="Pending jobs"):
        await fb_ctrl.acquire_upload_lease("tenant-a", 1024)
