from typing import Optional
from uuid import UUID
from app.services.cache_manager import CacheManager


# ─────────────────────────────────────────────────────────────────────────────
# app/invalidators/order_invalidators.py
# ─────────────────────────────────────────────────────────────────────────────

async def invalidate_order_caches(
    cache: CacheManager,
    user_id=None,
    order_id: Optional[UUID] = None,
) -> None:
    """
    Bust every cache entry that could contain Order data for a user.

    Keys busted:
      - order:{order_id}:user:{user_id}   — specific order detail
      - tag "orders:user:{user_id}"       — all order list pages for this user
    """
    keys = []
    if order_id and user_id:
        keys.append(f"order:{order_id}:user:{user_id}")
    if keys:
        await cache.invalidate_many(keys)
    if user_id:
        await cache.invalidate_by_tags([f"orders:user:{user_id}"])
