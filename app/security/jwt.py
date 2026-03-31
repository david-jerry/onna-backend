from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi.security import HTTPBearer
from jose import JWTError, jwt
from jwt.exceptions import InvalidTokenError, ExpiredSignatureError

from app.core.config import settings
from app.core.logging import CLogger

security_scheme = HTTPBearer(auto_error=False)



def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    """Generates a JWT access token."""
    to_encode = data.copy()

    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt

def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """
    Decodes a JWT access token.
    Returns the payload if valid, otherwise logs the error and returns None.
    """
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )
        return payload
    except JWTError as e:
        CLogger.error(f"JWT decoding error: {str(e)}")
        return None
    except ExpiredSignatureError:
        CLogger.warning("JWT: Token has expired.")
        return None
    except InvalidTokenError as e:
        CLogger.error(f"JWT: Invalid token provided - {str(e)}")
        return None
    except Exception as e:
        CLogger.error(f"JWT: Unexpected error during decoding - {str(e)}")
        return None
