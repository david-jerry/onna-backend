from typing import Optional
from uuid import UUID
from app.services.cache_manager import CacheManager
# ─────────────────────────────────────────────────────────────────────────────
# app/invalidators/compliance_invalidators.py
# ─────────────────────────────────────────────────────────────────────────────

async def invalidate_compliance_caches(
    cache: CacheManager,
    vendor_id: Optional[UUID] = None,
    regulation_id: Optional[UUID] = None,
) -> None:
    """
    Bust every cache entry that could contain compliance or regulation data.

    Keys busted:
      - compliance:vendor:{vendor_id}          — staff compliance list for a vendor
      - compliance:mine:*  (via tag)           — vendor's own compliance view
      - tag "regulations"                      — regulation list pages
      - tag "regulation-list"                  — alias
      - tag "compliance"                       — all compliance caches
    """
    keys = []
    if vendor_id:
        keys.append(f"compliance:vendor:{vendor_id}")
    if regulation_id:
        keys.append(f"regulation:{regulation_id}")
    if keys:
        await cache.invalidate_many(keys)
    await cache.invalidate_by_tags(["regulations", "regulation-list", "compliance"])
