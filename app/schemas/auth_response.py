"""
app/schemas/user.py

Pydantic schemas for User, Profile, Passkey, MFA, SSO, and Auth flows.
All Read schemas use ConfigDict(from_attributes=True) for Tortoise ORM compatibility.
"""
from datetime import datetime
from typing import Any, Dict, List, Optional, TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.enums.auth import Role

from app.schemas.passkey_response import PasskeyRead
from app.schemas.settings_response import NotificationSettingsRead, UserSettingsRead


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

class ProfileRead(BaseModel):
    id: UUID
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    bio: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# MFA
# ---------------------------------------------------------------------------

class UserMFARead(BaseModel):
    """
    Exposes only safe MFA fields — never expose totp_secret or backup_codes
    in a read schema.
    """
    id: UUID
    is_enabled: bool

    model_config = ConfigDict(from_attributes=True)


class UserMFAQrImageUrlResponse(BaseModel):
    """
    Returned after MFA setup to give the frontend everything it needs:
    - url: encrypted otpauth:// URL for QR code rendering
    - secret: decrypted TOTP secret for manual entry
    - backup_codes: plaintext codes shown once, then never again
    """
    url: Optional[str|bytes] = None
    secret: Optional[str] = None
    backup_codes: Optional[List[str]] = None


class UserMFABackupTokenRequest(BaseModel):
    token: str


# ---------------------------------------------------------------------------
# SSO
# ---------------------------------------------------------------------------

class SSOAccountRead(BaseModel):
    id: UUID
    provider: str

    model_config = ConfigDict(from_attributes=True)



# ---------------------------------------------------------------------------
# User — base and read models
# ---------------------------------------------------------------------------

class UserBase(BaseModel):
    email: str
    role: Role = Role.USER


class UserRead(UserBase):
    id: UUID
    is_active: bool
    email_verified: bool
    joined: datetime

    model_config = ConfigDict(from_attributes=True)


class UserDetailedRead(UserRead):
    """
    Full user snapshot — used for profile pages and post-login sync.
    All relations are optional; they will be None if not prefetched.
    Use User.objects.get_full(user_id) to load everything in one shot.
    """
    profile: Optional[ProfileRead] = None
    mfa: Optional[UserMFARead] = None
    sso_accounts: List[SSOAccountRead] = Field(default_factory=list)
    passkeys: List[PasskeyRead] = Field(default_factory=list)
    settings: Optional[UserSettingsRead] = None
    notification_settings: Optional[NotificationSettingsRead] = None

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Role
# ---------------------------------------------------------------------------

class UserRoleRequest(BaseModel):
    role: Role = Role.USER

    @field_validator("role", mode="before")
    @classmethod
    def normalize_role(cls, v: Any) -> Role:
        if isinstance(v, str):
            upper = v.strip().upper()
            if upper in Role.__members__:
                return Role[upper]
            raise ValueError(
                f"Invalid role: '{v}'. Must be one of: {', '.join(Role.__members__)}"
            )
        return v


# ---------------------------------------------------------------------------
# Auth request / response schemas
# ---------------------------------------------------------------------------

class UserLoginRequest(BaseModel):
    email: str
    password: str


class UserRegisterRequest(BaseModel):
    email: str
    password: str = Field(..., min_length=8, max_length=100)
    first_name: str
    last_name: str


class AuthorizeWithPasswordRequest(BaseModel):
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    is_active: bool
    mfa_enabled: bool = False
    
class MFAVerifiedResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class RefreshTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class CheckUserByEmailRequest(BaseModel):
    email: str


class CheckUserByEmailResponse(BaseModel):
    exists: bool
    email: str
    user_id: Optional[UUID] = None
    is_verified: Optional[bool] = None


class UserUpdateRequest(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    bio: Optional[str] = None


class UserChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=8, max_length=100)


class UserForgotPasswordRequest(BaseModel):
    email: str


class UserEmailVerificationRequest(BaseModel):
    token: str


class UserGoogleCallbackUrl(BaseModel):
    callback_url: str


class PasswordResetTokenVerifyRequest(BaseModel):
    token: str


class PasswordResetTokenVerifyResponse(BaseModel):
    valid: bool
    email: Optional[str] = None


class PasswordResetRequest(BaseModel):
    token: str
    new_password: str = Field(..., min_length=8, max_length=100)
