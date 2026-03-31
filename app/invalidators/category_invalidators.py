"""
app/invalidators/invalidators.py

Cache invalidation helpers for each resource domain.

These are intentionally separate from LockDep — the lock prevents concurrent
writes; invalidation removes stale reads. They are always called *after* the
lock releases so the next read gets a fresh DB fetch.

Naming convention for cache keys (must match what cache_data() sets):
    user:{id}               — UserRead
    user:full:{id}          — UserDetailedRead
    user:sso:{id}           — SSO accounts list
    category:{id}           — CategoryRead
    tag:{id}                — TagRead
    tags:{tag_id}           — per-tag product list
    Tag sets: "users", "user-list", "categories", "category-list", "tags", "tag-list"
"""
from uuid import UUID

from app.dependencies.redis_dependency import CacheDep
from app.services.cache_manager import CacheManager




# ---------------------------------------------------------------------------
# Category
# ---------------------------------------------------------------------------

async def invalidate_category_caches(cache: CacheManager, category_id: UUID) -> None:
    """
    Bust every cache entry that could contain data for this category.

    Called after create, update, or delete of a Category row.
    """
    await cache.invalidate(f"category:{category_id}")
    await cache.invalidate_by_tags(["categories", "category-list"])


# ---------------------------------------------------------------------------
# Tag
# ---------------------------------------------------------------------------

async def invalidate_tag_caches(cache: CacheManager, tag_id: UUID) -> None:
    """
    Bust every cache entry that could contain data for this tag.

    Called after create, update, or delete of a Tag row.
    Includes the per-tag product list key (tags:{tag_id}) since changing a
    tag's slug or name makes any cached product listing under it stale.
    """
    await cache.invalidate_many([
        f"tag:{tag_id}",
        f"tags:{tag_id}",   # product list cached by Tag.objects.get_products_by_slug
    ])
    await cache.invalidate_by_tags(["tags", "tag-list"])
