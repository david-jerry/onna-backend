"""
Cache invalidation helpers for the Village domain.

Cache key structure:
  village:{slug}                    — single village detail (with relations)
  village:list                      — paginated village list
  village:{slug}:cultures           — cultures list for a village
  village:{slug}:landmarks          — landmarks list for a village
  village:{slug}:prominent-persons  — prominent persons list
  village:{slug}:natural-resources  — natural resources list
  village:{slug}:leader             — current leader for a village
"""
from typing import Optional
from app.services.cache_manager import CacheManager


async def invalidate_village_caches(
    cache: CacheManager,
    slug: Optional[str] = None,
) -> None:
    """
    Bust village caches.

    Always busts the list cache. If slug is provided, also busts the detail
    cache and all child relation caches for that village.
    """
    await cache.invalidate_by_tags(["villages", "village-list"])

    if slug:
        await cache.invalidate_many([
            f"village:{slug}",
            f"village:{slug}:cultures",
            f"village:{slug}:landmarks",
            f"village:{slug}:prominent-persons",
            f"village:{slug}:natural-resources",
            f"village:{slug}:leader",
        ])


async def invalidate_village_child_caches(
    cache: CacheManager,
    slug: str,
    child: str,
) -> None:
    """
    Bust only the child relation cache for a village plus the detail cache
    (since the detail embeds all children).

    child should be one of:
      "cultures" | "landmarks" | "prominent-persons" |
      "natural-resources" | "leader"
    """
    await cache.invalidate_many([
        f"village:{slug}",
        f"village:{slug}:{child}",
    ])
    # Always bust the list too — published status or name changes
    # on children can affect list ordering/display
    await cache.invalidate_by_tags(["villages", "village-list"])