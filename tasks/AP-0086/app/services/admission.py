from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import redis.asyncio as aioredis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import (
    QUEUE_CPU,
    QUEUE_GPU_OCR,
    QUEUE_INSPECT,
    QUEUE_PERSIST,
    Settings,
    get_settings,
)
from app.core.exceptions import CapacityExhaustedError, RateLimitExceededError
from app.core.metrics import ADMISSION_REJECTIONS_TOTAL
from app.database.models import AdmissionState, Job
from app.database.session import get_async_session_factory

logger = logging.getLogger(__name__)

KEY_ADMISSION_LEASES = "ap0086:admission:leases"
KEY_ADMISSION_LEASE_BYTES = "ap0086:admission:lease_bytes"
KEY_ADMISSION_TOTAL_BYTES = "ap0086:admission:total_bytes"
KEY_RATELIMIT_PREFIX = "ap0086:ratelimit:"

KEY_BACKLOG_PENDING_JOBS = "ap0086:backlog:pending_jobs"
KEY_BACKLOG_PENDING_PAGES = "ap0086:backlog:pending_pages"
KEY_HYSTERESIS_JOBS = "ap0086:hysteresis:jobs"
KEY_HYSTERESIS_PAGES = "ap0086:hysteresis:pages"
KEY_HYSTERESIS_QUEUE = "ap0086:hysteresis:queue"

_ACQUIRE_LUA = """
local now = tonumber(ARGV[1])
local lease_id = ARGV[2]
local reserve_bytes = tonumber(ARGV[3])
local lease_ttl = tonumber(ARGV[4])
local rate_per_min = tonumber(ARGV[5])
local rate_burst = tonumber(ARGV[6])
local max_inflight = tonumber(ARGV[7])
local max_temp_bytes = tonumber(ARGV[8])
local max_jobs = tonumber(ARGV[9])
local resume_jobs = tonumber(ARGV[10])
local max_pages = tonumber(ARGV[11])
local resume_pages = tonumber(ARGV[12])
local max_queue = tonumber(ARGV[13])
local resume_queue = tonumber(ARGV[14])

-- 1. Token-bucket rate limit per tenant
local rate_per_sec = math.max(0.0, rate_per_min / 60.0)
local rl = redis.call('HMGET', KEYS[4], 'tokens', 'ts')
local tokens = rate_burst
local last_ts = now
if rl[1] ~= false and rl[2] ~= false then
    local prev_tokens = tonumber(rl[1]) or rate_burst
    local prev_ts = tonumber(rl[2]) or now
    tokens = math.min(rate_burst, prev_tokens + math.max(0.0, now - prev_ts) * rate_per_sec)
end
if tokens < 1.0 then
    local retry_after = 60
    if rate_per_sec > 0.0 then
        retry_after = math.max(1, math.ceil((1.0 - tokens) / rate_per_sec))
    end
    return {'RATE_LIMITED', tostring(retry_after)}
end
redis.call('HSET', KEYS[4], 'tokens', tostring(tokens - 1.0), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[4], 3600)

-- 2. Prune expired upload leases and reclaim reserved bytes
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now)
local cur_total = tonumber(redis.call('GET', KEYS[3]) or '0')
for _, exp_id in ipairs(expired) do
    local exp_bytes = tonumber(redis.call('HGET', KEYS[2], exp_id) or '0')
    redis.call('ZREM', KEYS[1], exp_id)
    redis.call('HDEL', KEYS[2], exp_id)
    cur_total = math.max(0, cur_total - exp_bytes)
end
if #expired > 0 then
    redis.call('SET', KEYS[3], tostring(cur_total))
end

-- 3. Check inflight uploads & reserved temp disk bytes
local inflight = redis.call('ZCARD', KEYS[1])
if inflight >= max_inflight then
    return {'CAPACITY', 'inflight', '5'}
end
if (cur_total + reserve_bytes) > max_temp_bytes then
    return {'CAPACITY', 'temp_disk', '5'}
end

-- 4. Check backlog & queue hysteresis latches
local jobs = tonumber(redis.call('GET', KEYS[5]) or '0')
local h_jobs = redis.call('GET', KEYS[7])
if jobs >= max_jobs then
    redis.call('SET', KEYS[7], '1')
    return {'CAPACITY', 'backlog_jobs', '5'}
elseif h_jobs == '1' then
    if jobs <= resume_jobs then
        redis.call('SET', KEYS[7], '0')
    else
        return {'CAPACITY', 'hysteresis_jobs', '5'}
    end
end

local pages = tonumber(redis.call('GET', KEYS[6]) or '0')
local h_pages = redis.call('GET', KEYS[8])
if pages >= max_pages then
    redis.call('SET', KEYS[8], '1')
    return {'CAPACITY', 'backlog_pages', '5'}
elseif h_pages == '1' then
    if pages <= resume_pages then
        redis.call('SET', KEYS[8], '0')
    else
        return {'CAPACITY', 'hysteresis_pages', '5'}
    end
end

local qdepth = redis.call('LLEN', KEYS[10])
    + redis.call('LLEN', KEYS[11])
    + redis.call('LLEN', KEYS[12])
    + redis.call('LLEN', KEYS[13])
local h_queue = redis.call('GET', KEYS[9])
if qdepth >= max_queue then
    redis.call('SET', KEYS[9], '1')
    return {'CAPACITY', 'queue_depth', '5'}
elseif h_queue == '1' then
    if qdepth <= resume_queue then
        redis.call('SET', KEYS[9], '0')
    else
        return {'CAPACITY', 'hysteresis_queue', '5'}
    end
end

-- 5. Grant lease
redis.call('ZADD', KEYS[1], now + lease_ttl, lease_id)
redis.call('HSET', KEYS[2], lease_id, tostring(reserve_bytes))
redis.call('SET', KEYS[3], tostring(cur_total + reserve_bytes))
return {'OK', '0'}
"""

_RELEASE_LUA = """
local lease_id = ARGV[1]
local removed = redis.call('ZREM', KEYS[1], lease_id)
local exp_bytes = tonumber(redis.call('HGET', KEYS[2], lease_id) or '0')
redis.call('HDEL', KEYS[2], lease_id)
if exp_bytes > 0 then
    local cur = tonumber(redis.call('GET', KEYS[3]) or '0')
    redis.call('SET', KEYS[3], tostring(math.max(0, cur - exp_bytes)))
end
return removed
"""

_ADJUST_BACKLOG_LUA = """
local jobs_delta = tonumber(ARGV[1])
local pages_delta = tonumber(ARGV[2])
local max_jobs = tonumber(ARGV[3])
local resume_jobs = tonumber(ARGV[4])
local max_pages = tonumber(ARGV[5])
local resume_pages = tonumber(ARGV[6])

if jobs_delta ~= 0 then
    local cur_jobs = tonumber(redis.call('GET', KEYS[1]) or '0')
    local next_jobs = math.max(0, cur_jobs + jobs_delta)
    redis.call('SET', KEYS[1], tostring(next_jobs))
    if next_jobs >= max_jobs then
        redis.call('SET', KEYS[3], '1')
    elseif next_jobs <= resume_jobs then
        redis.call('SET', KEYS[3], '0')
    end
end

if pages_delta ~= 0 then
    local cur_pages = tonumber(redis.call('GET', KEYS[2]) or '0')
    local next_pages = math.max(0, cur_pages + pages_delta)
    redis.call('SET', KEYS[2], tostring(next_pages))
    if next_pages >= max_pages then
        redis.call('SET', KEYS[4], '1')
    elseif next_pages <= resume_pages then
        redis.call('SET', KEYS[4], '0')
    end
end
return 1
"""


@dataclass(frozen=False)
class AdmissionLease:
    lease_id: str
    tenant_id: str
    backend: Literal["redis", "postgres"]
    reserved_bytes: int
    released: bool = False


def _update_hysteresis_value(
    pipe: Any, hyst_key: str, value: int, max_val: int, resume_val: int
) -> None:
    if value >= max_val:
        pipe.set(hyst_key, "1")
    elif value <= resume_val:
        pipe.set(hyst_key, "0")


async def adjust_backlog_counts(
    redis_client: aioredis.Redis | None,
    *,
    jobs_delta: int = 0,
    pages_delta: int = 0,
    settings: Settings | None = None,
) -> None:
    if redis_client is None or (jobs_delta == 0 and pages_delta == 0):
        return
    cfg = settings or get_settings()
    try:
        await redis_client.eval(
            _ADJUST_BACKLOG_LUA,
            4,
            KEY_BACKLOG_PENDING_JOBS,
            KEY_BACKLOG_PENDING_PAGES,
            KEY_HYSTERESIS_JOBS,
            KEY_HYSTERESIS_PAGES,
            jobs_delta,
            pages_delta,
            cfg.MAX_PENDING_JOBS,
            cfg.RESUME_PENDING_JOBS,
            cfg.MAX_PENDING_PAGES,
            cfg.RESUME_PENDING_PAGES,
        )
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Failed adjusting async Redis backlog counts: %s", exc)


def adjust_backlog_counts_sync(
    redis_client: Any | None,
    *,
    jobs_delta: int = 0,
    pages_delta: int = 0,
    settings: Settings | None = None,
) -> None:
    if redis_client is None or (jobs_delta == 0 and pages_delta == 0):
        return
    cfg = settings or get_settings()
    try:
        redis_client.eval(
            _ADJUST_BACKLOG_LUA,
            4,
            KEY_BACKLOG_PENDING_JOBS,
            KEY_BACKLOG_PENDING_PAGES,
            KEY_HYSTERESIS_JOBS,
            KEY_HYSTERESIS_PAGES,
            jobs_delta,
            pages_delta,
            cfg.MAX_PENDING_JOBS,
            cfg.RESUME_PENDING_JOBS,
            cfg.MAX_PENDING_PAGES,
            cfg.RESUME_PENDING_PAGES,
        )
    except Exception as exc:
        logger.warning("Failed adjusting sync Redis backlog counts: %s", exc)


async def sync_backlog_counts(
    redis_client: aioredis.Redis | None,
    *,
    pending_jobs: int,
    pending_pages: int,
    queue_depth: int | None = None,
    settings: Settings | None = None,
) -> None:
    if redis_client is None:
        return
    cfg = settings or get_settings()
    jobs_val = max(0, int(pending_jobs))
    pages_val = max(0, int(pending_pages))
    try:
        pipe = redis_client.pipeline()
        pipe.set(KEY_BACKLOG_PENDING_JOBS, jobs_val)
        pipe.set(KEY_BACKLOG_PENDING_PAGES, pages_val)
        _update_hysteresis_value(
            pipe, KEY_HYSTERESIS_JOBS, jobs_val, cfg.MAX_PENDING_JOBS, cfg.RESUME_PENDING_JOBS
        )
        _update_hysteresis_value(
            pipe, KEY_HYSTERESIS_PAGES, pages_val, cfg.MAX_PENDING_PAGES, cfg.RESUME_PENDING_PAGES
        )
        if queue_depth is not None:
            _update_hysteresis_value(
                pipe,
                KEY_HYSTERESIS_QUEUE,
                max(0, int(queue_depth)),
                cfg.MAX_QUEUE_DEPTH,
                cfg.RESUME_QUEUE_DEPTH,
            )
        await pipe.execute()
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Failed syncing async Redis backlog counts: %s", exc)


def sync_backlog_counts_sync(
    redis_client: Any | None,
    *,
    pending_jobs: int,
    pending_pages: int,
    queue_depth: int | None = None,
    settings: Settings | None = None,
) -> None:
    if redis_client is None:
        return
    cfg = settings or get_settings()
    jobs_val = max(0, int(pending_jobs))
    pages_val = max(0, int(pending_pages))
    try:
        pipe = redis_client.pipeline()
        pipe.set(KEY_BACKLOG_PENDING_JOBS, jobs_val)
        pipe.set(KEY_BACKLOG_PENDING_PAGES, pages_val)
        _update_hysteresis_value(
            pipe, KEY_HYSTERESIS_JOBS, jobs_val, cfg.MAX_PENDING_JOBS, cfg.RESUME_PENDING_JOBS
        )
        _update_hysteresis_value(
            pipe, KEY_HYSTERESIS_PAGES, pages_val, cfg.MAX_PENDING_PAGES, cfg.RESUME_PENDING_PAGES
        )
        if queue_depth is not None:
            _update_hysteresis_value(
                pipe,
                KEY_HYSTERESIS_QUEUE,
                max(0, int(queue_depth)),
                cfg.MAX_QUEUE_DEPTH,
                cfg.RESUME_QUEUE_DEPTH,
            )
        pipe.execute()
    except Exception as exc:
        logger.warning("Failed syncing sync Redis backlog counts: %s", exc)


class AdmissionController:
    """Atomic Redis Lua admission controller with PostgreSQL short-txn fallback."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        redis_client: aioredis.Redis | None = None,
        session_factory: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._owns_redis = redis_client is None
        self._redis: aioredis.Redis | None = redis_client
        self._session_factory_provider = session_factory or get_async_session_factory
        per_replica_limit = max(
            1, self.settings.MAX_INFLIGHT_UPLOADS // max(1, self.settings.API_REPLICA_COUNT)
        )
        self._fallback_semaphore = asyncio.Semaphore(per_replica_limit)

    @property
    def redis_client(self) -> aioredis.Redis:
        if self._redis is None:
            self._redis = aioredis.from_url(
                self.settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
            )
        return self._redis

    async def close(self) -> None:
        if self._owns_redis and self._redis is not None:
            await self._redis.aclose()
            self._redis = None

    def compute_reserve_bytes(self, content_length: int | None) -> int:
        if content_length is not None and content_length > 0:
            return min(content_length, self.settings.MAX_UPLOAD_BYTES)
        return self.settings.MAX_UPLOAD_BYTES

    def _check_free_disk(self, reserve_bytes: int) -> None:
        temp_dir = Path(self.settings.UPLOAD_TEMP_DIR)
        temp_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(temp_dir)
        if usage.free - reserve_bytes < self.settings.MIN_FREE_DISK_BYTES:
            ADMISSION_REJECTIONS_TOTAL.labels(reason="disk_free").inc()
            raise CapacityExhaustedError(
                "Insufficient free temporary disk space", retry_after=10
            )

    async def _acquire_redis_lease(
        self, tenant_id: str, lease_id: str, reserve_bytes: int
    ) -> AdmissionLease:
        now = time.time()
        lease_ttl = self.settings.UPLOAD_TOTAL_TIMEOUT_SEC + 30.0
        keys = [
            KEY_ADMISSION_LEASES,
            KEY_ADMISSION_LEASE_BYTES,
            KEY_ADMISSION_TOTAL_BYTES,
            f"{KEY_RATELIMIT_PREFIX}{tenant_id}",
            KEY_BACKLOG_PENDING_JOBS,
            KEY_BACKLOG_PENDING_PAGES,
            KEY_HYSTERESIS_JOBS,
            KEY_HYSTERESIS_PAGES,
            KEY_HYSTERESIS_QUEUE,
            QUEUE_INSPECT,
            QUEUE_CPU,
            QUEUE_GPU_OCR,
            QUEUE_PERSIST,
        ]
        args = [
            f"{now:.6f}",
            lease_id,
            str(reserve_bytes),
            f"{lease_ttl:.2f}",
            str(self.settings.RATE_LIMIT_PER_TOKEN),
            str(self.settings.RATE_LIMIT_BURST),
            str(self.settings.MAX_INFLIGHT_UPLOADS),
            str(self.settings.MAX_TEMP_DISK_BYTES),
            str(self.settings.MAX_PENDING_JOBS),
            str(self.settings.RESUME_PENDING_JOBS),
            str(self.settings.MAX_PENDING_PAGES),
            str(self.settings.RESUME_PENDING_PAGES),
            str(self.settings.MAX_QUEUE_DEPTH),
            str(self.settings.RESUME_QUEUE_DEPTH),
        ]
        result = await self.redis_client.eval(_ACQUIRE_LUA, len(keys), *keys, *args)
        status = str(result[0]) if result else "ERROR"
        if status == "RATE_LIMITED":
            retry_after = int(result[1]) if len(result) > 1 else 1
            ADMISSION_REJECTIONS_TOTAL.labels(reason="rate_limit").inc()
            raise RateLimitExceededError("Token rate limit exceeded", retry_after=retry_after)
        if status == "CAPACITY":
            reason = str(result[1]) if len(result) > 1 else "capacity"
            retry_after = int(result[2]) if len(result) > 2 else 5
            ADMISSION_REJECTIONS_TOTAL.labels(reason=reason).inc()
            raise CapacityExhaustedError(
                f"Admission capacity exhausted ({reason})", retry_after=retry_after
            )
        if status != "OK":
            raise CapacityExhaustedError("Admission controller error", retry_after=5)

        return AdmissionLease(
            lease_id=lease_id,
            tenant_id=tenant_id,
            backend="redis",
            reserved_bytes=reserve_bytes,
            released=False,
        )

    async def _acquire_postgres_lease(
        self, tenant_id: str, lease_id: str, reserve_bytes: int
    ) -> AdmissionLease:
        if self.settings.REDIS_REQUIRED_FOR_ADMISSION:
            ADMISSION_REJECTIONS_TOTAL.labels(reason="redis_unavailable").inc()
            raise CapacityExhaustedError(
                "Redis unavailable and required for admission", retry_after=5
            )

        try:
            await asyncio.wait_for(self._fallback_semaphore.acquire(), timeout=0.05)
        except TimeoutError as exc:
            ADMISSION_REJECTIONS_TOTAL.labels(reason="fallback_semaphore").inc()
            raise CapacityExhaustedError(
                "API replica upload capacity exhausted", retry_after=5
            ) from exc

        try:
            factory = self._session_factory_provider()
            async with factory() as session:
                async with session.begin():
                    state_res = await session.execute(
                        select(AdmissionState).where(AdmissionState.id == 1).with_for_update()
                    )
                    state = state_res.scalar_one_or_none()
                    if state is None:
                        state = AdmissionState(
                            id=1, active_staging_uploads=0, active_staging_bytes=0
                        )
                        session.add(state)
                        await session.flush()

                    active_jobs_res = await session.execute(
                        select(func.count())
                        .select_from(Job)
                        .where(
                            Job.status.in_(
                                ("PENDING", "INSPECTING", "PROCESSING", "WAITING_DEDUP")
                            )
                        )
                    )
                    active_jobs = int(active_jobs_res.scalar_one())
                    if active_jobs >= self.settings.MAX_PENDING_JOBS:
                        ADMISSION_REJECTIONS_TOTAL.labels(reason="pg_backlog_jobs").inc()
                        raise CapacityExhaustedError(
                            "Pending jobs capacity exhausted", retry_after=5
                        )
                    if state.active_staging_uploads >= self.settings.MAX_INFLIGHT_UPLOADS:
                        ADMISSION_REJECTIONS_TOTAL.labels(reason="pg_inflight").inc()
                        raise CapacityExhaustedError(
                            "Inflight uploads capacity exhausted", retry_after=5
                        )
                    if (
                        state.active_staging_bytes + reserve_bytes
                        > self.settings.MAX_TEMP_DISK_BYTES
                    ):
                        ADMISSION_REJECTIONS_TOTAL.labels(reason="pg_temp_disk").inc()
                        raise CapacityExhaustedError(
                            "Staging temp disk capacity exhausted", retry_after=5
                        )

                    state.active_staging_uploads += 1
                    state.active_staging_bytes += reserve_bytes
        except Exception:
            self._fallback_semaphore.release()
            raise

        return AdmissionLease(
            lease_id=lease_id,
            tenant_id=tenant_id,
            backend="postgres",
            reserved_bytes=reserve_bytes,
            released=False,
        )

    async def acquire_upload_lease(
        self, tenant_id: str, content_length: int | None
    ) -> AdmissionLease:
        reserve_bytes = self.compute_reserve_bytes(content_length)
        self._check_free_disk(reserve_bytes)
        lease_id = str(uuid4())

        try:
            return await self._acquire_redis_lease(tenant_id, lease_id, reserve_bytes)
        except (RateLimitExceededError, CapacityExhaustedError):
            raise
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis admission failed, using Postgres fallback: %s", exc)
            return await self._acquire_postgres_lease(tenant_id, lease_id, reserve_bytes)

    async def release_upload_lease(self, lease: AdmissionLease) -> None:
        if lease.released:
            return
        lease.released = True

        if lease.backend == "redis":
            try:
                await self.redis_client.eval(
                    _RELEASE_LUA,
                    3,
                    KEY_ADMISSION_LEASES,
                    KEY_ADMISSION_LEASE_BYTES,
                    KEY_ADMISSION_TOTAL_BYTES,
                    lease.lease_id,
                )
            except (RedisError, OSError, TimeoutError) as exc:
                logger.warning(
                    "Failed releasing Redis upload lease %s (will expire via TTL): %s",
                    lease.lease_id,
                    exc,
                )
            return

        try:
            factory = self._session_factory_provider()
            async with factory() as session:
                async with session.begin():
                    state_res = await session.execute(
                        select(AdmissionState).where(AdmissionState.id == 1).with_for_update()
                    )
                    state = state_res.scalar_one_or_none()
                    if state is not None:
                        state.active_staging_uploads = max(0, state.active_staging_uploads - 1)
                        state.active_staging_bytes = max(
                            0, state.active_staging_bytes - lease.reserved_bytes
                        )
        except Exception as exc:
            logger.warning(
                "Failed releasing Postgres upload lease %s: %s", lease.lease_id, exc
            )
        finally:
            self._fallback_semaphore.release()
