"""
app/invalidators/invalidators.py  — blog section

Add to the existing invalidators.py alongside user/category/tag functions.
"""
from typing import Optional
from app.services.cache_manager import CacheManager


async def invalidate_blog_caches(
    cache: CacheManager,
    slug: Optional[str] = None,
) -> None:
    """
    Bust every cache entry that could contain data for blog posts.

    Called after any create, update, or delete of a Blog row.

    Keys busted:
      - blog:{slug}         — detail + images cache for a specific post
      - blog:{slug}:images  — images-only cache for a specific post
      - tag set "blogs"     — all paginated blog list pages
      - tag set "blog-list" — alias used by the list endpoint
    """
    if slug:
        await cache.invalidate_many([
            f"blog:{slug}",
            f"blog:{slug}:images",
        ])
    await cache.invalidate_by_tags(["blogs", "blog-list"])
