"""
app/utils/distributed_lock.py

Async distributed lock using Redis, plus a LockManager dependency that
wraps withLock() for clean injection into FastAPI routes.

Route usage:

    @router.patch("/users/{user_id}")
    async def update_user(
        user_id: UUID,
        body: UserUpdateRequest,
        lock: LockDep,
    ):
        async def _update():
            user = await User.get(id=user_id)
            user.first_name = body.first_name
            await user.save()
            return user

        return await lock(f"user:{user_id}", _update)
"""

import asyncio
import uuid
from typing import Annotated, Any, Awaitable, Callable, Optional

from fastapi import Depends, HTTPException
from redis.asyncio import Redis

from app.dependencies.redis_dependency import RedisDep
from app.core.logging import CLogger


# ---------------------------------------------------------------------------
# RedisLock
# ---------------------------------------------------------------------------

class RedisLock:
    """
    Async distributed lock backed by Redis.

    Acquisition:  SET NX EX — atomic, safe against double-acquire
    Release:      Lua script — atomic owner check + delete, prevents
                  a crashed/slow holder from releasing a lock it no longer owns

    Use via the context manager or via LockManager / withLock() below.
    """

    _RELEASE_SCRIPT = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """

    def __init__(self, redis: Redis, name: str, timeout: int = 30) -> None:
        self.redis = redis
        self.lock_key = f"lock:{name}"
        self.timeout = timeout
        self.token = str(uuid.uuid4())
        self.acquired = False

    async def __aenter__(self) -> "RedisLock":
        acquired = await self.acquire(blocking=True, blocking_timeout=10.0)
        if not acquired:
            raise RuntimeError(
                f"Could not acquire lock '{self.lock_key}' within the timeout window."
            )
        self.acquired = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.acquired:
            await self.release()
            self.acquired = False

    async def acquire(
        self,
        blocking: bool = True,
        blocking_timeout: Optional[float] = None,
    ) -> bool:
        loop = asyncio.get_event_loop()
        start = loop.time()

        while True:
            acquired = await self.redis.set(
                self.lock_key,
                self.token,
                nx=True,
                ex=self.timeout,
            )
            if acquired:
                CLogger.debug(f"Lock acquired: {self.lock_key} (token={self.token[:8]}…)")
                return True

            if not blocking:
                return False

            if blocking_timeout is not None:
                elapsed = loop.time() - start
                if elapsed >= blocking_timeout:
                    CLogger.warning(f"Lock timed out after {elapsed:.2f}s: {self.lock_key}")
                    return False

            await asyncio.sleep(0.05 + 0.05 * (loop.time() % 1))

    async def release(self) -> None:
        released = await self.redis.eval(  # type: ignore[attr-defined]
            self._RELEASE_SCRIPT, 1, self.lock_key, self.token
        )
        if released:
            CLogger.debug(f"Lock released: {self.lock_key}")
        else:
            CLogger.warning(f"Lock already expired or stolen: {self.lock_key}")


# ---------------------------------------------------------------------------
# LockManager — injectable callable
# ---------------------------------------------------------------------------

class LockManager:
    """
    Request-scoped lock manager injected via LockDep.

    Calling an instance is equivalent to calling withLock() but without
    needing to pass `redis` explicitly — it's already bound at injection time.

    Usage:
        async def my_route(lock: LockDep):
            result = await lock("order:123", _do_work, timeout=15)
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def __call__(
        self,
        resource: str,
        fn: Callable[[], Awaitable[Any]],
        timeout: int = 30,
        blocking_timeout: float = 10.0,
    ) -> Any:
        """
        Acquire a distributed lock on `resource`, execute `fn`, then release.

        Args:
            resource:         Unique resource identifier, e.g. "user:123"
            fn:               Zero-argument async callable (the critical section)
            timeout:          Lock TTL in seconds (auto-expiry on crash)
            blocking_timeout: Max seconds to wait for acquisition before 503

        Returns:
            Whatever `fn` returns.

        Raises:
            HTTPException 503: lock could not be acquired
            Any exception raised by `fn` (re-raised after lock release)
        """
        lock = RedisLock(self._redis, resource, timeout=timeout)

        acquired = await lock.acquire(blocking=True, blocking_timeout=blocking_timeout)
        if not acquired:
            CLogger.warning(f"LockManager: could not acquire '{resource}' — 503")
            raise HTTPException(
                status_code=503,
                detail=f"Resource '{resource}' is currently locked. Please retry shortly.",
                headers={"Retry-After": "2"},
            )

        CLogger.debug(f"LockManager: entered critical section '{resource}'")
        try:
            return await fn()
        except Exception as exc:
            CLogger.error(f"LockManager: exception in critical section '{resource}': {exc}")
            raise
        finally:
            await lock.release()
            CLogger.debug(f"LockManager: exited critical section '{resource}'")





# ---------------------------------------------------------------------------
# Standalone withLock() — kept for non-route contexts (background tasks, etc.)
# ---------------------------------------------------------------------------

async def withLock(
    redis: Redis,
    resource: str,
    fn: Callable[[], Awaitable[Any]],
    timeout: int = 30,
    blocking_timeout: float = 10.0,
) -> Any:
    """
    Standalone lock helper for use outside FastAPI routes
    (e.g. ARQ background tasks, startup hooks, scripts).

    Prefer LockDep in routes — withLock requires passing redis explicitly.
    """
    manager = LockManager(redis)
    return await manager(resource, fn, timeout=timeout, blocking_timeout=blocking_timeout)
