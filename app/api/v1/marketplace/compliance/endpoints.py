"""
app/api/v1/marketplace/compliance.py

Endpoint map:
─────────────────────────────────────────────────────────────────────────────
# Regulations (staff-managed)
GET    /compliance/regulations/                      Staff — list all regulations
POST   /compliance/regulations/                      Staff — create regulation
PATCH  /compliance/regulations/{regulation_id}       Staff — update regulation
DELETE /compliance/regulations/{regulation_id}       Staff — delete regulation

# Category ↔ Regulation links (staff-managed)
POST   /compliance/regulations/{regulation_id}/categories/{category_id}
DELETE /compliance/regulations/{regulation_id}/categories/{category_id}

# Vendor compliance records
GET    /compliance/vendors/{vendor_id}/              Staff — list a vendor's compliance records
GET    /compliance/mine/                             Auth  — own compliance records
PATCH  /compliance/vendors/{vendor_id}/{compliance_id}   Staff — assess / update
─────────────────────────────────────────────────────────────────────────────
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, status
from tortoise.exceptions import DoesNotExist
from tortoise.transactions import in_transaction

from app.core.logging import CLogger
from app.dependencies.lock_dependency import LockDep
from app.dependencies.redis_dependency import CacheDep
from app.dependencies.user_session import CurrentUserDep, StaffDep
from app.enums.products import ComplianceStatus, VendorStatus
from app.invalidators.compliance_invalidators import invalidate_compliance_caches
from app.models.category_tags import Category
from app.models.marketplace import (
    CategoryRegulation,
    Regulation,
    Vendor,
    VendorCompliance,
)
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.market_response import (
    CategoryRegulationLink,
    RegulationCreate,
    RegulationRead,
    RegulationUpdate,
    VendorComplianceUpdate,
    VendorComplianceWithRegulationRead,
)
from app.utils.slugify import generate_unique_slug
from datetime import datetime, timezone

# ═══════════════════════════════════════════════════════════════════════════
# Cache key conventions — compliance.py
# ═══════════════════════════════════════════════════════════════════════════
#
# READ keys:
#   admin:regulations:cursor={c}:limit={n}:...              — regulations list
#   compliance:vendor:{vendor_id}                           — staff view of one vendor's records
#   compliance:mine:{user_id}                               — vendor's own compliance view
#
# WRITE invalidation tags (busted by invalidate_compliance_caches):
#   Tag "regulations"      → all regulation list pages
#   Tag "regulation-list"  → alias
#   Tag "compliance"       → all compliance record pages (vendor + mine)
#
# DIRECT key invalidation (also by invalidate_compliance_caches):
#   compliance:vendor:{vendor_id}   — specific vendor's compliance list
#   regulation:{regulation_id}      — single regulation detail (if cached)
# ═══════════════════════════════════════════════════════════════════════════


router = APIRouter()


# ===========================================================================
# Regulations
# ===========================================================================

@router.get(
    "/regulations/",
    response_model=PaginatedAPIResponse[List[RegulationRead]],
    summary="List all regulations",
    responses={
        200: {"description": "Regulations retrieved"},
        401: {"description": "Unauthorized — staff session required"},
        500: {"description": "Internal server error"},
    },
)
async def list_regulations(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(50, ge=1, le=200),
    is_active: Optional[bool] = Query(None, description="Filter by active status."),
):
    """
    Paginated list of all regulations (active and inactive).

    Uses `all_objects` — the default manager only surfaces active regulations,
    but staff need to see the full set for management.

    **Permissions:** Staff, Moderator, Admin
    """
    extra_filters: dict = {}
    if is_active is not None:
        extra_filters["is_active"] = is_active

    return await get_paginated_results(
        model=Regulation,
        schema_class=RegulationRead,
        cache=cache,
        cache_prefix="admin:regulations",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters=extra_filters or None,
        cache_expiration=3600,
        cache_tags=["regulations", "regulation-list"],
    )


@router.post(
    "/regulations/",
    response_model=APIResponse[RegulationRead],
    summary="Create a regulation",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Regulation created"},
        401: {"description": "Unauthorized — staff session required"},
        409: {"description": "Regulation with this title already exists"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_regulation(
    payload: RegulationCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new export regulation rule.

    If `auto_assess=True`, a `VendorCompliance` row is immediately created
    (status=`pending`) for every currently approved vendor, so staff can begin
    assessing compliance right away without a separate step.

    **Permissions:** Staff, Moderator, Admin
    """
    created: Regulation | None = None

    async def _create():
        nonlocal created

        if await Regulation.all_objects.filter(title__iexact=payload.title).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Regulation '{payload.title}' already exists.",
            )

        slug = await generate_unique_slug(payload.title, Regulation)

        async with in_transaction():
            regulation = await Regulation.create(
                title=payload.title,
                slug=slug,
                description=payload.description,
                category=payload.category,
                is_mandatory=payload.is_mandatory,
                auto_assess=payload.auto_assess,
            )

            # Auto-create compliance records for all approved vendors
            if payload.auto_assess:
                approved_vendors = await Vendor.filter(status=VendorStatus.APPROVED).all()
                for vendor in approved_vendors:
                    await VendorCompliance.get_or_create(
                        vendor=vendor,
                        regulation=regulation,
                        defaults={"status": ComplianceStatus.PENDING},
                    )

            created = regulation

    try:
        await lock(f"regulation:create:{payload.title.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Regulation creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create regulation")

    await invalidate_compliance_caches(cache)
    CLogger.info(f"Regulation '{created.title}' created by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=RegulationRead.model_validate(created),
        message="Regulation created successfully.",
    )


@router.patch(
    "/regulations/{regulation_id}",
    response_model=APIResponse[RegulationRead],
    summary="Update a regulation",
    responses={
        200: {"description": "Regulation updated"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Regulation not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_regulation(
    payload: RegulationUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    regulation_id: UUID = Path(..., description="UUID of the regulation to update"),
):
    """
    Partially update a regulation.

    If `title` changes, the slug is auto-regenerated.
    Deactivating a regulation (`is_active=False`) does not delete existing
    compliance records — they remain as historical audit entries.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Regulation | None = None

    async def _update():
        nonlocal updated
        regulation = await Regulation.all_objects.get_or_none(id=regulation_id)
        if not regulation:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Regulation not found")

        update_data = payload.model_dump(exclude_unset=True)

        if "title" in update_data and update_data["title"] != regulation.title:
            update_data["slug"] = await generate_unique_slug(
                update_data["title"], Regulation, exclude_slug=regulation.slug
            )

        for key, value in update_data.items():
            setattr(regulation, key, value)
        await regulation.save()
        updated = regulation

    try:
        await lock(f"regulation:update:{regulation_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Regulation update failed for {regulation_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update regulation")

    await invalidate_compliance_caches(cache, regulation_id=regulation_id)
    CLogger.info(f"Regulation {regulation_id} updated by {staff_user.email}")
    return APIResponse.ok(
        data=RegulationRead.model_validate(updated),
        message="Regulation updated successfully",
    )


@router.delete(
    "/regulations/{regulation_id}",
    response_model=APIResponse[None],
    summary="Delete a regulation",
    responses={
        200: {"description": "Regulation deleted"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Regulation not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_regulation(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    regulation_id: UUID = Path(..., description="UUID of the regulation to delete"),
):
    """
    Delete a regulation.

    All associated `VendorCompliance` and `CategoryRegulation` rows are
    removed via FK CASCADE. Consider deactivating (`is_active=False`) instead
    of deleting to preserve the audit trail.

    **Permissions:** Staff, Moderator, Admin
    """
    async def _delete():
        regulation = await Regulation.all_objects.get_or_none(id=regulation_id).select_for_update()  # type: ignore
        if not regulation:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Regulation not found")
        await regulation.delete()

    try:
        await lock(f"regulation:delete:{regulation_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Regulation deletion failed for {regulation_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete regulation")

    await invalidate_compliance_caches(cache, regulation_id=regulation_id)
    CLogger.info(f"Regulation {regulation_id} deleted by {staff_user.email}")
    return APIResponse.no_content(message="Regulation deleted successfully")


# ===========================================================================
# Category ↔ Regulation links
# ===========================================================================

@router.post(
    "/regulations/{regulation_id}/categories/{category_id}",
    response_model=APIResponse[None],
    summary="Link regulation to a category",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Regulation linked to category"},
        400: {"description": "Link already exists"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Regulation or category not found"},
        500: {"description": "Internal server error"},
    },
)
async def link_regulation_to_category(
    staff_user: StaffDep,
    cache: CacheDep,
    regulation_id: UUID = Path(..., description="UUID of the regulation"),
    category_id: UUID = Path(..., description="UUID of the product category"),
):
    """
    Link a regulation to a product category.

    Once linked, any vendor listing products in this category will need to
    pass this regulation before their products are publicly listed.

    **Permissions:** Staff, Moderator, Admin
    """
    regulation = await Regulation.all_objects.get_or_none(id=regulation_id)
    if not regulation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Regulation not found")

    category = await Category.get_or_none(id=category_id)
    if not category:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")

    _, created = await CategoryRegulation.get_or_create(
        category=category,
        regulation=regulation,
    )

    if not created:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This regulation is already linked to this category.",
        )

    await invalidate_compliance_caches(cache, regulation_id=regulation_id)
    CLogger.info(
        f"Regulation {regulation_id} linked to category {category_id} by {staff_user.email}"
    )
    return APIResponse.created(message="Regulation linked to category successfully")


@router.delete(
    "/regulations/{regulation_id}/categories/{category_id}",
    response_model=APIResponse[None],
    summary="Unlink regulation from a category",
    responses={
        200: {"description": "Regulation unlinked"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Link not found"},
        500: {"description": "Internal server error"},
    },
)
async def unlink_regulation_from_category(
    staff_user: StaffDep,
    cache: CacheDep,
    regulation_id: UUID = Path(..., description="UUID of the regulation"),
    category_id: UUID = Path(..., description="UUID of the product category"),
):
    """
    Remove the link between a regulation and a product category.

    Existing `VendorCompliance` records are not deleted — they remain as
    historical records. Products are not automatically relisted.

    **Permissions:** Staff, Moderator, Admin
    """
    link = await CategoryRegulation.filter(
        regulation_id=regulation_id, category_id=category_id
    ).get_or_none()
    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Regulation-category link not found.",
        )
    await link.delete()

    await invalidate_compliance_caches(cache, regulation_id=regulation_id)
    CLogger.info(
        f"Regulation {regulation_id} unlinked from category {category_id} by {staff_user.email}"
    )
    return APIResponse.no_content(message="Regulation unlinked from category")


# ===========================================================================
# Vendor compliance records
# ===========================================================================

@router.get(
    "/vendors/{vendor_id}/",
    response_model=APIResponse[List[VendorComplianceWithRegulationRead]],
    summary="[Staff] List compliance records for a vendor",
    responses={
        200: {"description": "Compliance records retrieved"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Vendor not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_vendor_compliance(
    staff_user: StaffDep,
    cache: CacheDep,
    vendor_id: UUID = Path(..., description="UUID of the vendor"),
):
    """
    Retrieve all compliance records for a specific vendor, each embedded
    with the associated regulation details.

    **Permissions:** Staff, Moderator, Admin
    """
    async def _fetch():
        vendor = await Vendor.all_objects.get_or_none(id=vendor_id)
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found")

        records = await (
            VendorCompliance.filter(vendor=vendor)
            .select_related("regulation")
            .all()
        )
        return [
            VendorComplianceWithRegulationRead.model_validate(r).model_dump(mode="json")
            for r in records
        ]

    try:
        data = await cache.cache_data(
            key=f"compliance:vendor:{vendor_id}",
            fetch_fn=_fetch,
            ttl=900,
            tags=["compliance", f"compliance:vendor:{vendor_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Compliance fetch failed for vendor {vendor_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve compliance records")

    return APIResponse.ok(data=data, message="Compliance records retrieved successfully")


@router.get(
    "/mine/",
    response_model=APIResponse[List[VendorComplianceWithRegulationRead]],
    summary="Get my compliance records",
    responses={
        200: {"description": "Compliance records retrieved"},
        404: {"description": "You are not registered as a vendor"},
        500: {"description": "Internal server error"},
    },
)
async def get_my_compliance(
    current_user: CurrentUserDep,
    cache: CacheDep,
):
    """
    Retrieve the authenticated vendor's own compliance records.

    Lets vendors track which regulations they need to pass and which have
    been assessed. Regulations are embedded in each record.

    **Permissions:** Authenticated vendor
    """
    async def _fetch():
        vendor = await Vendor.all_objects.get_or_none(user=current_user)
        if not vendor:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="You are not registered as a vendor.",
            )
        records = await (
            VendorCompliance.filter(vendor=vendor)
            .select_related("regulation")
            .all()
        )
        return [
            VendorComplianceWithRegulationRead.model_validate(r).model_dump(mode="json")
            for r in records
        ]

    try:
        data = await cache.cache_data(
            key=f"compliance:mine:{current_user.id}",
            fetch_fn=_fetch,
            ttl=900,
            tags=["compliance", f"compliance:vendor:mine:{current_user.id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Compliance self-fetch failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve compliance records")

    return APIResponse.ok(data=data, message="Compliance records retrieved successfully")


@router.patch(
    "/vendors/{vendor_id}/{compliance_id}",
    response_model=APIResponse[VendorComplianceWithRegulationRead],
    summary="[Staff] Assess a vendor compliance record",
    responses={
        200: {"description": "Compliance record updated"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Vendor or compliance record not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def assess_vendor_compliance(
    payload: VendorComplianceUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    vendor_id: UUID = Path(..., description="UUID of the vendor"),
    compliance_id: UUID = Path(..., description="UUID of the compliance record to assess"),
):
    """
    Record the outcome of a vendor compliance inspection.

    **Status transitions:**
    - `pending` → `passed` | `failed` | `waived`
    - `failed`  → `passed` | `waived`

    **Side effects on product listing:**
    - When set to `passed` — products in this regulation's linked categories
      are automatically relisted if all mandatory regulations for that category
      are now passed.
    - When set to `failed` — products in affected categories are delisted
      (`is_listed=False`) if this is a mandatory regulation.

    `notes` are internal staff-only and are not exposed to the vendor.
    `assessed_at` and `assessed_by` are stamped automatically.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: VendorCompliance | None = None

    async def _assess():
        nonlocal updated

        vendor = await Vendor.all_objects.get_or_none(id=vendor_id)
        if not vendor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found")

        compliance = await (
            VendorCompliance.filter(id=compliance_id, vendor=vendor)
            .select_related("regulation")
            .select_for_update()
            .get_or_none()
        )
        if not compliance:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Compliance record not found for this vendor.",
            )

        async with in_transaction():
            compliance.status = payload.status
            compliance.notes = payload.notes or compliance.notes
            compliance.assessed_at = datetime.now(tz=timezone.utc)
            compliance.assessed_by = staff_user
            await compliance.save()

            # --- Side-effect: auto-relist or delist products ---
            await _sync_product_listing(vendor, compliance)

        updated = compliance

    try:
        await lock(f"compliance:assess:{compliance_id}", _assess, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Compliance assessment failed for {compliance_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update compliance record")

    await invalidate_compliance_caches(cache, vendor_id=vendor_id)
    CLogger.info(
        f"Compliance {compliance_id} for vendor {vendor_id} → {payload.status} "
        f"by {staff_user.email}"
    )
    return APIResponse.ok(
        data=VendorComplianceWithRegulationRead.model_validate(updated),
        message="Compliance record updated",
    )


# ---------------------------------------------------------------------------
# Internal helper — product listing gate
# ---------------------------------------------------------------------------

async def _sync_product_listing(vendor: Vendor, changed_compliance: VendorCompliance) -> None:
    """
    Relist or delist a vendor's products based on compliance status change.

    Called inside a transaction after any compliance assessment.

    Flow:
    1. Find all categories linked to the regulation that just changed.
    2. For each category, find all vendor products in that category.
    3. Relist (`is_listed=True`) if the vendor now passes ALL mandatory
       regulations for that category.
    4. Delist (`is_listed=False`) if the changed regulation is mandatory
       and the vendor failed it.
    """
    from app.models.marketplace import CategoryRegulation
    from app.models.products import Products

    regulation = changed_compliance.regulation

    # Only mandatory regulations gate listing
    if not regulation.is_mandatory:
        return

    # Find all categories this regulation is linked to
    category_links = await CategoryRegulation.filter(regulation=regulation).select_related("category").all()

    for link in category_links:
        category = link.category

        # Get all vendor products in this category
        products = await Products.all_objects.filter(vendor=vendor, category=category).all()
        if not products:
            continue

        if changed_compliance.status == ComplianceStatus.FAILED:
            # Delist immediately — mandatory regulation failed
            for product in products:
                if product.is_listed:
                    product.is_listed = False
                    await product.save(update_fields=["is_listed"])
            CLogger.info(
                f"Delisted {len(products)} product(s) for vendor {vendor.id} "
                f"in category '{category.name}' — failed regulation '{regulation.title}'"
            )

        elif changed_compliance.status in (ComplianceStatus.PASSED, ComplianceStatus.WAIVED):
            # Check all mandatory regulations for this category
            required = await CategoryRegulation.filter(
                category=category,
                regulation__is_mandatory=True,
            ).select_related("regulation").all()

            all_passed = True
            for req_link in required:
                vc = await VendorCompliance.filter(
                    vendor=vendor,
                    regulation=req_link.regulation,
                ).get_or_none()
                if not vc or vc.status not in (ComplianceStatus.PASSED, ComplianceStatus.WAIVED):
                    all_passed = False
                    break

            if all_passed:
                for product in products:
                    if not product.is_listed and product.is_published:
                        product.is_listed = True
                        await product.save(update_fields=["is_listed"])
                CLogger.info(
                    f"Relisted {len(products)} product(s) for vendor {vendor.id} "
                    f"in category '{category.name}' — all mandatory regulations passed"
                )
