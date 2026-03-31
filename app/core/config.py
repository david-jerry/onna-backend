"""
config.py
─────────
Application settings for Onna LGA.

Sources (in priority order):
    1. Environment variables
    2. .env file
    3. Field defaults

Stack: FastAPI · Tortoise ORM · PostgreSQL (asyncpg) · Redis · ARQ · Cloudinary · SMTP
"""

from __future__ import annotations

from curses import raw
import secrets
from urllib.parse import urlparse

from pydantic import (
    AnyHttpUrl,
    Field,
    PostgresDsn,
    RedisDsn,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


# ─────────────────────────────────────────────────────────────────────────────
# Settings
# ─────────────────────────────────────────────────────────────────────────────

class Settings(BaseSettings):

    # ── Project ───────────────────────────────────────────────────────────────
    PROJECT_NAME: str = "Onna LGA Backend API"
    PROJECT_SLUG: str = "onna_lga_backend_api"
    API_V1_STR: str = "/api/v1"

    ENVIRONMENT: str = Field(
        default="development",
        pattern="^(development|staging|production)$",
    )
    DEBUG: bool = False
    ADMIN_EMAIL: str = "admin@mail.com"
    CACHE_PREFIX: str = ""

    # ── CORS ──────────────────────────────────────────────────────────────────
    # AnyHttpUrl: validates scheme + host; permits both http and https.
    FRONTEND_URL: AnyHttpUrl = AnyHttpUrl("http://localhost:3000")

    # Accepts a comma-separated string from env or a pre-built list.
    BACKEND_CORS_ORIGINS: list[AnyHttpUrl] = Field(
        default_factory=lambda: [
            AnyHttpUrl("http://localhost:3000"),
            AnyHttpUrl("http://localhost:8000"),
        ]
    )

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors(cls, v: object) -> list[str]:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        if isinstance(v, list):
            return [str(item) for item in v if item]
        return []

    # ── Hosts / proxy ─────────────────────────────────────────────────────────
    ALLOWED_HOSTS: list[str] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "::1"]
    )
    BEHIND_PROXY: bool = True

    # ── Database — PostgreSQL via asyncpg ─────────────────────────────────────
    # PostgresDsn (Pydantic v2) validates the full DSN: scheme, userinfo,
    # host, port, and database name.  The +asyncpg driver suffix is a valid
    # RFC 3986 sub-scheme and is accepted by PostgresDsn.
    #
    # We serialise to str() when passing to Tortoise / Aerich because both
    # libraries expect a plain connection string, not a Pydantic URL object.
    #
    # Env:  DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/dbname
    DATABASE_URL: PostgresDsn = Field(
        default=PostgresDsn(
            "postgresql+asyncpg://user:password@localhost:5432/onna_lga_db"
        ),
        description="PostgreSQL DSN — must use the postgresql+asyncpg:// scheme.",
    )

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _normalise_db_scheme(cls, v: object) -> str:
        """
        Normalise any postgres variant to postgresql+asyncpg://
        so Pydantic's PostgresDsn accepts it.
        Tortoise-specific scheme stripping happens in tortoise_config.
        """
        s = str(v).strip()
        if s.startswith("postgres://"):
            return s
        if s.startswith("postgresql://"):
            return s.replace("postgresql://", "postgres://", 1)
        # already has a valid scheme (postgresql+asyncpg://, etc.)
        return s

    # ── Redis ─────────────────────────────────────────────────────────────────
    # RedisDsn validates scheme (redis:// or rediss://), host, and optional
    # database index.  Used by ARQ for the task queue and by any cache layer.
    #
    # Env:  REDIS_URL=redis://localhost:6379/0
    REDIS_URL: RedisDsn = Field(
        default=RedisDsn("redis://localhost:6379/0"),
        description="Redis connection string used by ARQ.",
    )

    # ── Security ──────────────────────────────────────────────────────────────
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_hex(64))

    JWT_ALGORITHM: str = "HS256"
    # 1 day default; min 1 h (60 min), max 1 week (10 080 min)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=1440, ge=60, le=10080)

    # ── Google OAuth2 ─────────────────────────────────────────────────────────
    GOOGLE_CLIENT_ID: str = Field(
        default="your-google-client-id",
        description="Google OAuth2 client ID"
    )
    GOOGLE_CLIENT_SECRET: str = Field(
        default="your-google-client-secret",
        description="Google OAuth2 client secret"
    )
    # AnyHttpUrl: the redirect URI must be a valid http/https URL registered
    # in the Google Cloud Console for the project.
    GOOGLE_REDIRECT_URI: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://localhost:3000/auth/callback"),
        description="Registered Google OAuth2 redirect URI"
    )

    # ── Cloudinary ────────────────────────────────────────────────────────────
    CLOUDINARY_CLOUD_NAME: str = Field(
        default="your-cloudinary-cloud-name",
        description="Cloudinary cloud name"
    )
    CLOUDINARY_API_KEY: str = Field(
        default="your-cloudinary-api-key",
        description="Cloudinary API key"
    )
    CLOUDINARY_API_SECRET: str = Field(
        default="your-cloudinary-api-secret",
        description="Cloudinary API secret"
    )

    # ── Email (SMTP / STARTTLS) ───────────────────────────────────────────────
    EMAIL_HOST: str = "smtp.gmail.com"
    EMAIL_PORT: int = Field(default=587, ge=1, le=65535)
    EMAIL_USER: str = Field(
        default="your-email-username",
        description="SMTP login username"
    )
    EMAIL_PASSWORD: str = Field(
        default="your-email-password",
        description="SMTP login password"
    )
    EMAIL_FROM: str = "Onna LGA <noreply@onna-lga.com>"
    EMAIL_USE_TLS: bool = False  # STARTTLS on port 587

    # ── Tortoise ORM config ───────────────────────────────────────────────────
    @property
    def tortoise_config(self) -> dict:
        from urllib.parse import urlparse

        raw = str(self.DATABASE_URL).replace("postgres://", "asyncpg://")
        url = urlparse(raw)

        return {
            "connections": {
                "default": {
                    "engine": "tortoise.backends.asyncpg",
                    "credentials": {
                        "host": url.hostname,
                        "port": int(url.port or 5432),
                        "user": url.username,
                        "password": url.password,
                        "database": url.path.lstrip("/") if url.path else "",
                        # ── pgBouncer settings ────────────────────────────
                        "minsize": 1,
                        "maxsize": 10,  # set to pgBouncer pool_size ÷ worker count
                        "max_inactive_connection_lifetime": 300,  # must be < pgBouncer server_idle_timeout
                        "statement_cache_size": 0,  # disables prepared statements — required for pgBouncer transaction/statement pooling
                        "server_settings": {
                            "application_name": self.PROJECT_SLUG,
                        },
                    },
                }
            },
            "apps": {
                "models": {
                    "models": ["app.models"],
                    "default_connection": "default",
                    "migrations": "app.db.migrations",
                }
            },
            "use_tz": True,
            "timezone": "UTC",
        }

    # ── Pydantic-settings ─────────────────────────────────────────────────────
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        env_ignore_empty=True,
        validate_default=True,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Singleton — import this everywhere
# ─────────────────────────────────────────────────────────────────────────────

settings = Settings()

# Convenience alias consumed by the Aerich CLI and Tortoise.init() /
# register_tortoise() calls across the codebase.
TORTOISE_ORM: dict = settings.tortoise_config
