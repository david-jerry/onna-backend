from __future__ import annotations


"""
worker.py
─────────
ARQ worker configuration for Yudees Atelier.

Background tasks:
    upload_to_cloudinary    — generic: uploads any model's image field
    send_queued_email       — queued email dispatch
    database_health_check   — cron health probe (DB + Redis)

Usage
-----
Start the worker:
    arq app.worker.WorkerSettings

Enqueue a job from anywhere:
    from arq import create_pool
    from app.core.config import settings

    redis = await create_pool(RedisSettings.from_dsn(str(settings.REDIS_URL)))

    # Upload a product image, update products.cover_image where id=42
    await redis.enqueue_job(
        "upload_to_cloudinary",
        local_path="/tmp/product_42.jpg",
        folder="yudees/products",
        model=Product,
        lookup_field="id",
        lookup_value=42,
        image_field="cover_image",
    )

    # Upload a profile photo, update profiles.image where user_id=7
    await redis.enqueue_job(
        "upload_to_cloudinary",
        local_path="/tmp/avatar_7.jpg",
        folder="yudees/avatars",
        model=Profile,
        lookup_field="user_id",
        lookup_value=7,
        image_field="image",
    )
"""

import pprint
from typing import Any, Type

from arq.connections import RedisSettings
from arq.cron import cron
from tortoise import Tortoise
from tortoise.connection import get_connection
import pprint
import time

import cloudinary
import cloudinary.uploader
import cloudinary.utils
from tortoise.models import Model

from app.core.config import settings
from app.core.logging import CLogger as log
from app.services.cloudinary import init_cloudinary
from app.services.email import email_service
from app.services.temp_file_storage import storage_service
from app.db.base import close_db, init_db


"""
Cloudinary upload task — secured, signed uploads.

Security model:
  - type="authenticated"  → Cloudinary stores the asset as authenticated.
    Delivery URLs require a signed token; unsigned URLs return 401.
  - resource_type="auto"  → Cloudinary detects image/video/raw automatically.
  - overwrite=True        → Replaces the previous asset at the same public_id.
  - invalidate=True       → Purges CDN cached copies of the old asset immediately
                            after overwrite, so stale images are not served.
  - unique_filename=False → We control the public_id explicitly; no random suffix.
  - transformation        → Normalise profile photos on ingest:
                            auto crop to face, resize to 400x400, convert to webp,
                            auto quality. This happens server-side before storage.

Signed URL generation (for delivery):
  Use generate_signed_url(public_id) to produce time-limited signed delivery
  URLs when returning asset URLs to clients.
"""


import pprint
import time
from typing import Any, Type

import cloudinary
import cloudinary.uploader
import cloudinary.utils
from tortoise.models import Model
from app.worker.marketplace_task import MARKETPLACE_FUNCTIONS, MARKETPLACE_CRONS

# ---------------------------------------------------------------------------
# Per-folder upload config
# ---------------------------------------------------------------------------

_AVATAR_TRANSFORMATION = [
    {
        "width": 400,
        "height": 400,
        "crop": "fill",          # fill the frame, crop to face if detected
        "gravity": "face",       # centre on detected face; falls back to centre
        "fetch_format": "auto",  # serve webp/avif where the browser supports it
        "quality": "auto",       # Cloudinary auto quality (q_auto)
    }
]

# Map folder prefix → extra upload options.
# Add entries here for products, banners, etc.
_FOLDER_OPTIONS: dict[str, dict[str, Any]] = {
    "onna/avatars": {
        "transformation": _AVATAR_TRANSFORMATION,
        "allowed_formats": ["jpg", "jpeg", "png", "webp", "gif"],
    },
    "onna/news": {
        "allowed_formats": ["jpg", "jpeg", "png", "webp", "gif"],
    },
}


# ---------------------------------------------------------------------------
# Cache invalidation helper (internal — not an ARQ task)
# ---------------------------------------------------------------------------

async def _bust_cache_keys(
    redis: Any,
    cache_keys: list[str],
    cache_tags: list[str],
    prefix: str,
) -> None:
    """
    Invalidate specific cache keys and tag sets via the raw Redis client
    available in the ARQ worker context.

    Mirrors the CacheManager.invalidate_many / invalidate_by_tags pattern
    without requiring a full CacheManager instance inside the worker.

    Parameters
    ----------
    redis:
        The aioredis client from ``ctx["redis"]``.
    cache_keys:
        Exact cache keys to delete, e.g. ``["blog:my-post", "blog:my-post:images"]``.
    cache_tags:
        Tag set names whose members should all be deleted, e.g. ``["blogs", "blog-list"]``.
    prefix:
        The cache key prefix used by CacheManager (from settings), e.g. ``"app"``.
        Keys are stored as ``{prefix}:{key}`` in Redis.
    """
    pipeline = redis.pipeline()

    # Delete exact keys
    for key in cache_keys:
        pipeline.delete(f"{prefix}:{key}")

    # Delete every key registered under each tag set, then delete the set itself
    for tag in cache_tags:
        tag_set_key = f"{prefix}:tag:{tag}"
        members = await redis.smembers(tag_set_key)
        for member in members:
            pipeline.delete(member)
        pipeline.delete(tag_set_key)

    await pipeline.execute()


# ---------------------------------------------------------------------------
# upload_to_cloudinary
# ---------------------------------------------------------------------------

async def upload_to_cloudinary(
    ctx: dict[str, Any],
    *,
    local_path: str,
    folder: str,
    model: Type[Model],
    lookup_field: str,
    lookup_value: Any,
    image_field: str,
    public_id_field: str | None = None,
    extra_fields: dict[str, Any] | None = None,
    invalidate_keys: list[str] | None = None,
    invalidate_tags: list[str] | None = None,
) -> dict[str, Any]:
    """
    Generic ARQ task: upload a local file to Cloudinary (signed, authenticated)
    and write the resulting secure_url (and optionally public_id) back to any
    Tortoise model row.

    Security
    --------
    Assets are uploaded with type="authenticated" so Cloudinary stores them
    as access-controlled. Delivery requires a signed URL generated server-side
    via generate_signed_url(). invalidate=True ensures CDN caches of any
    previous version are purged immediately on overwrite.

    Parameters
    ----------
    public_id_field:
        Column name to write the Cloudinary public_id into, e.g. "image_public_id".
        Store this — it is required to later delete or replace the asset via the
        Cloudinary Admin API.
    """
    model_name = model.__name__
    bound = log.bind(
        model=model_name,
        lookup=f"{lookup_field}={lookup_value}",
        image_field=image_field,
        folder=folder,
    )

    try:
        await init_db()
        init_cloudinary()

        upload_options: dict[str, Any] = {
            "folder": folder,
            "type": "authenticated",     # secured — requires signed URL to deliver
            "overwrite": True,
            "invalidate": True,          # purge CDN cache of previous version
            "unique_filename": False,    # we control the public_id
            "resource_type": "auto",
        }

        # Merge folder-specific options (transformation, allowed_formats, etc.)
        upload_options.update(_FOLDER_OPTIONS.get(folder, {}))

        bound.info("Uploading (signed, authenticated) | path={}", local_path)

        upload_result: dict[str, Any] = cloudinary.uploader.upload(
            local_path,
            **upload_options,
        )
        bound.debug("Cloudinary response:\n{}", pprint.pformat(upload_result))

        secure_url: str | None = upload_result.get("secure_url")
        public_id: str | None = upload_result.get("public_id")

        if not secure_url or not public_id:
            raise ValueError(
                f"Cloudinary did not return expected fields. "
                f"Response keys: {list(upload_result.keys())}"
            )

        bound.info("Upload OK | url={} | public_id={}", secure_url, public_id)

        # Fetch the DB row
        row: Model | None = await model.get_or_none(**{lookup_field: lookup_value}) or await model.all_objects.get_or_none(**{lookup_field: lookup_value})  # type: ignore
        if row is None:
            raise LookupError(
                f"{model_name} row not found: {lookup_field}={lookup_value!r}"
            )

        # Write fields back to the row
        setattr(row, image_field, secure_url)
        update_fields = [image_field]

        if public_id_field:
            setattr(row, public_id_field, public_id)
            update_fields.append(public_id_field)

        if extra_fields:
            for field, value in extra_fields.items():
                setattr(row, field, value)
                update_fields.append(field)

        await row.save(update_fields=update_fields)

        bound.info(
            "DB updated | fields={} | {}.{}={}",
            update_fields, model_name, lookup_field, lookup_value,
        )

        # Delete temp file only after successful DB commit
        storage_service.delete_file(local_path)
        bound.debug("Temp file removed | path={}", local_path)

        # Bust cache immediately so the next request fetches the Cloudinary URL
        # rather than the stale temp URL.
        if invalidate_keys or invalidate_tags:
            try:
                await _bust_cache_keys(
                    redis=ctx["redis"],
                    cache_keys=invalidate_keys or [],
                    cache_tags=invalidate_tags or [],
                    prefix=settings.CACHE_PREFIX,  # e.g. "app" — matches CacheManager prefix
                )
                bound.info(
                    "Cache busted | keys={} tags={}",
                    invalidate_keys or [],
                    invalidate_tags or [],
                )
            except Exception as cache_exc:
                # Cache bust failure must not fail the job — the data is correct
                # in the DB; the stale cache will expire on its own TTL.
                bound.warning("Cache bust failed (non-fatal): {}", cache_exc)

        await close_db()

        return {
            "url": secure_url,
            "public_id": public_id,
            "model": model_name,
            "row": f"{lookup_field}={lookup_value}",
        }

    except Exception as exc:
        bound.exception("upload_to_cloudinary failed | {}: {}", type(exc).__name__, exc)
        raise  # let ARQ retry up to max_tries


# ---------------------------------------------------------------------------
# Signed URL helper
# ---------------------------------------------------------------------------

def generate_signed_url(
    public_id: str,
    resource_type: str = "image",
    expiry_seconds: int = 3600,
    transformation: list[dict] | None = None,
) -> str:
    """
    Generate a time-limited signed delivery URL for an authenticated Cloudinary asset.

    Call this when returning image URLs to the client — never return the raw
    secure_url from the DB for authenticated assets, as it won't be accessible
    without a valid signature.

    Parameters
    ----------
    public_id:
        The Cloudinary public_id stored on the model row (e.g. Profile.image_public_id).
    resource_type:
        "image", "video", or "raw". Default: "image".
    expiry_seconds:
        How long the signed URL is valid. Default: 3600 (1 hour).
    transformation:
        Optional delivery transformations to apply on the fly.

    Usage in a route
    ----------------
        from app.worker import generate_signed_url

        profile = await Profile.get(user=current_user)
        avatar_url = generate_signed_url(profile.image_public_id)
        # Returns: https://res.cloudinary.com/.../authenticated/...?_s=...&e=...
    """
    init_cloudinary()

    url, _ = cloudinary.utils.cloudinary_url(
        public_id,
        resource_type=resource_type,
        type="authenticated",
        sign_url=True,
        expires_at=int(time.time()) + expiry_seconds,
        transformation=transformation or [],
    )
    return url


# ---------------------------------------------------------------------------
# Delete cloudinary asset task
# ---------------------------------------------------------------------------

async def delete_cloudinary_asset(
    ctx: dict[str, Any],
    *,
    public_id: str,
    resource_type: str = "image",
) -> dict[str, Any]:
    """
    ARQ task: delete an asset from Cloudinary by public_id.

    Called after a blog post (or any other resource) is deleted to clean up
    assets that were previously uploaded. This runs in the background so the
    delete endpoint returns immediately without waiting for Cloudinary.

    Parameters
    ----------
    public_id:
        The Cloudinary public_id stored on the model row (e.g. BlogImages.image_public_id).
    resource_type:
        "image", "video", or "raw". Default: "image".
    """
    bound = log.bind(public_id=public_id, resource_type=resource_type)
    bound.info("Deleting Cloudinary asset")

    try:
        init_cloudinary()
        result = cloudinary.uploader.destroy(
            public_id,
            resource_type=resource_type,
            invalidate=True,   # purge CDN cache immediately
        )
        bound.info("Cloudinary delete result: {}", result)

        if result.get("result") not in ("ok", "not found"):
            raise ValueError(f"Unexpected Cloudinary delete response: {result}")

        return {"deleted": public_id, "result": result.get("result")}

    except Exception as exc:
        bound.exception("delete_cloudinary_asset failed | {}: {}", type(exc).__name__, exc)
        raise  # let ARQ retry

# ─────────────────────────────────────────────────────────────────────────────
# Email task
# ─────────────────────────────────────────────────────────────────────────────

_EMAIL_HANDLERS = {
    "verification":    "send_email_verification_email",
    "password_reset":  "send_password_reset_email",
    "magic_email":     "send_magic_link_email",
}

async def send_queued_email(
    ctx: dict[str, Any],
    *,
    email_type: str,
    recipient_email: str,
    **kwargs: Any,
) -> None:
    """
    Background email dispatch.

    Supported ``email_type`` values: ``verification``, ``password_reset``,
    ``magic_email``.
    """
    bound = log.bind(email_type=email_type, recipient=recipient_email)
    bound.info("Dispatching queued email")

    handler_name = _EMAIL_HANDLERS.get(email_type)
    if handler_name is None:
        bound.warning("Unknown email_type — skipping")
        return

    try:
        handler = getattr(email_service, handler_name)
        await handler(recipient_email=recipient_email, **kwargs)
        bound.info("Email sent")
    except Exception as exc:
        bound.exception("Email task failed: {}", exc)
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Health check (cron)
# ─────────────────────────────────────────────────────────────────────────────

async def database_health_check(ctx: dict[str, Any]) -> None:
    """Lightweight scheduled probe — checks DB and Redis connectivity."""
    from tortoise.exceptions import OperationalError

    log.info("Health check started")

    # Redis
    try:
        await ctx["redis"].ping()
        log.info("Redis: healthy")
    except Exception as exc:
        log.error("Redis: unhealthy | {}", exc)

    # PostgreSQL — use execute_query on a fresh connection wrapper
    try:
        conn = Tortoise.get_connection("default")
        # execute_query_dict properly acquires and releases from the pool
        await conn.execute_query_dict("SELECT 1 AS alive")
        log.info("Database: healthy")
    except OperationalError as exc:
        log.error("Database: unhealthy (OperationalError) | {}", exc)
    except Exception as exc:
        log.error("Database: unhealthy | {}", exc)

# ─────────────────────────────────────────────────────────────────────────────
# Worker lifecycle
# ─────────────────────────────────────────────────────────────────────────────

async def startup(ctx: dict[str, Any]) -> None:
    log.info("ARQ worker starting — initialising connections")
    try:
        await init_db()
        init_cloudinary()
        log.info("ARQ worker startup complete")
    except Exception as exc:
        log.critical("ARQ worker startup failed: {}", exc)
        raise


async def shutdown(ctx: dict[str, Any]) -> None:
    log.info("ARQ worker shutting down — closing connections")
    try:
        await close_db()
        log.info("ARQ worker shutdown complete")
    except Exception as exc:
        log.error("ARQ worker shutdown error: {}", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Worker configuration
# ─────────────────────────────────────────────────────────────────────────────

class WorkerSettings:
    """
    Discovered by ARQ via::

        arq app.worker.WorkerSettings
    """

    functions = [
        upload_to_cloudinary,
        delete_cloudinary_asset,
        send_queued_email,
        *MARKETPLACE_FUNCTIONS,
    ]

    cron_jobs = [
        cron(
            database_health_check,
            minute={i for i in range(0, 60, 3)},  # every 3 minutes
            run_at_startup=False,
        ),
        *MARKETPLACE_CRONS,
    ]

    max_tries = 5
    retry_delay = 30             # seconds between retries
    keep_result = 3600           # keep results 1 hour for inspection
    keep_result_forever = False

    redis_settings = RedisSettings.from_dsn(str(settings.REDIS_URL))

    on_startup = startup
    on_shutdown = shutdown

    poll_delay_s = 0.5
    health_check_interval = 60
