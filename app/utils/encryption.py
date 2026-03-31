"""
Encryption/Decryption utility for sensitive data.

Uses AES-256-GCM (Galois/Counter Mode) via the cryptography library.

Why AES-GCM over Fernet:
  - Fernet uses AES-128-CBC + HMAC-SHA256 (two-pass: encrypt then MAC)
  - AES-GCM is an AEAD cipher — it provides both confidentiality AND
    integrity/authenticity in a single pass, with no separate MAC step
  - AES-256 (32-byte key) vs Fernet's AES-128 (16-byte key)
  - GCM produces a 16-byte authentication tag; any tampering with the
    ciphertext or nonce causes decryption to raise InvalidTag immediately
  - Each encryption call generates a fresh random 12-byte nonce (IV),
    so encrypting the same plaintext twice yields different ciphertexts

Storage layout (all operations produce/consume this format):
  +----------+------------------+------------+
  | nonce    | ciphertext       | auth tag   |
  | 12 bytes | variable length  | 16 bytes   |
  +----------+------------------+------------+

  For text fields  → base64-encode the above, store as a UTF-8 string
  For binary fields → store the raw bytes directly (no base64 wrapper)
"""

import base64
import os
from hashlib import sha256

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from loguru import logger

from app.core.config import settings


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NONCE_SIZE = 12   # 96-bit nonce — NIST recommended for AES-GCM
TAG_SIZE   = 16   # 128-bit authentication tag (GCM default, non-negotiable)


# ---------------------------------------------------------------------------
# Core manager
# ---------------------------------------------------------------------------

class EncryptionManager:
    """
    Manages AES-256-GCM encryption and decryption of sensitive data.

    Thread-safe: AESGCM instances are stateless after construction.
    A new random nonce is generated on every encrypt call, so the same
    key can safely encrypt many different values.
    """

    def __init__(self) -> None:
        if not getattr(settings, "SECRET_KEY", None):
            raise ValueError("SECRET_KEY must be configured in settings.")

        self._key: bytes = self._derive_key(settings.SECRET_KEY)
        self._aesgcm = AESGCM(self._key)

    # ------------------------------------------------------------------
    # Key derivation
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_key(secret: str) -> bytes:
        """
        Derive a 32-byte (256-bit) key from the application secret.

        SHA-256 is used here for consistency with the previous Fernet
        implementation. For new deployments, consider replacing this
        with HKDF or PBKDF2 for stronger key derivation.
        """
        return sha256(secret.encode("utf-8")).digest()  # exactly 32 bytes

    # ------------------------------------------------------------------
    # Low-level AES-GCM primitives (raw bytes in, raw bytes out)
    # ------------------------------------------------------------------

    def _encrypt_raw(self, data: bytes) -> bytes:
        """
        Encrypt raw bytes.

        Returns: nonce (12 B) + ciphertext + auth_tag (16 B)
        The nonce is prepended so it travels with the ciphertext and
        is available at decryption time without any extra storage.
        """
        nonce = os.urandom(NONCE_SIZE)
        # AESGCM.encrypt() returns ciphertext + tag concatenated
        ciphertext_and_tag = self._aesgcm.encrypt(nonce, data, associated_data=None)
        return nonce + ciphertext_and_tag

    def _decrypt_raw(self, blob: bytes) -> bytes:
        """
        Decrypt a blob produced by _encrypt_raw.

        Raises ValueError on any tampering, key mismatch, or corruption
        (the GCM auth tag verification fails before any plaintext is returned).
        """
        if len(blob) < NONCE_SIZE + TAG_SIZE:
            raise ValueError("Ciphertext blob is too short to be valid.")

        nonce = blob[:NONCE_SIZE]
        ciphertext_and_tag = blob[NONCE_SIZE:]

        try:
            return self._aesgcm.decrypt(nonce, ciphertext_and_tag, associated_data=None)
        except InvalidTag:
            logger.error("AES-GCM decryption failed: authentication tag mismatch.")
            raise ValueError("Decryption failed: key mismatch or data corruption.")

    # ------------------------------------------------------------------
    # Text API  (str → base64-encoded str, suitable for DB CharField/TextField)
    # ------------------------------------------------------------------

    def encrypt(self, plaintext: str | None) -> str:
        """
        Encrypt a UTF-8 string and return a base64-encoded ciphertext string.
        Returns an empty string for None or empty input.
        """
        if not plaintext:
            return ""

        try:
            raw = self._encrypt_raw(plaintext.encode("utf-8"))
            return base64.urlsafe_b64encode(raw).decode("utf-8")
        except Exception as exc:
            logger.error(f"encrypt() failed: {exc}")
            raise

    def decrypt(self, ciphertext: str | None) -> str:
        """
        Decrypt a base64-encoded ciphertext string produced by encrypt().
        Returns an empty string for None or empty input.
        Raises ValueError on key mismatch or corruption.
        """
        if not ciphertext:
            return ""

        try:
            raw = base64.urlsafe_b64decode(ciphertext.encode("utf-8"))
            return self._decrypt_raw(raw).decode("utf-8")
        except ValueError:
            raise  # already logged in _decrypt_raw
        except Exception as exc:
            logger.error(f"decrypt() failed: {exc}")
            raise

    # ------------------------------------------------------------------
    # Binary API  (bytes → bytes, for Passkey credential_id / public_key)
    # ------------------------------------------------------------------

    def encrypt_bytes(self, data: bytes) -> bytes:
        """
        Encrypt raw bytes (e.g. WebAuthn credential_id, public_key).
        Returns raw bytes: nonce + ciphertext + tag — no base64 wrapping.
        Returns b"" for empty input.
        """
        if not data:
            return b""

        try:
            return self._encrypt_raw(data)
        except Exception as exc:
            logger.error(f"encrypt_bytes() failed: {exc}")
            raise

    def decrypt_bytes(self, token: bytes) -> bytes:
        """
        Decrypt raw bytes produced by encrypt_bytes().
        Returns raw plaintext bytes.
        Returns b"" for empty input.
        Raises ValueError on key mismatch or corruption.
        """
        if not token:
            return b""

        try:
            return self._decrypt_raw(token)
        except ValueError:
            raise  # already logged in _decrypt_raw
        except Exception as exc:
            logger.error(f"decrypt_bytes() failed: {exc}")
            raise


# ---------------------------------------------------------------------------
# Singleton accessor
# ---------------------------------------------------------------------------

_encryption_manager: EncryptionManager | None = None


def get_encryption_manager() -> EncryptionManager:
    """Return the process-wide EncryptionManager, creating it on first call."""
    global _encryption_manager
    if _encryption_manager is None:
        _encryption_manager = EncryptionManager()
    return _encryption_manager


# ---------------------------------------------------------------------------
# Convenience functions — mirrors the original public API exactly
# ---------------------------------------------------------------------------

def encrypt_message(plaintext: str) -> str:
    """Encrypt a UTF-8 string. Returns a base64-encoded ciphertext string."""
    return get_encryption_manager().encrypt(plaintext)


def decrypt_message(ciphertext: str) -> str:
    """Decrypt a base64-encoded ciphertext string. Returns the original UTF-8 string."""
    return get_encryption_manager().decrypt(ciphertext)


def encrypt_passkey_data(data: bytes) -> bytes:
    """
    Encrypt WebAuthn binary data (credential_id, public_key).
    Input:  raw bytes from the authenticator
    Output: nonce + ciphertext + tag (raw bytes, store as BinaryField)
    """
    return get_encryption_manager().encrypt_bytes(data)


def decrypt_passkey_data(token: bytes) -> bytes:
    """
    Decrypt WebAuthn binary data encrypted by encrypt_passkey_data().
    Input:  nonce + ciphertext + tag (raw bytes from BinaryField)
    Output: original raw bytes for use in WebAuthn assertion verification
    """
    return get_encryption_manager().decrypt_bytes(token)
