"""
app/api/dependencies/auth.py

FastAPI authentication and RBAC dependencies.
Uses Annotated + Depends for the standard FastAPI dependency pattern.

Usage in a route:

    @router.get("/me")
    async def get_me(user: CurrentUserDep) -> UserDetailedRead:
        ...

    @router.delete("/admin/users/{user_id}")
    async def delete_user(admin: AdminDep) -> APIResponse[None]:
        ...
"""
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials

from app.core.logging import CLogger
from app.models.account import User
from app.security.jwt import decode_access_token, security_scheme
from app.dependencies.redis_dependency import CacheDep
from app.services.cache_manager import CacheManager


# ---------------------------------------------------------------------------
# Shared prefetch list — used wherever the full user graph is needed
# ---------------------------------------------------------------------------

USER_PREFETCHES = [
    "profile",
    "mfa",
    "settings",
    "notification_settings",
    "sso_accounts",
    "passkeys",
]

# Annotated alias for the optional Bearer token extracted by HTTPBearer
AuthCredentials = Annotated[
    Optional[HTTPAuthorizationCredentials],
    Depends(security_scheme),
]

# ---------------------------------------------------------------------------
# Core user resolver
# ---------------------------------------------------------------------------

async def get_current_user(
    auth: AuthCredentials,
    cache: CacheDep,
) -> User:
    """
    Resolve the currently authenticated user from the Bearer token.

    Flow:
      1. Reject missing credentials immediately (401)
      2. Check token blacklist in Redis before decoding (saves CPU on revoked tokens)
      3. Decode and validate the JWT
      4. Look up the user by email from the token's 'sub' claim
      5. Reject inactive accounts (403)
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not auth:
        raise credentials_exception

    # O(1) blacklist check before any JWT work
    if await cache.get(f"blacklist:{auth.credentials}"):
        CLogger.warning("Security: Blocked attempt using a revoked token.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
        )

    payload = decode_access_token(auth.credentials)
    if not payload:
        raise credentials_exception

    email: Optional[str] = payload.get("sub")
    if not email:
        CLogger.error("Auth: Token payload is missing the 'sub' field.")
        raise credentials_exception

    # Lean fetch — no joins, just the user row itself
    user = await User.get_or_none(email=email)
    if user is None:
        CLogger.warning(f"Auth: User '{email}' not found in database.")
        raise credentials_exception

    if not user.is_active:
        CLogger.warning(f"Auth: Inactive user '{email}' attempted access.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )

    return user


async def get_current_user_optional(
    auth: AuthCredentials,
    cache: CacheDep,
) -> Optional[User]:
    """
    Soft variant of get_current_user.
    Returns None instead of raising 401 — use on endpoints that serve
    both authenticated and anonymous users differently.
    """
    try:
        return await get_current_user(auth, cache)
    except HTTPException:
        return None


# ---------------------------------------------------------------------------
# RBAC resolvers
# ---------------------------------------------------------------------------

async def get_current_staff(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Require at least STAFF privileges (staff | moderator | admin)."""
    if not current_user.is_staff:
        CLogger.warning(
            f"Security: Non-staff user '{current_user.email}' was denied access."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient privileges",
        )
    return current_user


async def get_current_moderator(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Require at least MODERATOR privileges (moderator | admin)."""
    if not current_user.is_moderator:
        CLogger.warning(
            f"Security: Non-moderator user '{current_user.email}' was denied access."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient privileges",
        )
    return current_user


async def get_current_admin(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Require ADMIN privileges only."""
    if not current_user.is_admin:
        CLogger.warning(
            f"Security: Non-admin user '{current_user.email}' was denied access."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrative privileges required",
        )
    return current_user


# ---------------------------------------------------------------------------
# Annotated type aliases — import these into your route files
# ---------------------------------------------------------------------------

CurrentUserDep       = Annotated[User, Depends(get_current_user)]
OptionalUserDep      = Annotated[Optional[User], Depends(get_current_user_optional)]
StaffDep             = Annotated[User, Depends(get_current_staff)]
ModeratorDep         = Annotated[User, Depends(get_current_moderator)]
AdminDep             = Annotated[User, Depends(get_current_admin)]
