from typing import Optional
from uuid import UUID
from app.services.cache_manager import CacheManager

async def invalidate_vendor_caches(
    cache: CacheManager,
    vendor_id: Optional[UUID] = None,
    user_id: Optional[UUID] = None,
) -> None:
    """
    Bust every cache entry that could contain data for a Vendor record.

    Keys busted:
      - vendor:{vendor_id}         — public detail cache by UUID
      - vendor:mine:{user_id}      — owner's own profile cache
      - tag "vendors"              — paginated public lists
      - tag "vendor-list"          — alias
      - tag "admin-vendors"        — staff list pages
    """
    keys = []
    if vendor_id:
        keys.append(f"vendor:{vendor_id}")
    if user_id:
        keys.append(f"vendor:mine:{user_id}")
    if keys:
        await cache.invalidate_many(keys)
    await cache.invalidate_by_tags(["vendors", "vendor-list", "admin-vendors"])


