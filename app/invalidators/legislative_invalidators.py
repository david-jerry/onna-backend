"""
Append to app/invalidators/invalidators.py
"""
from typing import Optional
from uuid import UUID
from app.services.cache_manager import CacheManager


async def invalidate_legislative_caches(
    cache: CacheManager,
    legislative_id: Optional[UUID] = None,
    slug: Optional[str] = None,
) -> None:
    """
    Bust every cache entry that could contain data for a legislative record.

    Called after any write to Legislatives or LegislativeTenure rows.

    Keys busted:
      - legislative:{id}        — detail cache by UUID
      - legislative:{slug}      — detail cache by slug
      - tag "legislatives"      — active list pages
      - tag "legislative-list"  — alias
      - tag "past-leaders"      — hall of past leaders pages
    """
    keys = []
    if legislative_id:
        keys.append(f"legislative:{legislative_id}")
    if slug:
        keys.append(f"legislative:{slug}")
    if keys:
        await cache.invalidate_many(keys)
    await cache.invalidate_by_tags(["legislatives", "legislative-list", "past-leaders"])
