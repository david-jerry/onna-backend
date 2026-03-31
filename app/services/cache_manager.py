"""
app/services/cache_manager.py

Async Redis cache manager with tag-based invalidation and a cache_data()
helper that handles the cache-or-fetch pattern in a single call.
"""
import json
from typing import Any, Callable, Awaitable, List, Optional, TypeVar

from redis.asyncio import Redis

from app.core.logging import CLogger

T = TypeVar("T")


class CacheManager:
    """
    Async Redis cache manager with:
    - get / set / invalidate by key or tag or pattern
    - cache_data(): cache-or-fetch in one call, handles serialization
    """

    def __init__(self, redis: Redis, prefix: str = "cache") -> None:
        self.r = redis
        self.prefix = prefix

    def get_redis(self) -> Redis:
        return self.r

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _full_key(self, key: str) -> str:
        return f"{self.prefix}:{key}"

    def _tag_key(self, tag: str) -> str:
        return f"{self.prefix}:tag:{tag}"

    def _serialize(self, value: Any) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        return str(value)

    def _deserialize(self, raw: str | bytes) -> Any:
        # Redis always returns bytes when decode_responses=False (your setup).
        # Decode to str first, then attempt JSON parse.
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    # ------------------------------------------------------------------
    # Core get / set
    # ------------------------------------------------------------------

    async def get(self, key: str) -> Optional[Any]:
        """Fetch a cached value by key. Returns None on miss."""
        value = await self.r.get(self._full_key(key))
        if value is None:
            return None
        return self._deserialize(value)

    async def set(
        self,
        key: str,
        value: Any,
        ttl: int = 3600,
        tags: Optional[List[str]] = None,
    ) -> None:
        """
        Store a value with an optional TTL and tag associations.

        Tags allow bulk invalidation later:
            await cache.invalidate_by_tag("users")
        """
        full_key = self._full_key(key)
        await self.r.setex(full_key, ttl, self._serialize(value))

        if tags:
            for tag in tags:
                tag_key = self._tag_key(tag)
                await self.r.sadd(tag_key, full_key)  # type: ignore[attr-defined]
                # Keep the tag set alive at least as long as the longest entry
                await self.r.expire(tag_key, ttl)

        CLogger.debug(f"Cache set: {full_key} (ttl={ttl}s, tags={tags})")

    # ------------------------------------------------------------------
    # cache_data — cache-or-fetch in one call
    # ------------------------------------------------------------------

    async def cache_data(
        self,
        key: str,
        fetch_fn: Callable[[], Awaitable[T]],
        ttl: int = 3600,
        tags: Optional[List[str]] = None,
    ) -> T:
        """
        Return cached data if available, otherwise call fetch_fn(),
        store the result, and return it.

        Args:
            key:       Cache key (without prefix)
            fetch_fn:  Zero-argument async callable that queries the DB.
                       Must return a JSON-serializable value (dict, list,
                       or a Pydantic model that has been .model_dump()'d).
            ttl:       Cache TTL in seconds
            tags:      Tag strings for group invalidation

        Returns:
            Cached or freshly fetched data (same type as fetch_fn returns).

        Example:
            user_data = await cache.cache_data(
                key=f"user:{user_id}",
                fetch_fn=lambda: User.objects.get_full(user_id),
                ttl=300,
                tags=["users", f"user:{user_id}"],
            )
        """
        cached = await self.get(key)
        if cached is not None:
            CLogger.debug(f"Cache hit: {self._full_key(key)}")
            return cached  # type: ignore[return-value]

        CLogger.debug(f"Cache miss: {self._full_key(key)} — fetching from DB")
        result = await fetch_fn()
        await self.set(key, result, ttl=ttl, tags=tags)
        return result

    # ------------------------------------------------------------------
    # Invalidation
    # ------------------------------------------------------------------

    async def invalidate(self, key: str) -> None:
        """Delete a single cache entry by key."""
        deleted = await self.r.delete(self._full_key(key))
        CLogger.debug(f"Cache invalidated: {self._full_key(key)} (deleted={deleted})")

    async def invalidate_many(self, keys: List[str]) -> None:
        """Delete multiple cache entries in a single Redis call."""
        if not keys:
            return
        full_keys = [self._full_key(k) for k in keys]
        await self.r.delete(*full_keys)
        CLogger.debug(f"Cache invalidated {len(full_keys)} keys")

    async def invalidate_by_tag(self, tag: str) -> None:
        """
        Delete every cache entry associated with a tag, then delete the tag set.

        Use after any write that affects a group of cached resources:
            await cache.invalidate_by_tag("users")
            await cache.invalidate_by_tag(f"user:{user_id}")
        """
        tag_key = self._tag_key(tag)
        keys: set = await self.r.smembers(tag_key)  # type: ignore[attr-defined]
        if keys:
            await self.r.delete(*keys)
            CLogger.debug(f"Cache tag '{tag}': invalidated {len(keys)} entries")
        await self.r.delete(tag_key)

    async def invalidate_by_tags(self, tags: List[str]) -> None:
        """Invalidate multiple tags in one call."""
        for tag in tags:
            await self.invalidate_by_tag(tag)

    async def invalidate_pattern(self, pattern: str) -> None:
        """
        Delete all keys matching a glob pattern (scans the keyspace).
        Use sparingly on large datasets — SCAN is O(N).

        Example:
            await cache.invalidate_pattern("user:*")
        """
        count = 0
        async for key in self.r.scan_iter(match=f"{self.prefix}:{pattern}"):
            await self.r.delete(key)
            count += 1
        CLogger.debug(f"Cache pattern '{pattern}': invalidated {count} keys")
