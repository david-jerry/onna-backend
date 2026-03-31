"""
app/api/v1/marketplace/vendors.py

Endpoint map:
─────────────────────────────────────────────────────────────────────────────
GET    /vendors/                          Public — paginated approved vendors
GET    /vendors/mine                      Auth  — current user's vendor profile
GET    /vendors/{vendor_id}               Public — single vendor detail
POST   /vendors/register                  Auth  — register as a vendor
PATCH  /vendors/mine                      Auth  — update own vendor profile
POST   /vendors/mine/image                Auth  — upload vendor logo
DELETE /vendors/mine/image                Auth  — remove vendor logo

# Staff-only
GET    /vendors/admin/all                 Staff — all vendors regardless of status
PATCH  /vendors/admin/{vendor_id}/status  Staff — approve / suspend / reject
─────────────────────────────────────────────────────────────────────────────
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Path, Query, Request, UploadFile, status
from tortoise.transactions import in_transaction

from app.core.logging import CLogger
from app.dependencies.lock_dependency import LockDep
from app.dependencies.redis_dependency import CacheDep, WorkerPoolDep
from app.dependencies.user_session import CurrentUserDep, StaffDep
from app.enums.products import VendorStatus
from app.invalidators.vendor_invalidators import invalidate_vendor_caches
from app.models.marketplace import Vendor
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.market_response import (
    VendorCreate,
    VendorRead,
    VendorStatusUpdate,
    VendorUpdate,
)
from app.services.temp_file_storage import storage_service
from app.utils.slugify import generate_unique_slug
from app.worker.arq_worker import generate_signed_url

# ═══════════════════════════════════════════════════════════════════════════
# Cache key conventions — vendors.py
# ═══════════════════════════════════════════════════════════════════════════
#
# All keys are prefixed by CacheManager with settings.CACHE_PREFIX (e.g. "app").
# Full Redis key = "{CACHE_PREFIX}:{key below}"
#
# READ keys (set by cache_data / get_paginated_results):
#   vendors:list:cursor={c}:limit={n}:search={s}           — public paginated list
#   vendor:{vendor_id}                                      — single approved vendor
#   vendor:mine:{user_id}                                   — owner's own profile
#   admin:vendors:cursor={c}:limit={n}:status={s}          — staff all-vendors list
#
# WRITE invalidation tags (busted by invalidate_vendor_caches):
#   Tag "vendors"        → all vendor list pages (public + admin)
#   Tag "vendor-list"    → alias for vendor list pages
#   Tag "admin-vendors"  → staff-only all-vendor list pages
#
# DIRECT key invalidation (also by invalidate_vendor_caches):
#   vendor:{vendor_id}          — detail page for this specific vendor
#   vendor:mine:{user_id}       — owner's own profile page
#
# RULE: Never sign Cloudinary URLs at cache-write time.
#       Always sign at response time (after cache.cache_data returns).
#       This keeps signatures within their 1-hour expiry window.
# ═══════════════════════════════════════════════════════════════════════════


router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sign_vendor_image(data: dict) -> dict:
    """
    Replace the raw Cloudinary URL stored in the DB with a time-limited
    signed delivery URL. Falls back to the stored URL if public_id is not
    yet set (worker still processing).
    """
    public_id = data.get("image_public_id")
    if public_id:
        data["image_url"] = generate_signed_url(public_id, expiry_seconds=3600)
    return data


# ---------------------------------------------------------------------------
# Public — list approved vendors
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[VendorRead]],
    summary="List approved vendors",
    responses={
        200: {"description": "Vendors retrieved successfully"},
        500: {"description": "Internal server error"},
    },
)
async def list_vendors(
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(20, ge=1, le=100, description="Items per page."),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on business_name."),
):
    """
    Cursor-paginated list of **approved** vendors.

    The default manager on Vendor scopes to `status=APPROVED` automatically.
    Results are cached for 30 minutes per unique cursor/search combination.

    **Permissions:** Public
    """
    extra_filters: dict = {}
    if search:
        extra_filters["business_name__icontains"] = search

    result = await get_paginated_results(
        model=Vendor,
        schema_class=VendorRead,
        cache=cache,
        cache_prefix="vendors:list",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters=extra_filters or None,
        cache_expiration=1800,
        cache_tags=["vendors", "vendor-list"],
    )

    for item in result.data or []:
        if isinstance(item, dict):
            _sign_vendor_image(item)

    return result



# ---------------------------------------------------------------------------
# Auth — register as vendor
# ---------------------------------------------------------------------------

@router.post(
    "/register",
    response_model=APIResponse[VendorRead],
    summary="Register as a vendor",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Vendor registration submitted — pending approval"},
        400: {"description": "User is already registered as a vendor"},
        409: {"description": "Business name already taken"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def register_vendor(
    payload: VendorCreate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Register the authenticated user as a vendor.

    Creates a `Vendor` row with `status=PENDING`. Staff must approve via
    `PATCH /vendors/admin/{vendor_id}/status` before the vendor can list products.

    A distributed lock on `business_name` prevents two concurrent requests from
    both passing the duplicate check and creating duplicate rows.

    **Permissions:** Any authenticated user
    """
    created: Vendor | None = None

    async def _register():
        nonlocal created

        # One vendor profile per user
        if await Vendor.all_objects.filter(user=current_user).exists():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You are already registered as a vendor.",
            )

        if await Vendor.all_objects.filter(business_name__iexact=payload.business_name).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Business name '{payload.business_name}' is already taken.",
            )

        slug = await generate_unique_slug(payload.business_name, Vendor)

        async with in_transaction():
            created = await Vendor.create(
                user=current_user,
                business_name=payload.business_name,
                slug=slug,
                description=payload.description,
                address=payload.address,
                phone=payload.phone,
                website=payload.website,
                status=VendorStatus.PENDING,
            )

    try:
        await lock(f"vendor:register:{payload.business_name.lower()}", _register, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor registration failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to register vendor")

    await invalidate_vendor_caches(cache, vendor_id=str(created.id))  # type: ignore
    CLogger.info(f"Vendor '{created.business_name}' registered by {current_user.email}")  # type: ignore
    return APIResponse.created(
        data=VendorRead.model_validate(created),
        message="Vendor registration submitted. Awaiting staff approval.",
    )


# ---------------------------------------------------------------------------
# Auth — view own vendor profile
# ---------------------------------------------------------------------------

@router.get(
    "/mine",
    response_model=APIResponse[VendorRead],
    summary="Get my vendor profile",
    responses={
        200: {"description": "Vendor profile retrieved"},
        404: {"description": "You have not registered as a vendor"},
        500: {"description": "Internal server error"},
    },
)
async def get_my_vendor_profile(
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    """
    Retrieve the authenticated user's own vendor profile.

    Uses `all_objects` so pending/suspended vendors can still view their profile.

    **Permissions:** Authenticated users with a vendor profile
    """
    async def _fetch():
        vendor = await Vendor.all_objects.get_or_none(user=current_user)
        if not vendor:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="You have not registered as a vendor.",
            )
        return VendorRead.model_validate(vendor).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"vendor:mine:{str(current_user.id)}",
            fetch_fn=_fetch,
            ttl=900,
            tags=["vendors", f"vendor:user:{str(current_user.id)}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor profile fetch failed for user {str(current_user.id)}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve vendor profile")

    _sign_vendor_image(data)
    return APIResponse.ok(data=data, message="Vendor profile retrieved successfully")


# ---------------------------------------------------------------------------
# Auth — update own vendor profile
# ---------------------------------------------------------------------------

@router.patch(
    "/mine",
    response_model=APIResponse[VendorRead],
    summary="Update my vendor profile",
    responses={
        200: {"description": "Profile updated successfully"},
        404: {"description": "Vendor profile not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_my_vendor_profile(
    payload: VendorUpdate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Partially update the authenticated vendor's text fields.

    If `business_name` changes, the slug is auto-regenerated.
    To upload/replace the logo use `POST /vendors/mine/image`.

    Vendors cannot change their own `status` — use the staff endpoint.

    **Permissions:** Authenticated vendor owner
    """
    updated: Vendor | None = None

    async def _update():
        nonlocal updated
        vendor = await Vendor.all_objects.filter(user=current_user).select_for_update().get_or_none()
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor profile not found")

        update_data = payload.model_dump(exclude_unset=True)

        if "business_name" in update_data and update_data["business_name"] != vendor.business_name:
            if await Vendor.all_objects.filter(
                business_name__iexact=update_data["business_name"]
            ).exclude(id=vendor.id).exists():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Business name '{update_data['business_name']}' is already taken.",
                )
            update_data["slug"] = await generate_unique_slug(
                update_data["business_name"], Vendor, exclude_slug=vendor.slug
            )

        for key, value in update_data.items():
            setattr(vendor, key, value)
        await vendor.save()
        updated = vendor

    try:
        await lock(f"vendor:update:{str(current_user.id)}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor profile update failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update vendor profile")

    await invalidate_vendor_caches(cache, vendor_id=str(updated.id), user_id=str(current_user.id))  # type: ignore
    return APIResponse.ok(
        data=VendorRead.model_validate(updated),
        message="Vendor profile updated successfully",
    )


# ---------------------------------------------------------------------------
# Auth — upload vendor logo
# ---------------------------------------------------------------------------

@router.post(
    "/mine/image",
    response_model=APIResponse[VendorRead],
    summary="Upload vendor logo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Logo upload initiated"},
        400: {"description": "Invalid file type"},
        404: {"description": "Vendor profile not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def upload_vendor_logo(
    request: Request,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    image: UploadFile = File(..., description="Vendor logo. Must be an image."),
):
    """
    Upload or replace the vendor's logo.

    Saves a temp URL immediately and enqueues an ARQ upload job.
    The final signed Cloudinary URL is served after the worker completes.

    **Permissions:** Authenticated vendor owner
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Must be an image.")

    old_public_id: Optional[str] = None
    updated: Vendor | None = None

    async def _upload():
        nonlocal old_public_id, updated

        vendor = await Vendor.all_objects.filter(user=current_user).select_for_update().get_or_none()
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor profile not found")

        if vendor.image_public_id:
            old_public_id = vendor.image_public_id

        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )

        vendor.image_url = temp_url
        vendor.image_public_id = ""
        await vendor.save(update_fields=["image_url", "image_public_id"])

        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/vendors",
            model=Vendor,
            lookup_field="id",
            lookup_value=vendor.id,
            image_field="image_url",
            public_id_field="image_public_id",
            invalidate_keys=[f"vendor:{vendor.id}", f"vendor:mine:{current_user.id}"],
            invalidate_tags=["vendors", "vendor-list"],
        )
        updated = vendor

    try:
        await lock(f"vendor:image:{str(current_user.id)}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor logo upload failed for user {str(current_user.id)}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to upload vendor logo")

    if old_public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=old_public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_vendor_caches(cache, vendor_id=str(updated.id), user_id=str(current_user.id))  # type: ignore
    return APIResponse.created(
        data=VendorRead.model_validate(updated),
        message="Logo uploading in the background.",
    )


# ---------------------------------------------------------------------------
# Auth — remove vendor logo
# ---------------------------------------------------------------------------

@router.delete(
    "/mine/image",
    response_model=APIResponse[None],
    summary="Remove vendor logo",
    responses={
        200: {"description": "Logo removed"},
        404: {"description": "Vendor profile not found or has no logo"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_vendor_logo(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
):
    """
    Remove the vendor's logo.

    Clears `image_url` and `image_public_id` immediately.
    If a Cloudinary asset exists, a delete job is enqueued — best-effort.

    **Permissions:** Authenticated vendor owner
    """
    public_id_to_delete: Optional[str] = None
    vendor_id_to_bust: Optional[UUID] = None

    async def _delete():
        nonlocal public_id_to_delete, vendor_id_to_bust

        vendor = await Vendor.all_objects.filter(user=current_user).select_for_update().get_or_none()
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor profile not found")
        if not vendor.image_url and not vendor.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor has no logo to remove.")

        if vendor.image_public_id:
            public_id_to_delete = vendor.image_public_id

        vendor_id_to_bust = vendor.id
        vendor.image_url = None
        vendor.image_public_id = None
        await vendor.save(update_fields=["image_url", "image_public_id"])

    try:
        await lock(f"vendor:image:{str(current_user.id)}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor logo delete failed for user {str(current_user.id)}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove vendor logo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_vendor_caches(cache, vendor_id=vendor_id_to_bust, user_id=current_user.id)
    return APIResponse.no_content(message="Vendor logo removed successfully")


# ===========================================================================
# Staff — admin endpoints
# ===========================================================================

@router.get(
    "/admin/all",
    response_model=PaginatedAPIResponse[List[VendorRead]],
    summary="[Staff] List all vendors",
    responses={
        200: {"description": "All vendors retrieved"},
        401: {"description": "Unauthorized — staff session required"},
        500: {"description": "Internal server error"},
    },
)
async def admin_list_all_vendors(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(50, ge=1, le=200, description="Items per page."),
    vendor_status: Optional[VendorStatus] = Query(None, description="Filter by vendor status."),
):
    """
    Paginated list of **all** vendors regardless of approval status.

    `get_paginated_results` internally calls `model.all()` which hits the
    default `ApprovedVendorManager` and silently filters out pending /
    suspended / rejected rows. This endpoint bypasses that by querying
    `Vendor.all_objects` directly — the only correct way to guarantee
    all statuses are returned.

    Results are cached per unique cursor + status combination for 10 minutes.

    **Permissions:** Staff, Moderator, Admin
    """
    from datetime import datetime
    from app.schemas.api_response import PaginatedAPIResponse

    cache_key = (
        f"admin:vendors:"
        f"cursor={cursor}:"
        f"limit={limit}:"
        f"status={vendor_status or 'all'}"
    )

    async def _fetch_all_vendors() -> dict:
        # Start from all_objects — bypasses ApprovedVendorManager entirely
        query = Vendor.all_objects.all().order_by("created_at")

        if vendor_status:
            query = query.filter(status=vendor_status)

        if cursor:
            try:
                cursor_dt = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
                query = query.filter(created_at__lt=cursor_dt)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid cursor — must be an ISO datetime string.",
                )

        vendors = await query.limit(limit)

        serialized = [
            VendorRead.model_validate(v).model_dump(mode="json")
            for v in vendors
        ]

        total_returned = len(serialized)
        has_more = total_returned == limit
        next_cursor_out: Optional[str] = None
        previous_cursor_out: Optional[str] = None

        if vendors:
            last_ts = getattr(vendors[-1], "created_at", None)
            first_ts = getattr(vendors[0], "created_at", None)
            if last_ts:
                next_cursor_out = last_ts.isoformat()
            if first_ts:
                previous_cursor_out = first_ts.isoformat()

        return {
            "success": True,
            "message": "All vendors retrieved successfully",
            "data": serialized,
            "next_cursor": next_cursor_out,
            "previous_cursor": previous_cursor_out,
            "total_returned": total_returned,
            "has_more": has_more,
        }

    try:
        response_data = await cache.cache_data(
            key=cache_key,
            fetch_fn=_fetch_all_vendors,
            ttl=600,
            tags=["vendors", "vendor-list", "admin-vendors"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"admin_list_all_vendors failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve vendors")

    # Sign image URLs at response time (after cache read) so signatures
    # are always within their 1-hour expiry window
    for item in response_data.get("data") or []:
        if isinstance(item, dict):
            _sign_vendor_image(item)

    return PaginatedAPIResponse(**response_data)


@router.patch(
    "/admin/{vendor_id}/status",
    response_model=APIResponse[VendorRead],
    summary="[Staff] Update vendor approval status",
    responses={
        200: {"description": "Vendor status updated"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Vendor not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def admin_update_vendor_status(
    payload: VendorStatusUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    vendor_id: UUID = Path(..., description="UUID of the vendor to update"),
):
    """
    Approve, suspend, or reject a vendor registration.

    Status transitions:
      `pending` → `approved` | `rejected`
      `approved` → `suspended`
      `suspended` → `approved`

    When a vendor is **suspended**, their products are automatically delisted
    (`is_listed=False`) via the cascade rule on the compliance flow.
    When **approved**, product listing state is restored by compliance checks.

    `status_note` is shown to the vendor — use it for rejection or suspension reasons.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Vendor | None = None

    async def _update():
        nonlocal updated
        vendor = await Vendor.all_objects.get_or_none(id=vendor_id).select_for_update()  # type: ignore
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found")

        vendor.status = payload.status
        vendor.status_note = payload.status_note
        await vendor.save(update_fields=["status", "status_note"])
        updated = vendor

    try:
        await lock(f"vendor:status:{str(vendor_id)}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor status update failed for {vendor_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update vendor status")

    await invalidate_vendor_caches(cache, vendor_id=vendor_id)
    CLogger.info(
        f"Vendor {str(vendor_id)} status → {payload.status} by staff {staff_user.email}. "
        f"Note: {payload.status_note or 'none'}"
    )
    return APIResponse.ok(
        data=VendorRead.model_validate(updated),
        message=f"Vendor status updated to '{payload.status}'.",
    )


# ---------------------------------------------------------------------------
# Public — single vendor
# ---------------------------------------------------------------------------

@router.get(
    "/{vendor_id}",
    response_model=APIResponse[VendorRead],
    summary="Get a vendor by ID",
    responses={
        200: {"description": "Vendor retrieved successfully"},
        404: {"description": "Vendor not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_vendor(
    cache: CacheDep,
    vendor_id: UUID = Path(..., description="UUID of the vendor"),
):
    """
    Retrieve a single approved vendor by UUID.

    Cached for 30 minutes. Busted on any status or profile change.

    **Permissions:** Public
    """
    async def _fetch():
        vendor = await Vendor.all_objects.get_or_none(id=vendor_id)
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found")
        return VendorRead.model_validate(vendor).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"vendor:{vendor_id}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["vendors", f"vendor:{vendor_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Vendor fetch failed for {vendor_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve vendor")

    _sign_vendor_image(data)
    return APIResponse.ok(data=data, message="Vendor retrieved successfully")

