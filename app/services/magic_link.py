import secrets
import datetime
from typing import Optional
from redis.asyncio import Redis
from app.core.config import settings
from app.core.logging import CLogger
from app.security.password_hashing import pwd_context

class MagicLinkManager:
    def __init__(self, cache: Redis):
        self.cache = cache
        self.expiry_minutes = 10

    async def create_magic_token(self, email: str) -> str:
        """
        Generates a secret, hashes it, and stores it in Redis.
        The key is based on the email to ensure a user only has one active link.
        """
        url_secret = secrets.token_urlsafe(32)
        secret_hash = pwd_context.hash(url_secret)

        # Use email as key identifier
        redis_key = f"magic_email:{email.lower()}"

        await self.cache.setex(
            redis_key,
            datetime.timedelta(minutes=self.expiry_minutes),
            secret_hash
        )
        return url_secret

    async def verify_magic_token(self, email: str, secret: str) -> bool:
        """Verifies the secret and deletes it if successful."""
        redis_key = f"magic_email:{email.lower()}"
        secret_hash = await self.cache.get(redis_key)

        if not secret_hash:
            return False

        if isinstance(secret_hash, bytes):
            secret_hash = secret_hash.decode('utf-8')

        if pwd_context.verify(secret_hash, secret):
            await self.cache.delete(redis_key)
            return True
        return False
