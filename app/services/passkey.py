import pprint
from typing import Any, Dict, List
import redis.asyncio as redis
from requests.compat import urlparse
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement
)
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
)
from webauthn import (
    options_to_json,
    generate_registration_options,
    verify_registration_response,
    generate_authentication_options,
    verify_authentication_response
)

from app.core.config import settings
from app.core.logging import CLogger
from app.utils.encryption import decrypt_passkey_data, encrypt_passkey_data

class PasskeyManager:
    def __init__(self, cache: redis.Redis):
        # ── Cast all settings values to plain Python str ──────────────────
        # Pydantic v2 AnyHttpUrl is NOT a str subclass. py_webauthn calls
        # str methods (.index, .encode, .decode, .startswith) directly on
        # these values, which raises AttributeError when given an AnyHttpUrl.
        # str() forces Pydantic v2 to serialise them to a plain string.
        frontend_url = str(settings.FRONTEND_URL) if settings.FRONTEND_URL else "http://localhost:3000"

        # Strip trailing slash so origin comparisons are exact
        # e.g. "http://localhost:3000/" → "http://localhost:3000"
        self.origin   = frontend_url.rstrip("/")

        # urlparse needs a real str — AnyHttpUrl fails here too
        parsed        = urlparse(self.origin)
        self.rp_id    = parsed.hostname or "localhost"         # plain str, e.g. "localhost"
        self.rp_name  = str(settings.PROJECT_NAME)
        self.cache    = cache

        CLogger.info(f"PasskeyManager initialized — rp_id: {self.rp_id}, origin: {self.origin}")

    async def generate_registration_options(self, user_id: str, email: str, name: str, existing_credentials: List[PublicKeyCredentialDescriptor] | None = None):
        options = generate_registration_options(
            rp_id=self.rp_id,
            rp_name=self.rp_name,
            user_id=user_id.encode(),
            user_name=email,
            user_display_name=name,
            timeout=60000,
            authenticator_selection=AuthenticatorSelectionCriteria(
                user_verification=UserVerificationRequirement.PREFERRED,
                resident_key=ResidentKeyRequirement.PREFERRED,
                require_resident_key=False
            ),
            exclude_credentials=existing_credentials,
            attestation=AttestationConveyancePreference.NONE,
        )

        CLogger.debug(f"Registration options generated. Challenge: {options.challenge.hex()}")

        # Store challenge in Redis for 5 minutes
        await self.cache.setex(f"registration_challenge:{email}", 300, options.challenge)
        CLogger.info(f"Registration challenge cached for user: {email}")

        return options_to_json(options)

    async def verify_registration_response(self, email: str, credential: Dict[str, Any]):
        try:
            # 1. Handle Challenge
            challenge = await self.cache.get(f"registration_challenge:{email}")
            if not challenge:
                CLogger.error(f"Registration failed: Challenge not found for {email}")
                raise ValueError("Registration challenge expired or not found")

            challenge_bytes = challenge if isinstance(challenge, bytes) else challenge.encode('utf-8')

            CLogger.debug(f"Verifying registration response for {email}...")
            # Using pprint for well-formatted CLI reading as requested
            CLogger.debug(f"Credential Payload:\n{pprint.pformat(credential)}")

            # 3. Verify
            verification = verify_registration_response(
                credential=credential,
                expected_challenge=challenge_bytes,
                expected_origin=self.origin, # type: ignore
                expected_rp_id=self.rp_id,
                require_user_verification=False,
            )

            CLogger.info(f"Passkey registration verified successfully for {email}")

            return (
                encrypt_passkey_data(verification.credential_public_key),
                encrypt_passkey_data(verification.credential_id)
            )
        except Exception as e:
            CLogger.error(f"Registration Verification Failed for {email}: {str(e)}")
            raise ValueError(f"Registration verification failed: {str(e)}")

    async def generate_authentication_options(self, email: str, allow_credentials: list[PublicKeyCredentialDescriptor]):
        options = generate_authentication_options(
            rp_id=self.rp_id,
            allow_credentials=allow_credentials,
            user_verification=UserVerificationRequirement.PREFERRED,
            timeout=60000,
        )

        CLogger.debug(f"Auth options generated. Challenge: {options.challenge.hex()}")
        await self.cache.setex(f"auth_challenge:{email}", 300, options.challenge)
        CLogger.info(f"Authentication challenge cached for user: {email}")

        return options_to_json(options)

    async def verify_authentication_response(
        self,
        email: str,
        credential: Dict[str, Any],
        stored_public_key_enc: str|bytes,
        stored_sign_count: int
    ):
        try:
            challenge = await self.cache.get(f"auth_challenge:{email}")
            if not challenge:
                CLogger.error(f"Auth failed: Challenge not found for {email}")
                raise ValueError("Authentication challenge expired")

            CLogger.debug(f"Verifying auth response for {email}...")

            verification = verify_authentication_response(
                credential=credential,
                expected_challenge=challenge,
                expected_origin=self.origin, # type: ignore
                expected_rp_id=self.rp_id,
                credential_public_key=decrypt_passkey_data(stored_public_key_enc), # type: ignore
                credential_current_sign_count=stored_sign_count,
            )

            CLogger.info(f"Passkey authentication verified for {email}. New sign count: {verification.new_sign_count}")
            return verification.new_sign_count

        except InvalidAuthenticationResponse as e:
            CLogger.error(f"Auth Verification Error for {email}: {str(e)}")
            raise ValueError(f"Authentication verification failed: {str(e)}")
        except Exception as e:
            CLogger.error(f"Unexpected error during auth verification: {str(e)}")
            raise ValueError(f"Unexpected error during auth verification: {str(e)}")
