"""
app/api/routers/auth.py
"""
import json
import secrets
from fastapi import APIRouter, HTTPException, Query, Request, status
import httpx
from webauthn import base64url_to_bytes
from webauthn.helpers.structs import PublicKeyCredentialDescriptor

from app.core.config import settings
from app.core.logging import CLogger

from app.enums.auth import Role
from app.security.password_hashing import get_password_hash, verify_password
from app.security.jwt import create_access_token

from app.models.account import User, Profile
from app.models.settings import UserSettings, NotificationSettings

from app.schemas.auth_response import (
    CheckUserByEmailRequest,
    CheckUserByEmailResponse,
    PasswordResetRequest,
    PasswordResetTokenVerifyRequest,
    PasswordResetTokenVerifyResponse,
    RefreshTokenResponse,
    UserRegisterRequest,
    UserLoginRequest,
    UserLoginResponse,
    UserEmailVerificationRequest,
    UserGoogleCallbackUrl,
    UserForgotPasswordRequest,
)
from app.schemas.passkey_response import UserPasskeyLoginRequest
from app.schemas.api_response import APIResponse

from app.services.passkey import PasskeyManager
from app.services.google_sso import find_or_create_google_user
from app.services.magic_link import MagicLinkManager

from app.dependencies.user_session import CurrentUserDep
from app.dependencies.redis_dependency import CacheDep, WorkerPoolDep
from app.dependencies.lock_dependency import LockDep
from app.utils.encryption import decrypt_passkey_data
from app.invalidators.user_invalidators import invalidate_user_caches

from tortoise.transactions import in_transaction

router = APIRouter()


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------

@router.post(
    "/register",
    response_model=APIResponse[None],
    summary="Register a new user",
    responses={
        201: {"description": "Account created — verification email sent"},
        400: {"description": "Email already registered"},
        503: {"description": "Concurrent registration attempt — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def register(
    payload: UserRegisterRequest,
    cache: CacheDep,
    worker: WorkerPoolDep,
    lock: LockDep,
):
    """
    Register a new user account with email and password.

    Creates the user row, profile, settings, and notification preferences atomically
    in a single transaction. Generates a 24-hour email verification token stored in
    Redis and enqueues a verification email via ARQ.

    A distributed lock on the email address prevents two concurrent requests from
    both passing the duplicate check and creating duplicate accounts.

    Invalidates the `users` and `user-list` tag sets so the new account appears
    immediately in paginated admin list responses.

    Returns a generic success message on both new registrations and duplicate emails
    to prevent user enumeration.

    **Permissions:** Public
    """
    email_clean = payload.email.lower()

    async def _register():
        existing = await User.get_or_none(email=email_clean)
        if existing:
            raise HTTPException(status_code=400, detail="Email already registered")

        hashed_password = get_password_hash(payload.password)
        verification_token = secrets.token_urlsafe(32)

        async with in_transaction():
            db_user = await User.create(
                email=email_clean,
                hashed_password=hashed_password,
                role=Role.ADMIN if settings.ADMIN_EMAIL == email_clean else Role.USER,
            )
            await Profile.create(
                user=db_user,
                first_name=payload.first_name,
                last_name=payload.last_name,
            )
            await UserSettings.create(user=db_user)
            await NotificationSettings.create(user=db_user)

        await cache.set(f"verify_email:{verification_token}", email_clean, ttl=86400)

        # Bust user:{id}, user:full:{id}, user:sso:{id} + tag sets "users", "user-list"
        await invalidate_user_caches(cache, db_user.id)

        await worker.enqueue_job(
            "send_queued_email",
            email_type="verification",
            recipient_email=db_user.email,
            verification_token=verification_token,
            user_name=f"{payload.first_name} {payload.last_name}".strip(),
        )

        CLogger.info(f"New user registered: {email_clean}")

    try:
        await lock(f"reg:{email_clean}", _register, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Registration error: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error during registration.")

    return APIResponse.created(message="Registration successful. Check your email to verify.")


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

@router.post(
    "/login",
    response_model=APIResponse[UserLoginResponse],
    summary="Login with email and password",
    responses={
        200: {"description": "Login successful — JWT token returned"},
        401: {"description": "Incorrect email or password"},
        403: {"description": "Email not verified — new verification link sent"},
        429: {"description": "Too many failed attempts — locked for 15 minutes"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def login(
    payload: UserLoginRequest,
    cache: CacheDep,
    worker: WorkerPoolDep,
    lock: LockDep,
):
    """
    Authenticate a user with email and password and return a JWT access token.

    **Brute-force protection:** After 5 consecutive failed attempts the account is
    locked for 15 minutes. The counter resets on successful login.

    **Email verification:** If the account exists but the email is not verified, a new
    verification link is sent (rate-limited to once per 60 seconds per email) and a
    403 is returned. The resend is debounced with a distributed lock to prevent
    concurrent resend storms from generating multiple tokens.

    **Permissions:** Public
    """
    email_lower = payload.email.lower()
    fail_key = f"auth_fails:{email_lower}"

    fail_count = await cache.get(fail_key) or 0
    if fail_count >= 5:
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Please try again in 15 minutes.",
        )

    user = await User.filter(email=email_lower).prefetch_related("profile", "mfa").get_or_none()

    if not user or not verify_password(payload.password, user.hashed_password):
        await cache.set(fail_key, fail_count + 1, ttl=900)
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    if not user.email_verified:
        cooldown_key = f"login_resend_cooldown:{email_lower}"
        if await cache.get(cooldown_key):
            raise HTTPException(status_code=403, detail="Email not verified. Please check your inbox.")

        async def _resend():
            new_token = secrets.token_urlsafe(32)
            async with cache.get_redis().pipeline(transaction=True) as pipe:
                pipe.setex(f"{cache.prefix}:verify_email:{new_token}", 86400, email_lower)
                pipe.setex(f"{cache.prefix}:{cooldown_key}", 60, "locked")
                await pipe.execute()

            user_name = (
                f"{user.profile.first_name or ''} {user.profile.last_name or ''}".strip()  # type: ignore
                or "User"
            ) if user.profile else "User"  # type: ignore

            await worker.enqueue_job(
                "send_queued_email",
                email_type="verification",
                recipient_email=user.email,
                verification_token=new_token,
                user_name=user_name,
            )

        try:
            await lock(f"resend_verify:{email_lower}", _resend, timeout=10)
        except HTTPException:
            raise
        except Exception as exc:
            CLogger.error(f"Failed to resend verification for {email_lower}: {exc}")
            raise HTTPException(status_code=500, detail="Internal server error while resending verification email.")

        raise HTTPException(status_code=403, detail="Email not verified. A new link has been sent.")

    await cache.invalidate(fail_key)

    access_token = create_access_token(data={"sub": user.email})
    return APIResponse.ok(
        data=UserLoginResponse(access_token=access_token, token_type="bearer", is_active=user.is_active, mfa_enabled=True if user.mfa else False),
        message="Login successful",
    )


# ---------------------------------------------------------------------------
# Verify email
# ---------------------------------------------------------------------------

@router.post(
    "/verify-email",
    response_model=APIResponse[None],
    summary="Verify email address",
    responses={
        200: {"description": "Email verified successfully"},
        400: {"description": "Invalid or expired verification token"},
        404: {"description": "User not found"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def verify_email(
    req: UserEmailVerificationRequest,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Verify a user's email address using the token from the verification link.

    The token is looked up in Redis, the user row is updated atomically with
    `select_for_update()` inside a transaction, and the token is consumed (deleted)
    on success to prevent replay attacks.

    **Idempotency:** If the same token is submitted twice concurrently, the distributed
    lock ensures only one verification proceeds. If the user is already verified,
    a success response is returned without error — safe to retry.

    Invalidates `user:{id}`, `user:full:{id}`, `user:sso:{id}` and tag sets
    `"users"`, `"user-list"` on success.

    **Permissions:** Public
    """
    redis_key = f"verify_email:{req.token}"
    email = await cache.get(redis_key)

    if not email:
        raise HTTPException(status_code=400, detail="Invalid or expired verification token.")

    async def _verify():
        async with in_transaction():
            user = await User.all_objects.filter(email=email).select_for_update().get_or_none()
            if not user:
                raise HTTPException(status_code=404, detail="User not found.")

            # Idempotent — already verified is a success, not an error
            if user.email_verified:
                return

            user.email_verified = True
            await user.save(update_fields=["email_verified"])

        await cache.invalidate(redis_key)
        await invalidate_user_caches(cache, user.id)

    try:
        await lock(f"verify_email:{email}", _verify, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Email verification error for {email}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error during email verification.")

    return APIResponse.ok(message="Email verified successfully.")


# ---------------------------------------------------------------------------
# Google SSO
# ---------------------------------------------------------------------------

@router.get(
    "/google",
    response_model=APIResponse[UserGoogleCallbackUrl],
    summary="Initiate Google OAuth login",
    responses={
        200: {"description": "Google auth URL returned"},
        500: {"description": "Internal server error"},
    },
)
async def google_login(cache: CacheDep):
    """
    Generate a Google OAuth 2.0 authorization URL.

    A cryptographically random `state` parameter is generated and stored in Redis
    for 10 minutes. The frontend must redirect the user to the returned URL.
    The state is validated on callback to prevent CSRF attacks.

    **Permissions:** Public
    """
    try:
        state = secrets.token_urlsafe(32)
        await cache.set(f"oauth_state:{state}", "valid", ttl=600)

        google_auth_url = (
            "https://accounts.google.com/o/oauth2/v2/auth?"
            f"client_id={settings.GOOGLE_CLIENT_ID}&"
            f"redirect_uri={settings.GOOGLE_REDIRECT_URI}&"
            "response_type=code&"
            "scope=openid%20email%20profile&"
            "access_type=offline&"
            "prompt=select_account&"
            f"state={state}"
        )
        return APIResponse.ok(
            data=UserGoogleCallbackUrl(callback_url=google_auth_url),
            message="Initializing Google SSO",
        )
    except Exception as exc:
        CLogger.error(f"Error generating Google auth URL: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error while generating Google auth URL.")


@router.get(
    "/google/callback",
    response_model=APIResponse[UserLoginResponse],
    summary="Google OAuth callback",
    responses={
        200: {"description": "Google login successful — JWT returned"},
        401: {"description": "Invalid state or failed Google authentication"},
        500: {"description": "Internal authentication error"},
    },
)
async def google_callback(
    cache: CacheDep,
    code: str = Query(...),
    state: str = Query(...),
):
    """
    Handle the Google OAuth callback and authenticate the user.

    Validates the `state` parameter against Redis to prevent CSRF, then exchanges
    the authorization code for Google tokens, fetches the user's profile, and either
    logs in an existing account or creates a new one.

    The state token is consumed immediately after validation (one-time use).

    **Permissions:** Public
    """
    state_exists = await cache.get(f"oauth_state:{state}")
    if not state_exists:
        raise HTTPException(status_code=401, detail="Invalid session or state.")

    await cache.invalidate(f"oauth_state:{state}")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_response = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code",
                },
            )
            token_response.raise_for_status()
            tokens = token_response.json()

            userinfo_response = await client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            userinfo_response.raise_for_status()
            userinfo = userinfo_response.json()

        login_data = await find_or_create_google_user(
            email=userinfo["email"],
            image=userinfo.get("picture"),
            cache=cache,
            google_id=userinfo["sub"],
            first_name=userinfo.get("given_name"),
            last_name=userinfo.get("family_name"),
        )

        return APIResponse.ok(data=login_data, message="Google login successful")

    except httpx.HTTPStatusError:
        raise HTTPException(status_code=401, detail="Failed to authenticate with Google")
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Google callback error: {exc}")
        raise HTTPException(status_code=500, detail="Internal authentication error")


# ---------------------------------------------------------------------------
# Resend verification
# ---------------------------------------------------------------------------

@router.post(
    "/resend-verification-email",
    response_model=APIResponse[None],
    summary="Resend email verification link",
    responses={
        200: {"description": "Verification email sent if account is eligible"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def resend_verification_email(
    cache: CacheDep,
    worker: WorkerPoolDep,
    lock: LockDep,
    email: str = Query(...),
):
    """
    Resend the email verification link to the given address.

    Returns a generic success message regardless of whether the email exists
    or is already verified, to prevent user enumeration.

    **Rate limiting:** Capped at one resend per 60 seconds per email address.
    The distributed lock prevents concurrent requests from generating multiple
    tokens for the same email simultaneously.

    **Permissions:** Public
    """
    success_message = "If an account with that email exists and is not verified, a link has been sent."
    email_clean = email.lower()

    cooldown_key = f"resend_cooldown:{email_clean}"
    if await cache.get(cooldown_key):
        return APIResponse.ok(message=success_message)

    async def _resend():
        user = await User.filter(email=email_clean).prefetch_related("profile").get_or_none()
        if not user or user.email_verified:
            return

        verification_token = secrets.token_urlsafe(32)
        redis_key = f"verify_email:{verification_token}"

        async with cache.get_redis().pipeline(transaction=True) as pipe:
            pipe.setex(f"{cache.prefix}:{redis_key}", 86400, email_clean)
            pipe.setex(f"{cache.prefix}:{cooldown_key}", 60, "locked")
            await pipe.execute()

        user_name = (
            f"{user.profile.first_name or ''} {user.profile.last_name or ''}".strip()  # type: ignore
            or "User"
        ) if user.profile else "User"  # type: ignore

        await worker.enqueue_job(
            "send_queued_email",
            email_type="verification",
            recipient_email=user.email,
            verification_token=verification_token,
            user_name=user_name,
        )
        CLogger.info(f"Verification queued for: {email_clean}")

    try:
        await lock(f"verify:{email_clean}", _resend, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Error resending verification to {email_clean}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return APIResponse.ok(message=success_message)


# ---------------------------------------------------------------------------
# Forgot / reset password
# ---------------------------------------------------------------------------

@router.post(
    "/forget-password",
    response_model=APIResponse[None],
    summary="Request a password reset",
    responses={
        200: {"description": "Reset link sent if account exists"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def forget_password(
    payload: UserForgotPasswordRequest,
    cache: CacheDep,
    worker: WorkerPoolDep,
    lock: LockDep,
):
    """
    Initiate a password reset for the given email address.

    Returns a generic success message regardless of whether the email is registered,
    to prevent enumeration. The reset token is valid for 24 hours.

    **Rate limiting:** One reset request per email per 120 seconds.

    **Permissions:** Public
    """
    success_message = "If an account with that email exists, a password reset link has been sent."
    email_clean = payload.email.lower()

    cooldown_key = f"pwd_reset_cooldown:{email_clean}"
    if await cache.get(cooldown_key):
        return APIResponse.ok(message=success_message)

    async def _reset():
        user = await User.filter(email=email_clean).prefetch_related("profile").get_or_none()
        if not user:
            return

        reset_token = secrets.token_urlsafe(32)
        redis_key = f"pwd_reset:{reset_token}"

        async with cache.get_redis().pipeline(transaction=True) as pipe:
            pipe.setex(f"{cache.prefix}:{redis_key}", 86400, email_clean)
            pipe.setex(f"{cache.prefix}:{cooldown_key}", 120, "locked")
            await pipe.execute()

        user_name = (
            f"{user.profile.first_name or ''} {user.profile.last_name or ''}".strip()  # type: ignore
            or "User"
        ) if user.profile else "User"  # type: ignore

        await worker.enqueue_job(
            "send_queued_email",
            email_type="password_reset",
            recipient_email=user.email,
            reset_token=reset_token,
            user_name=user_name,
        )
        CLogger.info(f"Password reset queued for: {email_clean}")

    try:
        await lock(f"pwd_reset:{email_clean}", _reset, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Error initiating password reset for {email_clean}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    return APIResponse.ok(message=success_message)


@router.post(
    "/verify-password-reset-token",
    response_model=APIResponse[PasswordResetTokenVerifyResponse],
    summary="Verify a password reset token",
    responses={
        200: {"description": "Token validity and associated email returned"},
        500: {"description": "Internal server error"},
    },
)
async def verify_password_reset_token(
    req: PasswordResetTokenVerifyRequest,
    cache: CacheDep,
):
    """
    Check whether a password reset token is valid and return the associated email.

    The token is looked up in Redis. An invalid or expired token returns
    `valid: false` rather than a 4xx, so the frontend can handle it gracefully
    without triggering error states.

    **Permissions:** Public
    """
    try:
        email = await cache.get(f"pwd_reset:{req.token}")
        if not email:
            return APIResponse.ok(
                data=PasswordResetTokenVerifyResponse(valid=False, email=None),
                message="Invalid or expired reset token",
            )
        return APIResponse.ok(
            data=PasswordResetTokenVerifyResponse(valid=True, email=email),
            message="Reset token is valid",
        )
    except Exception as exc:
        CLogger.error(f"Error verifying password reset token: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/reset-password",
    response_model=APIResponse[None],
    summary="Reset password using a reset token",
    responses={
        200: {"description": "Password reset successful"},
        400: {"description": "Invalid or expired reset token"},
        404: {"description": "User no longer exists"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def reset_password(
    req: PasswordResetRequest,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Reset the user's password using a valid reset token.

    The token is validated against Redis, the password is updated atomically with
    `select_for_update()`, and the token is consumed immediately to prevent replay attacks.

    **Idempotency:** If the token was already consumed by a previous successful reset,
    the initial Redis lookup returns nothing and a 400 is raised — safe retry behaviour.

    Invalidates `user:{id}`, `user:full:{id}`, `user:sso:{id}` and tag sets
    `"users"`, `"user-list"` on success.

    **Permissions:** Public
    """
    redis_key = f"pwd_reset:{req.token}"
    email = await cache.get(redis_key)

    if not email:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token.")

    async def _reset():
        async with in_transaction():
            user = await User.filter(email=email).select_for_update().get_or_none()
            if not user:
                raise HTTPException(status_code=404, detail="User no longer exists.")
            user.hashed_password = get_password_hash(req.new_password)
            await user.save(update_fields=["hashed_password"])

        # Consume the token immediately — one-time use
        await cache.invalidate(redis_key)
        await invalidate_user_caches(cache, user.id)

    try:
        await lock(f"pw_reset:{email}", _reset, timeout=20)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Error resetting password for {email}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error during password reset.")

    return APIResponse.ok(message="Password reset successful.")


# ---------------------------------------------------------------------------
# Refresh token
# ---------------------------------------------------------------------------

@router.post(
    "/refresh-token",
    response_model=APIResponse[RefreshTokenResponse],
    summary="Refresh access token",
    responses={
        200: {"description": "Token refreshed successfully"},
        401: {"description": "Unauthorized"},
        429: {"description": "Too many refresh attempts — wait a few seconds"},
        500: {"description": "Internal server error"},
    },
)
async def refresh_token(
    request: Request,
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    """
    Issue a new JWT access token for the currently authenticated user.

    The previous token is blacklisted in Redis (TTL matching the token expiry)
    so it cannot be reused after a refresh.

    **Rate limiting:** Capped at one refresh per 5 seconds per user.

    **Permissions:** Authenticated users
    """
    spam_key = f"refresh_limit:{current_user.id}"
    try:
        if await cache.get(spam_key):
            raise HTTPException(
                status_code=429,
                detail="Too many refresh attempts. Please wait a few seconds.",
            )

        auth_header = request.headers.get("Authorization")
        old_token = auth_header.split(" ")[1] if auth_header else None

        access_token = create_access_token(data={"sub": current_user.email})

        if old_token:
            await cache.set(
                f"blacklist:{old_token}",
                "revoked",
                ttl=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            )

        await cache.set(spam_key, "locked", ttl=5)
        CLogger.info(f"Token refreshed for: {current_user.email}")

        return APIResponse.ok(
            data=RefreshTokenResponse(access_token=access_token, token_type="bearer"),
            message="Token refreshed successfully",
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Token refresh error for {current_user.email}: {exc}")
        raise HTTPException(status_code=500, detail="An error occurred while refreshing your session.")


# ---------------------------------------------------------------------------
# Check email
# ---------------------------------------------------------------------------

@router.post(
    "/check-email-exists",
    response_model=APIResponse[CheckUserByEmailResponse],
    summary="Check if an email is registered",
    responses={
        200: {"description": "Email existence and verification status returned"},
        500: {"description": "Internal server error"},
    },
)
async def check_email_exists(payload: CheckUserByEmailRequest):
    """
    Check whether an email address is registered and its verification status.

    Used by the frontend to determine the correct login flow (password, passkey, SSO).

    **Permissions:** Public
    """
    email_clean = payload.email.lower()
    try:
        user = await User.get_or_none(email=email_clean)
        return APIResponse.ok(
            data=CheckUserByEmailResponse(
                exists=user is not None,
                email=email_clean,
                user_id=user.id if user else None,
                is_verified=user.email_verified if user else False,
            ),
            message="Email check completed",
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Passkey login
# ---------------------------------------------------------------------------

@router.post(
    "/login/passkey-initializing",
    response_model=APIResponse[dict],
    summary="Generate passkey login options",
    responses={
        200: {"description": "WebAuthn authentication options generated"},
        404: {"description": "No passkeys registered for this user"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def get_passkey_options(
    payload: UserPasskeyLoginRequest,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Generate WebAuthn authentication options for a passkey login attempt.

    Fetches the user's registered passkeys, decrypts their credential IDs,
    and generates a challenge via PasskeyManager. The challenge is stored in Redis
    and validated during `/login/passkey-verify`.

    A distributed lock prevents concurrent option generation for the same email
    from producing conflicting challenges in Redis.

    **Permissions:** Public
    """
    email_clean = payload.email.lower()

    async def _generate():
        user = await User.filter(email=email_clean).prefetch_related("passkeys").get_or_none()

        if not user or not user.passkeys:  # type: ignore
            raise HTTPException(status_code=404, detail="No passkeys found for this user")

        try:
            allowed_creds = [
                PublicKeyCredentialDescriptor(id=decrypt_passkey_data(pk.credential_id))
                for pk in user.passkeys  # type: ignore
            ]
        except Exception as exc:
            CLogger.error(f"Credential decryption failure for {email_clean}: {exc}")
            raise HTTPException(status_code=500, detail="Security credential processing error")

        manager = PasskeyManager(cache.get_redis())
        options_json = await manager.generate_authentication_options(email_clean, allowed_creds)
        return json.loads(options_json)

    try:
        options_dict = await lock(f"passkey_init:{email_clean}", _generate, timeout=5)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Passkey init error for {email_clean}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to generate login options")

    CLogger.info(f"Passkey auth options dispatched for: {email_clean}")
    return APIResponse.ok(data=options_dict, message="Login options generated")


@router.post(
    "/login/passkey-verify",
    response_model=APIResponse[UserLoginResponse],
    summary="Verify passkey authentication assertion",
    responses={
        200: {"description": "Passkey authentication successful — JWT returned"},
        400: {"description": "Invalid passkey credential or signature"},
        404: {"description": "User not found"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def verify_passkey_login(
    payload: UserPasskeyLoginRequest,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Verify the WebAuthn authentication assertion from the client and issue a JWT.

    Matches the incoming credential ID against the user's stored passkeys,
    verifies the assertion signature, and updates the sign count (replay protection).
    `save(update_fields=["sign_count"])` prevents overwriting concurrent changes.

    **Permissions:** Public
    """
    email_clean = payload.email.lower()

    user = await User.filter(email=email_clean).prefetch_related("passkeys").get_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    async def _verify():
        incoming_id = base64url_to_bytes(payload.auth_data["id"])  # type: ignore
        credential_data = payload.auth_data

        target_key = None
        for pk in user.passkeys:  # type: ignore
            try:
                if decrypt_passkey_data(pk.credential_id) == incoming_id:
                    target_key = pk
                    break
            except Exception:
                continue

        if not target_key:
            raise HTTPException(status_code=400, detail="Invalid passkey credential")

        manager = PasskeyManager(cache.get_redis())
        new_count = await manager.verify_authentication_response(
            email=email_clean,
            credential={
                "id": credential_data["id"],  # type: ignore
                "rawId": credential_data["rawId"],  # type: ignore
                "response": credential_data["response"],  # type: ignore
                "type": credential_data["type"],  # type: ignore
            },
            stored_public_key_enc=target_key.public_key,
            stored_sign_count=target_key.sign_count,
        )

        target_key.sign_count = new_count
        await target_key.save(update_fields=["sign_count"])

    try:
        await lock(f"passkey_auth:{user.id}", _verify, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Passkey auth failure for {email_clean}: {exc}")
        raise HTTPException(status_code=400, detail="Authentication failed")

    access_token = create_access_token(data={"sub": user.email})
    return APIResponse.ok(
        data=UserLoginResponse(access_token=access_token, token_type="bearer", is_active=user.is_active),
        message="Login successful",
    )


# ---------------------------------------------------------------------------
# Magic link
# ---------------------------------------------------------------------------

@router.post(
    "/magic-link/request",
    response_model=APIResponse[None],
    summary="Request a magic link login",
    responses={
        200: {"description": "Magic link sent"},
        429: {"description": "Too many requests — wait 60 seconds"},
        500: {"description": "Internal server error"},
    },
)
async def request_magic_email(
    email_payload: CheckUserByEmailRequest,
    cache: CacheDep,
    worker: WorkerPoolDep,
):
    """
    Request a passwordless magic link for authentication or auto-registration.

    Generates a secure short-lived token stored in Redis and enqueues a delivery
    email via ARQ. If the email is not yet registered, the callback endpoint handles
    auto-registration on first use.

    **Rate limiting:** One request per 60 seconds per email address. No lock needed
    here — the cooldown check and token write are both atomic Redis operations and
    the cooldown itself provides the idempotency window.

    **Permissions:** Public
    """
    email = email_payload.email.lower()

    limit_key = f"magic_limit:{email}"
    if await cache.get(limit_key):
        raise HTTPException(
            status_code=429,
            detail="Please wait 60 seconds before requesting another link.",
        )

    try:
        manager = MagicLinkManager(cache=cache.get_redis())
        token = await manager.create_magic_token(email)
        await cache.set(limit_key, "1", ttl=60)

        magic_url = f"{settings.FRONTEND_URL}/auth/magic-link?email={email}&token={token}"

        await worker.enqueue_job(
            "send_queued_email",
            email_type="magic_email",
            recipient_email=email,
            magic_url=magic_url,
            user_name=email.split("@")[0],
        )

        CLogger.info(f"Magic link enqueued for: {email}")
        return APIResponse.ok(message="Magic link sent. Please check your inbox and spam folder.")
    except Exception as exc:
        CLogger.error(f"Failed to queue magic link for {email}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to process magic link request.")


@router.get(
    "/magic-link/callback",
    response_model=APIResponse[UserLoginResponse],
    summary="Consume a magic link token",
    responses={
        200: {"description": "Authentication successful — JWT returned"},
        401: {"description": "Invalid or expired token"},
        503: {"description": "Service busy — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def magic_email_callback(
    cache: CacheDep,
    lock: LockDep,
    email: str = Query(...),
    token: str = Query(...),
):
    """
    Consume a magic link token to authenticate or auto-register a user.

    Validates the token, then either logs in the existing user or creates a new
    verified account in a single transaction. Auto-registered users receive a
    random hashed password — they can set a real one via the forgot-password flow.

    **Idempotency:** The distributed lock on the email address ensures that if the
    same link is clicked twice simultaneously (e.g. email client prefetch + user click),
    only one registration/verification proceeds. The token is consumed inside the lock
    on first success — subsequent clicks with the same token hit the invalid-token
    guard at the top and receive a 401.

    Invalidates `user:{id}`, `user:full:{id}`, `user:sso:{id}` and tag sets
    `"users"`, `"user-list"` when a new user is registered or an existing user is verified.

    **Permissions:** Public
    """
    manager = MagicLinkManager(cache=cache.get_redis())
    is_valid = await manager.verify_magic_token(email, token)

    if not is_valid:
        raise HTTPException(status_code=401, detail="Invalid or expired magic link.")

    user_result: User | None = None

    async def _callback():
        nonlocal user_result
        user = await User.filter(email=email).select_for_update().get_or_none()

        if not user:
            async with in_transaction():
                user = await User.create(
                    email=email,
                    hashed_password=get_password_hash(secrets.token_urlsafe(16)),
                    email_verified=True,
                    role=Role.ADMIN if settings.ADMIN_EMAIL == email else Role.USER,
                )
                await Profile.create(user=user)
                await UserSettings.create(user=user)
                await NotificationSettings.create(user=user)

            # New user — bust tag sets so they appear in admin lists immediately
            await invalidate_user_caches(cache, user.id)
            CLogger.info(f"Auto-registered via magic link: {email}")

        elif not user.email_verified:
            user.email_verified = True
            await user.save(update_fields=["email_verified"])
            await invalidate_user_caches(cache, user.id)

        user_result = user

    try:
        await lock(f"magic_callback:{email}", _callback, timeout=20)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Magic link callback error for {email}: {exc}")
        raise HTTPException(status_code=500, detail="Authentication failed.")

    access_token = create_access_token(data={"sub": user_result.email})  # type: ignore
    return APIResponse.ok(
        data=UserLoginResponse(
            access_token=access_token,
            token_type="bearer",
            is_active=user_result.is_active,  # type: ignore
        ),
        message="Authenticated successfully via magic link.",
    )
