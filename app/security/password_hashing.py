from app.core.logging import CLogger

import argon2
from passlib.exc import UnknownHashError

# Argon2 parameters aligned with your requirements
ARGON2_CONFIG = {
    "time_cost": 2,
    "memory_cost": 102400, # 100 MB
    "parallelism": 8,
    "hash_len": 32,
    "salt_len": 16,
    "type": argon2.Type.ID,
}
pwd_context = argon2.PasswordHasher(**ARGON2_CONFIG)


# Constraints
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128

def get_password_hash(password: str) -> str:
    """
    Hashes a password using Passlib.
    Includes a try-except block to catch hashing engine failures.
    """
    if not (MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH):
        CLogger.warning(f"Password length ({len(password)}) is outside constraints.")

    try:
        hashed = pwd_context.hash(password)
        # Changed from .error to .info/debug to keep logs clean
        CLogger.info(f"Password hashed successfully using Argon2.")
        return hashed
    except Exception as e:
        CLogger.error(f"Critical error during password hashing: {str(e)}")
        raise ValueError("Could not process password security. Please try again later.")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verifies a plain password against the hashed version.
    Catches specific Passlib exceptions and general environment errors.
    """
    if not hashed_password:
        CLogger.error("Verification failed: hashed_password is empty or None.")
        return False

    try:
        return pwd_context.verify(hashed_password, plain_password)
    except UnknownHashError:
        CLogger.error("Password verification failed: The hash format is unrecognizable.")
        return False
    except Exception as e:
        # Catching system-level errors (e.g., argon2-cffi library issues)
        CLogger.error(f"Unexpected error during password verification: {str(e)}")
        return False
