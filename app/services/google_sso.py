import asyncio
from typing import Optional, Any
from fastapi import HTTPException
from app.core.logging import CLogger
from app.core.config import settings
from app.security.jwt import create_access_token
from app.enums.auth import Role
from app.enums.settings import Theme, Language
from app.models.account import User, SSOAccount, Profile
from app.models.settings import UserSettings, NotificationSettings
from app.schemas.auth_response import UserLoginResponse
from app.services.cache_manager import CacheManager
from app.services.locking_manager import RedisLock

# --- ORM Specific Imports ---

from tortoise.transactions import in_transaction

from app.invalidators.user_invalidators import invalidate_user_caches

# http://localhost:3000//auth/magic-link/callback?email=jeremiahedavid@gmail.com&token=vE9j2cRkhHNXQZQgM7QcUrA-0pfd2ZSg1Vu-Xbl6C0Q


async def find_or_create_google_user(
    email: str,
    image: Optional[str],
    google_id: str,
    cache: CacheManager,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
    session: Optional[Any] = None,
) -> UserLoginResponse:
    """
    Finds or creates a user based on Google SSO data.

    Optimizations:
    - O(1) atomicity using RedisLock to prevent duplicate account creation.
    - Pessimistic locking (select_for_update) inside transactions.
    - Invalidation of user-specific caches upon state changes.
    """
    email_clean = email.lower()

    # 1. PREVENT RACE CONDITIONS
    # We lock based on email to ensure multiple SSO callbacks for the same user are queued
    lock = RedisLock(cache.get_redis(), f"lock:google_sso:{email_clean}", timeout=15)
    try:
        async with lock:
            # 2. ATOMIC LOOKUP & CREATE/UPDATE
            async with in_transaction():
                # Check for existing SSO account first (Fastest path)
                sso_account = await SSOAccount.get_or_none(
                    provider_id=google_id,
                    provider="google"
                ).prefetch_related("user").select_for_update() # type: ignore

                if sso_account:
                    user = sso_account.user
                    CLogger.info(f"SSO: Linked account found for: {email_clean}")
                else:
                    # Check if a user exists with this email but no Google link yet
                    user = await User.get_or_none(email=email_clean).select_for_update() # type: ignore

                    if user:
                        CLogger.info(f"SSO: Existing email found, linking Google: {email_clean}")
                        await SSOAccount.create(user=user, provider="google", provider_id=google_id)
                    else:
                        # Full Registration Flow
                        CLogger.info(f"SSO: Creating new user for: {email_clean}")
                        user = await User.create(
                            email=email_clean,
                            email_verified=True,
                            role=Role.ADMIN if settings.ADMIN_EMAIL == email_clean else Role.USER,
                        )
                        await SSOAccount.create(user=user, provider="google", provider_id=google_id)
                        await Profile.create(
                            user=user,
                            first_name=first_name,
                            last_name=last_name,
                            image=image
                        )
                        await UserSettings.create(user=user, theme=Theme.SYSTEM, language=Language.EN)
                        await NotificationSettings.create(user=user)

                # Ensure verified status is updated if not already
                if not user.email_verified:
                    user.email_verified = True
                    await user.save()

            # 3. CACHE INVALIDATION
            # If the user existed, their profile/session might be cached. Purge it.
            await invalidate_user_caches(cache, user.id)

            # 4. FINALIZE
            access_token = create_access_token(data={"sub": user.email})

            # Using model_validate for consistent schema output
            return UserLoginResponse(
                access_token=access_token,
                is_active=user.is_active,
                token_type="bearer"
            )
    except asyncio.TimeoutError:
        CLogger.warning(f"SSO Lock timeout for {email_clean}")
        raise HTTPException(status_code=503, detail="Authentication is busy, please try again.")
    except Exception as e:
        CLogger.error(f"SSO Service Error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e) if len(str(e)) > 0 else "Authentication processing failed")
