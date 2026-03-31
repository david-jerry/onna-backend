# --- Passkey Registration Options Models ---

from typing import Any, Dict, List, Optional
from uuid import UUID
from app.enums.passkey import AttestationPreference

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Passkey — WebAuthn component types
# ---------------------------------------------------------------------------

class PasskeyRead(BaseModel):
    """
    Safe read schema for a registered passkey.
    credential_id and public_key are binary fields on the model — never
    expose raw bytes to the client. Only metadata is returned here.
    """
    id: UUID
    device_name: Optional[str] = None
    transport: Optional[str] = None
    sign_count: int

    model_config = ConfigDict(from_attributes=True)


class PublicKeyCredentialRpEntity(BaseModel):
    """Relying Party entity — identifies your app to the authenticator."""
    name: str
    id: str  # RP ID, typically your domain e.g. "example.com"


class PublicKeyCredentialUserEntity(BaseModel):
    """
    User entity passed to navigator.credentials.create().
    id must be a base64url-encoded user handle (not the email).
    """
    id: str           # base64url-encoded opaque user handle
    name: str         # typically email
    displayName: str  # human-readable, e.g. full name


class PublicKeyCredentialParameters(BaseModel):
    """Cryptographic algorithm the RP is willing to accept."""
    type: str = "public-key"
    alg: int  # COSE algorithm ID, e.g. -7 (ES256), -257 (RS256)


class PublicKeyCredentialDescriptor(BaseModel):
    """
    References an already-registered credential.
    Used in excludeCredentials (registration) and allowCredentials (login).
    """
    type: str = "public-key"
    id: str                              # base64url-encoded credential ID
    transports: Optional[List[str]] = None  # e.g. ["usb", "nfc", "ble", "internal"]


class AuthenticatorSelectionCriteria(BaseModel):
    """Constraints on which authenticator may be used during registration."""
    authenticatorAttachment: Optional[str] = None    # "platform" | "cross-platform"
    requireResidentKey: Optional[bool] = None
    residentKey: Optional[str] = None                # "required" | "preferred" | "discouraged"
    userVerification: Optional[str] = "preferred"    # "required" | "preferred" | "discouraged"


class PasskeyRegistrationOptionsResponse(BaseModel):
    """
    Returned by POST /register/passkey-options.
    This is the PublicKeyCredentialCreationOptions object passed directly
    to navigator.credentials.create() on the frontend.
    """
    rp: PublicKeyCredentialRpEntity
    user: PublicKeyCredentialUserEntity
    challenge: str                       # base64url-encoded random challenge
    pubKeyCredParams: List[PublicKeyCredentialParameters]
    timeout: Optional[int] = 60_000     # milliseconds
    excludeCredentials: List[PublicKeyCredentialDescriptor] = Field(default_factory=list)
    authenticatorSelection: Optional[AuthenticatorSelectionCriteria] = None
    attestation: AttestationPreference = AttestationPreference.NONE

    model_config = ConfigDict(from_attributes=True)


class UserPasskeyLoginRequest(BaseModel):
    """
    Sent by the frontend to POST /login/passkey-initialize.
    email identifies which credentials to look up;
    auth_data carries the assertion response from the authenticator.
    """
    email: str
    auth_data: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Base64url-encoded authentication assertion from the authenticator",
    )

