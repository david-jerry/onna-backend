from app.services.cache_manager import CacheManager
from uuid import UUID

# ---------------------------------------------------------------------------
# User
# ---------------------------------------------------------------------------

async def invalidate_user_caches(cache: CacheManager, user_id: UUID) -> None:
    """
    Bust every cache entry that could contain data for this user.

    Called after any write that mutates a User, Profile, UserMFA,
    UserSettings, NotificationSettings, Passkey, or SSOAccount row.
    """
    # Per-user detail keys
    await cache.invalidate_many([
        f"user:{user_id}",
        f"user:full:{user_id}",
        f"user:sso:{user_id}",
    ])
    # Tag-based bulk invalidation for paginated list pages that may contain this user
    await cache.invalidate_by_tags(["users", "user-list"])
