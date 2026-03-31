"""
app/api/routers/users.py
"""
import json
from typing import Any, Dict, List
from uuid import UUID

from fastapi import APIRouter, Body, File, Form, HTTPException, Path, Request, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials
from tortoise.transactions import in_transaction
from webauthn.helpers.structs import (
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor as LibDescriptor,
    PublicKeyCredentialType,
)

from app.core.config import settings
from app.core.logging import CLogger

from app.dependencies.user_session import CurrentUserDep
from app.dependencies.redis_dependency import CacheDep, RedisDep, WorkerPoolDep
from app.dependencies.lock_dependency import LockDep
from app.security.jwt import security_scheme
from app.security.password_hashing import get_password_hash, verify_password
from app.utils.encryption import decrypt_message, decrypt_passkey_data
from app.worker.arq_worker import generate_signed_url

from app.models.account import Passkey, Profile, SSOAccount, User, UserMFA
from app.models.settings import NotificationSettings, UserSettings

from app.schemas.api_response import APIResponse
from app.schemas.auth_response import (
    AuthorizeWithPasswordRequest,
    SSOAccountRead,
    UserChangePasswordRequest,
    UserDetailedRead,
    UserMFABackupTokenRequest,
    UserMFAQrImageUrlResponse,
    UserRead,
    UserUpdateRequest,
    MFAVerifiedResponse,
)
from app.schemas.passkey_response import PasskeyRead
from app.schemas.settings_response import (
    NotificationSettingsRead,
    NotificationSettingsUpdate,
    UserSettingsUpdate,
)

from app.services.otp import OTP
from app.services.passkey import PasskeyManager
from app.services.temp_file_storage import storage_service
from app.invalidators.user_invalidators import invalidate_user_caches

from typing import Annotated
from fastapi import Depends

AuthCredentials = Annotated[HTTPAuthorizationCredentials, Depends(security_scheme)]

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sign_profile_image(data: dict) -> dict:
    """
    Replace the raw Cloudinary secure_url stored in the DB with a time-limited
    signed delivery URL. Called on any dict that may contain a nested profile
    with an image_public_id.

    Authenticated Cloudinary assets require a signed URL to deliver — the raw
    secure_url stored in the DB returns 401 without a valid signature.

    Only replaces the URL if image_public_id is present; falls back to the
    stored URL (e.g. the temp URL set while the worker is still processing).
    """
    profile = data.get("profile")
    if not profile:
        return data
    public_id = profile.get("image_public_id")
    if public_id:
        profile["image"] = generate_signed_url(public_id, expiry_seconds=3600)
    return data


# ---------------------------------------------------------------------------
# Step-up auth
# ---------------------------------------------------------------------------

@router.post(
    "/authorize/password",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Identity confirmed"},
        400: {"description": "Invalid password or OAuth-only account"},
        429: {"description": "Too many failed attempts"},
        500: {"description": "Internal server error"},
    },
)
async def authorize_password(
    payload: AuthorizeWithPasswordRequest,
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    fail_key = f"auth_fails:{current_user.id}"
    fail_count = await cache.get(fail_key) or 0

    if fail_count >= 5:
        CLogger.warning(f"Step-up lockout: user {current_user.id}")
        raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 15 minutes.")

    if not current_user.hashed_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account is linked to a social provider. Please authorise via social login.",
        )

    if not verify_password(payload.password, current_user.hashed_password):
        await cache.set(fail_key, fail_count + 1, ttl=900)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect password")

    return APIResponse.ok(message="Identity verified successfully.")


# ---------------------------------------------------------------------------
# Profile read
# ---------------------------------------------------------------------------

@router.get(
    "/me",
    response_model=APIResponse[UserRead],
    responses={
        200: {"description": "Profile retrieved successfully"},
        401: {"description": "Unauthorized"},
        500: {"description": "Failed to retrieve profile"},
    },
)
async def get_my_profile(
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    async def _fetch():
        return UserRead.model_validate(current_user).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"user:{current_user.id}",
            fetch_fn=_fetch,
            ttl=3600,
            tags=[f"user:{current_user.id}"],
        )
    except Exception as exc:
        CLogger.error(f"Failed to retrieve profile for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve profile data")

    return APIResponse.ok(data=data, message="Profile retrieved successfully")


@router.get(
    "/me/relationships",
    response_model=APIResponse[UserDetailedRead],
    responses={
        200: {"description": "Full account relationships retrieved"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Database error"},
    },
)
async def get_my_relationships(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    async def _fetch():
        user = await User.get(id=current_user.id).prefetch_related(
            "mfa", "profile", "settings", "notification_settings", "sso_accounts", "passkeys"
        )
        return UserDetailedRead.model_validate(user).model_dump(mode="json")

    try:
        data = await lock(
            f"user:full:fetch:{current_user.id}",
            lambda: cache.cache_data(
                key=f"user:full:{current_user.id}",
                fetch_fn=_fetch,
                ttl=1800,
                tags=[f"user:{current_user.id}"],
            ),
            timeout=10,
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Error fetching relationships for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Database error while fetching relationships")

    data = _sign_profile_image(data)
    return APIResponse.ok(data=data, message="Full account relationships retrieved successfully")


# ---------------------------------------------------------------------------
# Profile write
# ---------------------------------------------------------------------------

@router.patch(
    "/me",
    response_model=APIResponse[UserRead],
    responses={
        200: {"description": "Profile updated successfully"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Failed to update profile"},
    },
)
async def update_my_profile(
    payload: UserUpdateRequest,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Update profile text fields: first_name, last_name, bio.
    Profile photo updates are handled exclusively by PATCH /me/image.
    """
    update_data = payload.model_dump(exclude_unset=True)
    update_data.pop("image", None)

    if not update_data:
        return APIResponse.ok(
            data=UserRead.model_validate(current_user),
            message="No changes provided",
        )

    async def _update():
        async with in_transaction():
            profile, _ = await Profile.get_or_create(user=current_user)
            for key, value in update_data.items():
                setattr(profile, key, value)
            await profile.save()
            await current_user.fetch_related("profile")

    try:
        await lock(f"user:update:{current_user.id}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Failed to update profile for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="An error occurred while updating your profile")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(
        data=UserRead.model_validate(current_user),
        message="Profile updated successfully",
    )


@router.patch(
    "/me/image",
    response_model=APIResponse[UserDetailedRead],
    responses={
        200: {"description": "Profile image upload initiated — image will update shortly"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Processing failed"},
    },
)
async def update_profile_image(
    request: Request,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    file: UploadFile = File(...),
):
    """
    Upload a new profile photo.

    Flow:
    1. Validate the file is an image.
    2. Save a temp local copy and set its URL on the profile immediately so
       the frontend has something to display while Cloudinary processes.
    3. Enqueue `upload_to_cloudinary` — the worker uploads to Cloudinary under
       onna/avatars/ with type="authenticated", writes image (secure_url) and
       image_public_id (public_id) back to the Profile row, then deletes the
       local temp file.
    4. Return the user with the temp URL. The frontend should refetch
       /me/relationships after a short delay to get the final signed URL.
    """
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Invalid file type.")

    async def _update():
        local_path = storage_service.save_temporary(file)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )

        profile, _ = await Profile.get_or_create(user=current_user)
        profile.image = temp_url
        await profile.save(update_fields=["image"])

        await current_user.fetch_related(
            "profile", "settings", "mfa",
            "sso_accounts", "passkeys", "notification_settings",
        )

        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/avatars",
            model=Profile,
            lookup_field="user_id",
            lookup_value=current_user.id,
            image_field="image",
            public_id_field="image_public_id",
            # Invalidate cached data
            invalidate_keys=[
                f"user:{current_user.id}",
                f"user:full:{current_user.id}",
                f"user:sso:{current_user.id}",
            ],
            invalidate_tags=["users", "user-list"],
        )

    try:
        await lock(f"user:image:{current_user.id}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Profile image update failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed.")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(
        data=UserDetailedRead.model_validate(current_user),
        message="Image upload initiated. Your photo will update shortly.",
    )


# ---------------------------------------------------------------------------
# Password
# ---------------------------------------------------------------------------

@router.post(
    "/me/change-password",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Password changed successfully"},
        400: {"description": "Invalid old password or OAuth-only account"},
        429: {"description": "Too many failed attempts"},
        401: {"description": "Unauthorized"},
        500: {"description": "Failed to change password"},
    },
)
async def change_password(
    payload: UserChangePasswordRequest,
    current_user: CurrentUserDep,
    cache: CacheDep,
    auth: AuthCredentials,
):
    fail_key = f"pwd_change_fails:{current_user.id}"

    try:
        fail_count = await cache.get(fail_key) or 0
        if fail_count >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed attempts. Try again in 15 minutes.",
            )

        if not current_user.hashed_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account linked to social provider. Local password not set.",
            )

        if not verify_password(payload.old_password, current_user.hashed_password):
            await cache.set(fail_key, fail_count + 1, ttl=900)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect old password")

        async with in_transaction():
            current_user.hashed_password = get_password_hash(payload.new_password)
            await current_user.save(update_fields=["hashed_password"])
            await cache.invalidate(fail_key)

        if auth and auth.credentials:
            await cache.set(
                f"blacklist:{auth.credentials}",
                "revoked_by_pwd_change",
                ttl=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            )

        await invalidate_user_caches(cache, current_user.id)
        CLogger.info(f"Password changed and session revoked for user {current_user.id}")

        return APIResponse.ok(
            message="Password changed. Your current session has been revoked for security."
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Unexpected error during password change for {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="An error occurred while updating your password.")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@router.patch(
    "/me/settings",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Settings updated successfully"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Failed to update settings"},
    },
)
async def update_settings(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    payload: UserSettingsUpdate,
):
    update_data = payload.model_dump(exclude_unset=True)
    if not update_data:
        return APIResponse.ok(message="No changes provided")

    async def _update():
        async with in_transaction():
            settings_obj, _ = await UserSettings.get_or_create(user=current_user)
            for key, value in update_data.items():
                setattr(settings_obj, key, value)
            await settings_obj.save()

    try:
        await lock(f"user:settings:{current_user.id}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Settings update failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update settings")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(message="Settings updated")


@router.patch(
    "/me/update-notification",
    response_model=APIResponse[NotificationSettingsRead],
    responses={
        200: {"description": "Notification settings updated"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Internal update error"},
    },
)
async def update_notification_settings(
    payload: NotificationSettingsUpdate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    update_data = payload.model_dump(exclude_unset=True)
    updated: NotificationSettings | None = None

    async def _update():
        nonlocal updated
        settings_obj, _ = await NotificationSettings.get_or_create(user=current_user)
        for key, value in update_data.items():
            setattr(settings_obj, key, value)
        await settings_obj.save()
        updated = settings_obj

    try:
        await lock(f"user:notification:{current_user.id}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Notification settings update failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal update error")

    # Bust user:full:{id} so the next /me/relationships fetch reflects the new settings
    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(
        data=NotificationSettingsRead.model_validate(updated),
        message="Notifications updated",
    )


# ---------------------------------------------------------------------------
# MFA
# ---------------------------------------------------------------------------

@router.post(
    "/me/enable-mfa",
    response_model=APIResponse[UserMFAQrImageUrlResponse],
    responses={
        200: {"description": "MFA setup initiated"},
        400: {"description": "MFA already enabled"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Failed to initiate MFA setup"},
    },
)
async def enable_mfa(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    mfa_response: UserMFAQrImageUrlResponse | None = None

    async def _enable():
        nonlocal mfa_response
        async with in_transaction():
            mfa_record, _ = await UserMFA.get_or_create(user=current_user)

            if mfa_record.is_enabled:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="MFA is already enabled for this account.",
                )

            secret, otpauth = OTP.generate_secret(current_user.email)
            qr_url = OTP.generate_qr_code(otpauth)
            encrypted_backup_codes = OTP.generate_backup_codes()

            mfa_record.totp_secret = secret
            mfa_record.backup_codes = encrypted_backup_codes
            mfa_record.is_enabled = False
            await mfa_record.save()

            mfa_response = UserMFAQrImageUrlResponse(
                url=qr_url,
                secret=decrypt_message(secret),
                backup_codes=OTP.decrypt_backup_codes(encrypted_backup_codes),
            )

    try:
        await lock(f"user:mfa:enable:{current_user.id}", _enable, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"MFA setup failed for {current_user.email}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to initiate MFA setup.")

    await invalidate_user_caches(cache, current_user.id)
    CLogger.info(f"MFA setup initiated for user {current_user.email}")
    return APIResponse.ok(
        data=mfa_response,
        message="MFA setup initiated. Verify a code to complete activation.",
    )


@router.post(
    "/me/disable-mfa",
    response_model=APIResponse[None],
    responses={
        200: {"description": "MFA disabled successfully"},
        400: {"description": "MFA not enabled"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Failed to disable MFA"},
    },
)
async def disable_mfa(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    async def _disable():
        async with in_transaction():
            mfa_record = await UserMFA.all_objects.filter(user=current_user).get_or_none()

            if not mfa_record or not mfa_record.is_enabled:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="MFA is not enabled for this account.",
                )

            # Delete the record entirely so re-enabling creates a fresh one
            # without hitting the unique constraint on user
            await mfa_record.delete()

    try:
        await lock(f"user:mfa:disable:{current_user.id}", _disable, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"MFA disable failed for {current_user.email}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to disable MFA")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.no_content(message="MFA disabled successfully")


@router.post(
    "/me/verify-mfa",
    response_model=APIResponse[MFAVerifiedResponse],
    responses={
        200: {"description": "MFA verified successfully"},
        400: {"description": "Invalid token or backup code"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Verification failed"},
    },
)
async def verify_mfa(
    payload: UserMFABackupTokenRequest,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    from app.security.jwt import create_access_token

    async def _verify():
        mfa_record = await UserMFA.all_objects.filter(user=current_user).get_or_none()

        if not mfa_record or not mfa_record.totp_secret:
            raise HTTPException(status_code=400, detail="MFA setup not found.")

        is_valid, updated_backup_codes = OTP.verify_code(
            payload.token,
            mfa_record.totp_secret,
            mfa_record.backup_codes,
        )

        if not is_valid:
            raise HTTPException(status_code=400, detail="Invalid MFA token or backup code.")

        mfa_record.is_enabled = True
        if updated_backup_codes is not None:
            mfa_record.backup_codes = updated_backup_codes
        await mfa_record.save()

    try:
        await lock(f"user:mfa:verify:{current_user.id}", _verify, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"MFA verify failed for {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Verification process failed.")

    # Full invalidation — MFA status is part of UserDetailedRead and admin user lists
    await invalidate_user_caches(cache, current_user.id)
    
    access_token = create_access_token(data={"sub": current_user.email})
    return APIResponse.ok(message="MFA verified successfully", data=MFAVerifiedResponse(access_token=access_token, token_type="bearer"))


@router.post(
    "/me/regenerate-backup-codes",
    response_model=APIResponse[List[str]],
    responses={
        200: {"description": "Backup codes regenerated"},
        400: {"description": "MFA not enabled"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Failed to regenerate backup codes"},
    },
)
async def regenerate_backup_codes(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    new_codes: str | None = None

    async def _regenerate():
        nonlocal new_codes
        mfa_record = await UserMFA.filter(user=current_user).get_or_none()

        if not mfa_record or not mfa_record.is_enabled:
            raise HTTPException(status_code=400, detail="MFA is not enabled.")

        new_codes = OTP.generate_backup_codes()
        mfa_record.backup_codes = new_codes
        await mfa_record.save()

    try:
        await lock(f"user:mfa:backup:{current_user.id}", _regenerate, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Backup code regeneration failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to regenerate backup codes")

    return APIResponse.ok(
        data=OTP.decrypt_backup_codes(new_codes),  # type: ignore
        message="Backup codes regenerated",
    )


# ---------------------------------------------------------------------------
# SSO
# ---------------------------------------------------------------------------

@router.get(
    "/me/sso-accounts",
    response_model=APIResponse[List[SSOAccountRead]],
    responses={
        200: {"description": "SSO accounts retrieved"},
        401: {"description": "Unauthorized"},
        500: {"description": "Failed to retrieve SSO accounts"},
    },
)
async def get_sso_accounts(
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    async def _fetch():
        accounts = await current_user.sso_accounts.all()  # type: ignore
        return [SSOAccountRead.model_validate(a).model_dump(mode="json") for a in accounts]

    try:
        data = await cache.cache_data(
            key=f"user:sso:{current_user.id}",
            fetch_fn=_fetch,
            ttl=3600,
            tags=[f"user:{current_user.id}"],
        )
    except Exception as exc:
        CLogger.error(f"SSO accounts fetch failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve SSO accounts")

    return APIResponse.ok(data=data, message="SSO accounts retrieved successfully")


# ---------------------------------------------------------------------------
# Passkeys
# ---------------------------------------------------------------------------

@router.get(
    "/me/enable-passkey",
    response_model=APIResponse[Dict[str, Any]],
    responses={
        200: {"description": "Passkey registration options generated"},
        401: {"description": "Unauthorized"},
        500: {"description": "Internal server error"},
    },
)
async def enable_passkey(
    current_user: CurrentUserDep,
    redis: RedisDep,
):
    try:
        existing_keys = await current_user.passkeys.all()  # type: ignore
        exclude_credentials: List[LibDescriptor] = []

        for key in existing_keys:
            try:
                decrypted_id = decrypt_passkey_data(key.credential_id)
                transports = [AuthenticatorTransport(key.transport)] if key.transport else None
                exclude_credentials.append(
                    LibDescriptor(
                        id=decrypted_id,
                        type=PublicKeyCredentialType.PUBLIC_KEY,
                        transports=transports,
                    )
                )
            except Exception as exc:
                CLogger.error(f"Skipping corrupted passkey {key.id}: {exc}")

        manager = PasskeyManager(redis)
        options_json = await manager.generate_registration_options(
            user_id=str(current_user.id),
            email=current_user.email,
            name=await current_user.fullname(),
            existing_credentials=exclude_credentials,
        )
    except Exception as exc:
        CLogger.error(f"Passkey options generation failed for {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to generate passkey options.")

    return APIResponse.ok(
        data=json.loads(options_json),
        message="Passkey registration options generated successfully",
    )


@router.post(
    "/me/verify-passkey",
    response_model=APIResponse[PasskeyRead],
    responses={
        200: {"description": "Passkey registered successfully"},
        400: {"description": "Verification failed"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Internal server error"},
    },
)
async def verify_passkey(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    redis: RedisDep,
    credential_data: Dict[str, Any] = Body(...),
):
    new_passkey: Passkey | None = None
    import pprint

    async def _verify():
        nonlocal new_passkey
        manager = PasskeyManager(redis)
        resp = credential_data.get("response", {})
        

        pub_key, cred_id = await manager.verify_registration_response(
            email=current_user.email,
            credential={
                "id": credential_data.get("id"),
                "rawId": credential_data.get("rawId"),
                "response": credential_data.get("response"),
                "type": credential_data.get("type"),
                "authenticatorAttachment": credential_data.get("authenticatorAttachment"),
            },
        )

        transport = credential_data.get("response", {}).get("transports", [None])[0]
        new_passkey = await Passkey.create(
            user=current_user,
            device_name=credential_data.get("device_name", current_user.email),
            public_key=pub_key,
            credential_id=cred_id,
            sign_count=0,
            transport=transport,
        )

    try:
        await lock(f"user:passkey:verify:{current_user.id}", _verify, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Passkey verification failed for {current_user.id}: {exc}")
        raise HTTPException(status_code=400, detail="Passkey verification failed")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(
        data=PasskeyRead(
            id=new_passkey.id,  # type: ignore
            device_name=new_passkey.device_name,  # type: ignore
            sign_count=new_passkey.sign_count,  # type: ignore
        ),
        message="Passkey registered successfully",
    )


@router.patch(
    "/me/passkeys/{passkey_id}",
    response_model=APIResponse[PasskeyRead],
    responses={
        200: {"description": "Device name updated"},
        401: {"description": "Unauthorized"},
        404: {"description": "Passkey not found"},
        503: {"description": "Resource locked"},
        500: {"description": "Internal update error"},
    },
)
async def update_passkey_device_name(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    passkey_id: UUID = Path(..., description="Passkey UUID"),
    device_name: str = Body(..., embed=True),
):
    updated_passkey: Passkey | None = None

    async def _update():
        nonlocal updated_passkey
        passkey = await Passkey.get_or_none(id=passkey_id, user=current_user)
        if not passkey:
            raise HTTPException(status_code=404, detail="Passkey not found")
        passkey.device_name = device_name
        await passkey.save(update_fields=["device_name"])
        updated_passkey = passkey

    try:
        await lock(f"user:passkey:update:{passkey_id}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Passkey update failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal update error")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.ok(
        data=PasskeyRead(
            id=updated_passkey.id,  # type: ignore
            device_name=updated_passkey.device_name,  # type: ignore
            sign_count=updated_passkey.sign_count,  # type: ignore
        ),
        message="Device name updated",
    )


@router.delete(
    "/me/passkeys/{passkey_id}",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Passkey removed"},
        401: {"description": "Unauthorized"},
        404: {"description": "Passkey not found"},
        503: {"description": "Resource locked"},
        500: {"description": "Internal deletion error"},
    },
)
async def delete_passkey(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    passkey_id: UUID = Path(..., description="Passkey UUID"),
):
    async def _delete():
        passkey = await Passkey.get_or_none(id=passkey_id, user=current_user)
        if not passkey:
            raise HTTPException(status_code=404, detail="Passkey not found")
        await passkey.delete()

    try:
        await lock(f"user:passkey:delete:{passkey_id}", _delete, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Passkey delete failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal deletion error")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.no_content(message="Passkey removed successfully")


# ---------------------------------------------------------------------------
# Account deletion
# ---------------------------------------------------------------------------

@router.delete(
    "/me",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Account permanently deleted"},
        401: {"description": "Unauthorized"},
        503: {"description": "Resource locked"},
        500: {"description": "Internal deletion error"},
    },
)
async def delete_my_account(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    try:
        await lock(f"user:delete:{current_user.id}", current_user.delete, timeout=30)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Account deletion failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal deletion error")

    await invalidate_user_caches(cache, current_user.id)
    return APIResponse.no_content(message="Account permanently deleted")
