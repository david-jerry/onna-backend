"""
app/api/dependencies/redis.py

FastAPI dependencies for Redis, Arq worker pool, and CacheManager.
Uses Annotated + Depends for the standard FastAPI dependency pattern.

Usage in a route:

    @router.get("/")
    async def my_route(cache: CacheDep, worker: WorkerPoolDep):
        ...
"""
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import Depends, HTTPException, Request

import redis.asyncio as redis

from app.services.cache_manager import CacheManager


# ---------------------------------------------------------------------------
# Dependency functions
# ---------------------------------------------------------------------------

async def get_worker_pool(request: Request) -> ArqRedis:
    """Retrieve the Arq worker pool attached to app state at startup."""
    pool: ArqRedis | None = getattr(request.app.state, "arq_pool", None)
    if not pool:
        raise HTTPException(status_code=500, detail="Arq pool not initialized.")
    return pool


async def get_redis(request: Request) -> redis.Redis:
    """Retrieve the general-purpose async Redis client from app state."""
    client: redis.Redis | None = getattr(request.app.state, "redis", None)
    if not client:
        raise HTTPException(status_code=500, detail="Redis not initialized.")
    return client


async def get_cache_manager(
    redis_client: Annotated[redis.Redis, Depends(get_redis)],
) -> CacheManager:
    """Construct a CacheManager wrapping the shared Redis client."""
    return CacheManager(redis_client)


# ---------------------------------------------------------------------------
# Annotated type aliases — import these into your route files
# ---------------------------------------------------------------------------

RedisDep = Annotated[redis.Redis, Depends(get_redis)]
WorkerPoolDep = Annotated[ArqRedis, Depends(get_worker_pool)]
CacheDep = Annotated[CacheManager, Depends(get_cache_manager)]
