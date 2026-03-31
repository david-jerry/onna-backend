from typing import Optional
from uuid import UUID
from app.services.cache_manager import CacheManager

# ─────────────────────────────────────────────────────────────────────────────
# app/invalidators/product_invalidators.py
# ─────────────────────────────────────────────────────────────────────────────

async def invalidate_product_caches(
    cache: CacheManager,
    product_id: Optional[UUID] = None,
) -> None:
    """
    Bust every cache entry that could contain data for a Product record.

    Keys busted:
      - product:{product_id}           — detail cache
      - product:{product_id}:variants  — variants list cache
      - tag "products"                 — paginated public lists
      - tag "product-list"             — alias
    """
    keys = []
    if product_id:
        keys.extend([
            f"product:{product_id}",
            f"product:{product_id}:variants",
        ])
    if keys:
        await cache.invalidate_many(keys)
    await cache.invalidate_by_tags(["products", "product-list"])

