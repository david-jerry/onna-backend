"""
app/api/v1/marketplace/products.py

Endpoint map:
─────────────────────────────────────────────────────────────────────────────
GET    /products/                         Public  — paginated catalogue
GET    /products/{product_id}             Public  — product detail
POST   /products/                         Vendor  — create product
PATCH  /products/{product_id}             Vendor  — update product text fields
DELETE /products/{product_id}             Vendor  — delete product

# Images
POST   /products/{product_id}/images      Vendor  — upload images (multipart)
PATCH  /products/{product_id}/images/{image_id}  Vendor — update alt/caption/cover
DELETE /products/{product_id}/images/{image_id}  Vendor — delete image

# Size variants
GET    /products/{product_id}/variants/               Public
POST   /products/{product_id}/variants/               Vendor
PATCH  /products/{product_id}/variants/{variant_id}   Vendor
DELETE /products/{product_id}/variants/{variant_id}   Vendor

# Discounts (staff-managed)
GET    /products/discounts/                Staff — list all discounts
POST   /products/discounts/                Staff — create discount
PATCH  /products/discounts/{discount_id}   Staff — update
DELETE /products/discounts/{discount_id}   Staff — delete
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
from app.invalidators.product_invalidators import invalidate_product_caches
from app.models.marketplace import CategoryRegulation, Vendor, VendorCompliance
from app.models.products import (
    Products,
    ProductsDiscount,
    ProductsImage,
    ProductSizeVariant,
)
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.products_response import (
    DiscountCreate,
    DiscountRead,
    DiscountUpdate,
    ProductCreate,
    ProductImageRead,
    ProductImageUpdate,
    ProductMeasurementCreate,
    ProductMeasurementRead,
    ProductRead,
    ProductSizeVariantCreate,
    ProductSizeVariantRead,
    ProductSizeVariantUpdate,
    ProductSummaryRead,
    ProductUpdate,
)
from app.services.temp_file_storage import storage_service
from app.utils.slugify import generate_unique_slug
from app.worker.arq_worker import generate_signed_url

# ═══════════════════════════════════════════════════════════════════════════
# Cache key conventions — products.py
# ═══════════════════════════════════════════════════════════════════════════
#
# READ keys (set by cache_data / manual fetch functions):
#   products:list:cursor={c}:limit={n}:search={s}:          — public catalogue
#     category={cat}:vendor={v}:featured={f}
#   product:{product_id}                                     — full product detail
#   product:{product_id}:variants                            — variants list
#   admin:discounts:cursor={c}:limit={n}:...                 — discount code list
#
# WRITE invalidation tags (busted by invalidate_product_caches):
#   Tag "products"       → all product list pages
#   Tag "product-list"   → alias
#   Tag "discounts"      → discount code list pages
#
# DIRECT key invalidation (also by invalidate_product_caches):
#   product:{product_id}          — detail page for this product
#   product:{product_id}:variants — variant list for this product
#
# ARQ worker invalidation keys (passed to upload_to_cloudinary):
#   product:{product_id}    — busted immediately after Cloudinary upload completes
#
# RULE: Use Products.all_objects for any endpoint that must see all products
#       regardless of is_published / is_listed. Apply explicit is_published=True,
#       is_listed=True filters where the public catalogue gate is needed.
#       Never rely on PublishedProductManager for list endpoints — it issues
#       SELECT * which breaks when new columns (e.g. moq) have not yet been migrated.
# ═══════════════════════════════════════════════════════════════════════════


router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sign_product_images(data: dict) -> dict:
    """Sign all image URLs in a serialised product dict."""
    for img in data.get("images", []):
        pid = img.get("image_public_id")
        if pid:
            img["image_url"] = generate_signed_url(pid, expiry_seconds=3600)
    return data


async def _get_vendor_or_403(current_user) -> Vendor:
    """
    Return the approved vendor for the current user or raise 403.
    Uses all_objects so we can give a meaningful error for non-approved vendors.
    """
    vendor = await Vendor.all_objects.get_or_none(user=current_user)
    if not vendor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You must be a registered vendor to perform this action.",
        )
    if vendor.status != VendorStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Your vendor account is '{vendor.status}'. Only approved vendors can manage products.",
        )
    return vendor


async def _assert_product_owner(product_id: UUID, vendor: Vendor) -> Products:
    """Fetch a product and assert it belongs to the vendor, or raise 404/403."""
    product = await Products.all_objects.get_or_none(id=product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if str(product.vendor_id) != str(vendor.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not own this product.",
        )
    return product


async def _check_compliance_for_category(vendor: Vendor, category_id: Optional[UUID]) -> bool:
    """
    Returns True if the vendor passes all mandatory regulations for the
    given category. If the category has no mandatory regulations, returns True.
    """
    if not category_id:
        return True

    from app.enums.products import ComplianceStatus
    required_links = await CategoryRegulation.filter(
        category_id=category_id,
        regulation__is_mandatory=True,
    ).select_related("regulation").all()

    for link in required_links:
        vc = await VendorCompliance.filter(
            vendor=vendor, regulation=link.regulation
        ).get_or_none()
        if not vc or vc.status not in (ComplianceStatus.PASSED, ComplianceStatus.WAIVED):
            return False
    return True


# ===========================================================================
# Product CRUD
# ===========================================================================

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[ProductSummaryRead]],
    summary="List products",
    responses={
        200: {"description": "Products retrieved"},
        500: {"description": "Internal server error"},
    },
)
async def list_products(
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(20, ge=1, le=100, description="Items per page."),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on product name."),
    category_id: Optional[UUID] = Query(None, description="Filter by category UUID."),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor UUID."),
    featured: Optional[bool] = Query(None, description="`true` -> featured products only."),
):
    """
    Cursor-paginated catalogue of published and listed products.

    Uses Products.all_objects with explicit is_published=True, is_listed=True
    filters rather than the default PublishedProductManager. This avoids Tortoise
    issuing a SELECT * through the manager that references columns which may not
    yet exist in the DB (e.g. moq before its migration has been applied).

    The explicit filters are semantically identical to the manager scope.
    Images are included. All image URLs are signed Cloudinary delivery URLs.

    Cache key pattern:
      products:list:cursor={cursor}:limit={limit}:search={search}:
      category={category_id}:vendor={vendor_id}:featured={featured}
    Tags: ["products", "product-list"]
    TTL: 30 minutes

    Permissions: Public
    """
    from datetime import datetime

    cache_key = (
        f"products:list:"
        f"cursor={cursor}:"
        f"limit={limit}:"
        f"search={search or ''}:"
        f"category={str(category_id) if category_id else ''}:"
        f"vendor={str(vendor_id) if vendor_id else ''}:"
        f"featured={featured}"
    )

    async def _fetch() -> dict:
        query = (
            Products.all_objects
            .filter(is_published=True, is_listed=True)
            .order_by("created_at")
            .prefetch_related("images")
        )

        if search:
            query = query.filter(name__icontains=search)
        if category_id:
            query = query.filter(category__id=category_id)
        if vendor_id:
            query = query.filter(vendor__id=vendor_id)
        if featured is not None:
            query = query.filter(is_featured=featured)

        if cursor:
            try:
                cursor_dt = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
                query = query.filter(created_at__lt=cursor_dt)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid cursor value — must be an ISO datetime string.",
                )

        products = await query.limit(limit)

        serialized = [
            ProductSummaryRead.model_validate(p).model_dump(mode="json")
            for p in products
        ]

        total_returned = len(serialized)
        has_more = total_returned == limit
        next_cursor_out = None
        previous_cursor_out = None

        if products:
            last_ts = getattr(products[-1], "created_at", None)
            first_ts = getattr(products[0], "created_at", None)
            if last_ts:
                next_cursor_out = last_ts.isoformat()
            if first_ts:
                previous_cursor_out = first_ts.isoformat()

        return {
            "success": True,
            "message": "Products retrieved successfully",
            "data": serialized,
            "next_cursor": next_cursor_out,
            "previous_cursor": previous_cursor_out,
            "total_returned": total_returned,
            "has_more": has_more,
        }

    try:
        response_data = await cache.cache_data(
            key=cache_key,
            fetch_fn=_fetch,
            ttl=1800,
            tags=["products", "product-list"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"list_products failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve products")

    # Sign image URLs at response time so Cloudinary signatures are always
    # within their 1-hour expiry window — never sign at cache-write time.
    for item in response_data.get("data") or []:
        if isinstance(item, dict):
            _sign_product_images(item)

    return PaginatedAPIResponse(**response_data)

@router.get(
    "/{product_id}",
    response_model=APIResponse[ProductRead],
    summary="Get a product by ID",
    responses={
        200: {"description": "Product retrieved"},
        404: {"description": "Product not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_product(
    cache: CacheDep,
    product_id: UUID = Path(..., description="UUID of the product"),
):
    """
    Retrieve a single published + listed product with all relations.

    Cached for 30 minutes. Busted on any product, image, or variant change.

    **Permissions:** Public
    """
    async def _fetch():
        product = await (
            Products.filter(id=product_id)
            .select_related("category", "vendor")
            .prefetch_related("tags", "images", "size_variants__measurements")
            .get_or_none()
        )
        if not product:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
        return ProductRead.model_validate(product).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"product:{product_id}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["products", f"product:{product_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product fetch failed for {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve product")

    _sign_product_images(data)
    return APIResponse.ok(data=data, message="Product retrieved successfully")


@router.post(
    "/",
    response_model=APIResponse[ProductRead],
    summary="Create a product",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Product created"},
        403: {"description": "Vendor not approved or compliance not met"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_product(
    payload: ProductCreate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new vendor product.

    **Compliance gate:** If a `category_id` is provided, the vendor must
    have `passed` or `waived` all mandatory regulations linked to that
    category. If compliance is not met, the product is created with
    `is_listed=False` and will be auto-relisted when compliance is achieved.

    Tag associations are set atomically in the same transaction.

    To add images, call `POST /products/{id}/images` after creation.
    To add size variants, call `POST /products/{id}/variants/`.

    **Permissions:** Approved vendors only
    """
    vendor = await _get_vendor_or_403(current_user)
    created: Products | None = None

    async def _create():
        nonlocal created

        slug = await generate_unique_slug(payload.name, Products)
        compliant = await _check_compliance_for_category(vendor, payload.category_id)

        async with in_transaction():
            product = await Products.create(
                name=payload.name,
                slug=slug,
                description=payload.description,
                short_description=payload.short_description,
                base_price=payload.base_price,
                compare_at_price=payload.compare_at_price,
                is_published=payload.is_published,
                is_featured=payload.is_featured,
                # is_listed is False when compliance is not met, True otherwise
                is_listed=compliant and payload.is_published,
                category_id=payload.category_id,
                vendor=vendor,
                moq=payload.moq,
            )

            if payload.tag_ids:
                from app.models.category_tags import Tag
                tags = await Tag.filter(id__in=payload.tag_ids).all()
                await product.tags.add(*tags)

            created = product

    try:
        await lock(f"product:create:{vendor.id}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product creation failed for vendor {vendor.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create product")

    await invalidate_product_caches(cache, product_id=created.id)  # type: ignore

    product_full = await (
        Products.all_objects.filter(id=created.id if created else None)
        .select_related("category", "vendor")
        .prefetch_related("tags", "images", "size_variants__measurements")
        .get()
    )

    msg = "Product created."
    if not product_full.is_listed and product_full.is_published:
        msg += " Product is not listed — pending compliance approval for its category."

    CLogger.info(f"Product '{created.name}' created by vendor {vendor.id}")  # type: ignore
    return APIResponse.created(
        data=ProductRead.model_validate(product_full),
        message=msg,
    )

# ===========================================================================
# Staff product management
# ===========================================================================

@router.get(
    "/staff/all",
    response_model=PaginatedAPIResponse[List[ProductSummaryRead]],
    summary="[Staff] List all products regardless of listing status",
    responses={
        200: {"description": "All products retrieved"},
        500: {"description": "Internal server error"},
    },
)
async def staff_list_all_products(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on product name."),
    category_id: Optional[UUID] = Query(None, description="Filter by category UUID."),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor UUID."),
    is_listed: Optional[bool] = Query(None, description="Filter by listing status."),
    is_published: Optional[bool] = Query(None, description="Filter by published status."),
):
    """
    Staff view of the full product catalogue — includes unlisted, unpublished,
    and compliance-blocked products that are hidden from the public catalogue.

    Useful for staff to identify products awaiting compliance approval and
    manually override listing status if needed.

    Cache key pattern:
      staff:products:list:cursor={cursor}:limit={limit}:search={search}:
      category={category_id}:vendor={vendor_id}:listed={is_listed}:published={is_published}
    Tags: ["products", "product-list"]
    TTL: 5 minutes (shorter than public — staff need fresh data)

    **Permissions:** Staff, Moderator, Admin
    """
    from datetime import datetime

    cache_key = (
        f"staff:products:list:"
        f"cursor={cursor}:"
        f"limit={limit}:"
        f"search={search or ''}:"
        f"category={str(category_id) if category_id else ''}:"
        f"vendor={str(vendor_id) if vendor_id else ''}:"
        f"listed={is_listed}:"
        f"published={is_published}"
    )

    async def _fetch() -> dict:
        # all_objects bypasses the PublishedProductManager — sees every row
        query = (
            Products.all_objects
            .order_by("created_at")
            .prefetch_related("images")
            .select_related("category", "vendor")
        )

        if search:
            query = query.filter(name__icontains=search)
        if category_id:
            query = query.filter(category__id=category_id)
        if vendor_id:
            query = query.filter(vendor__id=vendor_id)
        if is_listed is not None:
            query = query.filter(is_listed=is_listed)
        if is_published is not None:
            query = query.filter(is_published=is_published)

        if cursor:
            try:
                cursor_dt = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
                query = query.filter(created_at__lt=cursor_dt)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid cursor value — must be an ISO datetime string.",
                )

        products = await query.limit(limit)

        serialized = [
            ProductSummaryRead.model_validate(p).model_dump(mode="json")
            for p in products
        ]

        total_returned = len(serialized)
        has_more = total_returned == limit
        next_cursor_out = None
        previous_cursor_out = None

        if products:
            last_ts = getattr(products[-1], "created_at", None)
            first_ts = getattr(products[0], "created_at", None)
            if last_ts:
                next_cursor_out = last_ts.isoformat()
            if first_ts:
                previous_cursor_out = first_ts.isoformat()

        return {
            "success": True,
            "message": "All products retrieved successfully",
            "data": serialized,
            "next_cursor": next_cursor_out,
            "previous_cursor": previous_cursor_out,
            "total_returned": total_returned,
            "has_more": has_more,
        }

    try:
        response_data = await cache.cache_data(
            key=cache_key,
            fetch_fn=_fetch,
            ttl=300,  # 5 minutes — staff need fresher data than public
            tags=["products", "product-list"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"staff_list_all_products failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve products")

    for item in response_data.get("data") or []:
        if isinstance(item, dict):
            _sign_product_images(item)

    return PaginatedAPIResponse(**response_data)


@router.patch(
    "/staff/{product_id}/listing-status",
    response_model=APIResponse[ProductRead],
    summary="[Staff] Manually override a product's listing status",
    responses={
        200: {"description": "Listing status updated"},
        404: {"description": "Product not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def staff_update_listing_status(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(..., description="UUID of the product"),
    is_listed: bool = Query(..., description="Set to true to list, false to delist."),
    reason: Optional[str] = Query(None, description="Optional reason for the status change — logged for audit."),
):
    """
    Manually override the `is_listed` flag on any product.

    This bypasses the compliance gate intentionally — staff use this to:
    - Relist a product after manually verifying compliance outside the system.
    - Delist a product that violates policy regardless of compliance status.
    - Unblock a vendor product stuck due to a compliance data error.

    The action and reason are logged for audit trail purposes.

    **Note:** If a vendor's compliance later changes, the automated compliance
    check on the next product update will re-evaluate and may override this
    manual setting. Use this for immediate intervention only.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Products | None = None

    async def _update():
        nonlocal updated

        product = await Products.all_objects.get_or_none(id=product_id)
        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )

        previous_status = product.is_listed
        product.is_listed = is_listed
        await product.save(update_fields=["is_listed"])
        updated = product

        CLogger.info(
            f"[Staff override] Product {product_id} listing status "
            f"changed {previous_status} → {is_listed} "
            f"by {staff_user.email}"
            f"{f' | reason: {reason}' if reason else ''}"
        )

    try:
        await lock(f"product:listing-status:{product_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Staff listing status update failed for {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update listing status")

    await invalidate_product_caches(cache, product_id=product_id)

    product_full = await (
        Products.all_objects.filter(id=updated.id)  # type: ignore
        .select_related("category", "vendor")
        .prefetch_related("tags", "images", "size_variants__measurements")
        .get()
    )

    action = "listed" if is_listed else "delisted"
    return APIResponse.ok(
        data=ProductRead.model_validate(product_full),
        message=f"Product {action} successfully.",
    )

    
@router.patch(
    "/{product_id}",
    response_model=APIResponse[ProductRead],
    summary="Update a product",
    responses={
        200: {"description": "Product updated"},
        403: {"description": "Not the product owner"},
        404: {"description": "Product not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_product(
    payload: ProductUpdate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(..., description="UUID of the product"),
):
    """
    Partially update a product's text fields and metadata.

    If `name` changes, the slug is auto-regenerated.
    If `category_id` changes, the compliance gate is re-evaluated and
    `is_listed` is updated accordingly.
    Tag updates replace the full tag set atomically.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    updated: Products | None = None

    async def _update():
        nonlocal updated
        product = await _assert_product_owner(product_id, vendor)
        update_data = payload.model_dump(exclude_unset=True)

        if "name" in update_data and update_data["name"] != product.name:
            update_data["slug"] = await generate_unique_slug(
                update_data["name"], Products, exclude_slug=product.slug
            )

        # Re-evaluate listing gate if category changes
        new_category_id = update_data.get("category_id", product.category.id if product.category else None)
        if "category_id" in update_data or "is_published" in update_data:
            is_pub = update_data.get("is_published", product.is_published)
            compliant = await _check_compliance_for_category(vendor, new_category_id)
            update_data["is_listed"] = compliant and is_pub

        tag_ids = update_data.pop("tag_ids", None)

        async with in_transaction():
            for key, value in update_data.items():
                setattr(product, key, value)
            await product.save()

            if tag_ids is not None:
                from app.models.category_tags import Tag
                tags = await Tag.filter(id__in=tag_ids).all()
                await product.tags.clear()
                if tags:
                    await product.tags.add(*tags)

        updated = product

    try:
        await lock(f"product:update:{product_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product update failed for {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update product")

    await invalidate_product_caches(cache, product_id=product_id)
    CLogger.info(f"Product {product_id} updated by vendor {vendor.id}")

    product_full = await (
        Products.all_objects.filter(id=updated.id)  # type: ignore
        .select_related("category", "vendor")
        .prefetch_related("tags", "images", "size_variants__measurements")
        .get()
    )
    return APIResponse.ok(
        data=ProductRead.model_validate(product_full),
        message="Product updated successfully",
    )


@router.delete(
    "/{product_id}",
    response_model=APIResponse[None],
    summary="Delete a product",
    responses={
        200: {"description": "Product deleted"},
        403: {"description": "Not the product owner"},
        404: {"description": "Product not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_product(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    product_id: UUID = Path(..., description="UUID of the product"),
):
    """
    Delete a product and all its images and size variants (CASCADE).

    All Cloudinary assets are queued for deletion as a best-effort cleanup.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    images_to_clean: list[str] = []

    async def _delete():
        nonlocal images_to_clean
        product = await (
            Products.all_objects.filter(id=product_id)
            .prefetch_related("images")
            .get_or_none()
        )
        if not product:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
        if str(product.vendor_id) != str(vendor.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not own this product.")

        for img in product.images:  # type: ignore
            if img.image_public_id:
                images_to_clean.append(img.image_public_id)

        await product.delete()

    try:
        await lock(f"product:delete:{product_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product deletion failed for {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete product")

    for pid in images_to_clean:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=pid, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {pid}: {exc}")

    await invalidate_product_caches(cache, product_id=product_id)
    CLogger.info(f"Product {product_id} deleted by vendor {vendor.id}. {len(images_to_clean)} image(s) queued.")
    return APIResponse.no_content(message="Product deleted successfully")


# ===========================================================================
# Product images
# ===========================================================================

@router.post(
    "/{product_id}/images",
    response_model=APIResponse[List[ProductImageRead]],
    summary="Upload product images",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Images queued for upload"},
        400: {"description": "No valid image files provided"},
        403: {"description": "Not the product owner"},
        404: {"description": "Product not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def upload_product_images(
    request: Request,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    product_id: UUID = Path(..., description="UUID of the product"),
    images: List[UploadFile] = File(..., description="One or more product images."),
    is_cover: bool = Query(False, description="Mark the first uploaded image as the cover."),
):
    """
    Upload one or more images for a product.

    The first image in the batch is marked as `is_cover` if `is_cover=true`.
    All subsequent images in the same request are set to `is_cover=false`.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    created_rows: list[ProductsImage] = []

    async def _upload():
        nonlocal created_rows
        product = await _assert_product_owner(product_id, vendor)

        valid_files = [f for f in images if f.content_type and f.content_type.startswith("image/")]
        if not valid_files:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No valid image files provided.",
            )

        async with in_transaction():
            for idx, file in enumerate(valid_files):
                local_path = storage_service.save_temporary(file)
                temp_url = (
                    f"{str(request.base_url).rstrip('/')}"
                    f"{storage_service.get_public_url(local_path)}"
                )
                mark_cover = is_cover and idx == 0

                image_row = await ProductsImage.create(
                    product=product,
                    image_url=temp_url,
                    image_public_id="",
                    is_cover=mark_cover,
                )
                created_rows.append(image_row)

                await worker.enqueue_job(
                    "upload_to_cloudinary",
                    local_path=local_path,
                    folder="onna/products",
                    model=ProductsImage,
                    lookup_field="id",
                    lookup_value=image_row.id,
                    image_field="image_url",
                    public_id_field="image_public_id",
                    invalidate_keys=[f"product:{product_id}"],
                    invalidate_tags=["products", "product-list"],
                )

    try:
        await lock(f"product:images:{product_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product image upload failed for {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to upload images")

    await invalidate_product_caches(cache, product_id=product_id)
    return APIResponse.created(
        data=[ProductImageRead.model_validate(r) for r in created_rows],
        message=f"{len(created_rows)} image(s) uploading in the background.",
    )


@router.patch(
    "/{product_id}/images/{image_id}",
    response_model=APIResponse[ProductImageRead],
    summary="Update product image metadata",
    responses={
        200: {"description": "Image metadata updated"},
        403: {"description": "Not the product owner"},
        404: {"description": "Product or image not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_product_image(
    payload: ProductImageUpdate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(..., description="UUID of the product"),
    image_id: UUID = Path(..., description="UUID of the image"),
):
    """
    Update `alt_text`, `caption`, or `is_cover` for a product image.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    updated: ProductsImage | None = None

    async def _update():
        nonlocal updated
        await _assert_product_owner(product_id, vendor)

        image = await ProductsImage.filter(id=image_id, product_id=product_id).get_or_none()
        if not image:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found")

        for key, value in payload.model_dump(exclude_unset=True).items():
            setattr(image, key, value)
        await image.save()
        updated = image

    try:
        await lock(f"product:image:update:{image_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product image update failed for {image_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update image")

    await invalidate_product_caches(cache, product_id=product_id)
    return APIResponse.ok(data=ProductImageRead.model_validate(updated), message="Image updated")


@router.delete(
    "/{product_id}/images/{image_id}",
    response_model=APIResponse[None],
    summary="Delete a product image",
    responses={
        200: {"description": "Image deleted"},
        403: {"description": "Not the product owner"},
        404: {"description": "Product or image not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_product_image(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    product_id: UUID = Path(..., description="UUID of the product"),
    image_id: UUID = Path(..., description="UUID of the image"),
):
    """
    Delete a product image.

    If a Cloudinary asset exists, a delete job is enqueued — best-effort.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    public_id_to_delete: Optional[str] = None

    async def _delete():
        nonlocal public_id_to_delete
        await _assert_product_owner(product_id, vendor)
        image = await ProductsImage.filter(id=image_id, product_id=product_id).get_or_none()
        if not image:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found")
        if image.image_public_id:
            public_id_to_delete = image.image_public_id
        await image.delete()

    try:
        await lock(f"product:image:delete:{image_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Product image deletion failed for {image_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete image")

    if public_id_to_delete:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_product_caches(cache, product_id=product_id)
    return APIResponse.no_content(message="Image deleted successfully")


# ===========================================================================
# Size variants
# ===========================================================================

@router.get(
    "/{product_id}/variants/",
    response_model=APIResponse[List[ProductSizeVariantRead]],
    summary="List product size variants",
    responses={
        200: {"description": "Variants retrieved"},
        404: {"description": "Product not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_variants(
    cache: CacheDep,
    product_id: UUID = Path(..., description="UUID of the product"),
):
    """
    List all active size variants for a product, including measurements.

    **Permissions:** Public
    """
    async def _fetch():
        product = await Products.filter(id=product_id).get_or_none()
        if not product:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
        variants = await (
            ProductSizeVariant.filter(product=product, is_active=True)
            .prefetch_related("measurements")
            .all()
        )
        return [ProductSizeVariantRead.model_validate(v).model_dump(mode="json") for v in variants]

    try:
        data = await cache.cache_data(
            key=f"product:{product_id}:variants",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["products", f"product:{product_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Variant fetch failed for product {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve variants")

    return APIResponse.ok(data=data, message="Variants retrieved successfully")


@router.post(
    "/{product_id}/variants/",
    response_model=APIResponse[ProductSizeVariantRead],
    summary="Add a size variant",
    status_code=status.HTTP_201_CREATED,
)
async def add_variant(
    payload: ProductSizeVariantCreate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(..., description="UUID of the product"),
):
    """
    Add a size variant to a product.

    Supports both e-commerce (`size` + `additional_price`) and marketplace
    (`label` + `unit` + `unit_price`) flows. See `ProductSizeVariantCreate`
    for validation rules.

    Measurements can be added via the variant's measurements sub-resource
    after creation, or batched via a separate endpoint.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    created: ProductSizeVariant | None = None

    async def _add():
        nonlocal created
        product = await _assert_product_owner(product_id, vendor)
        created = await ProductSizeVariant.create(
            product=product,
            size=payload.size,
            additional_price=payload.additional_price,
            label=payload.label,
            unit=payload.unit,
            size_quantity=payload.size_quantity,
            unit_price=payload.unit_price,
            moq=payload.moq,
            note=payload.note,
        )

    try:
        await lock(f"product:variant:add:{product_id}", _add, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Variant add failed for product {product_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to add variant")

    await invalidate_product_caches(cache, product_id=product_id)
    variant_with_measurements = await (
        ProductSizeVariant.filter(id=created.id).prefetch_related("measurements").get()  # type: ignore
    )
    return APIResponse.created(
        data=ProductSizeVariantRead.model_validate(variant_with_measurements),
        message="Variant added successfully",
    )


@router.patch(
    "/{product_id}/variants/{variant_id}",
    response_model=APIResponse[ProductSizeVariantRead],
    summary="Update a size variant",
)
async def update_variant(
    payload: ProductSizeVariantUpdate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(...),
    variant_id: UUID = Path(...),
):
    """
    Partially update a size variant.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)
    updated: ProductSizeVariant | None = None

    async def _update():
        nonlocal updated
        await _assert_product_owner(product_id, vendor)
        variant = await ProductSizeVariant.filter(id=variant_id, product_id=product_id).select_for_update().get_or_none()
        if not variant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found")
        for key, value in payload.model_dump(exclude_unset=True).items():
            setattr(variant, key, value)
        await variant.save()
        updated = variant

    try:
        await lock(f"product:variant:update:{variant_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Variant update failed for {variant_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update variant")

    await invalidate_product_caches(cache, product_id=product_id)
    v = await ProductSizeVariant.filter(id=updated.id).prefetch_related("measurements").get()  # type: ignore
    return APIResponse.ok(data=ProductSizeVariantRead.model_validate(v), message="Variant updated")


@router.delete(
    "/{product_id}/variants/{variant_id}",
    response_model=APIResponse[None],
    summary="Delete a size variant",
)
async def delete_variant(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    product_id: UUID = Path(...),
    variant_id: UUID = Path(...),
):
    """
    Deactivate (soft-delete) a size variant.

    We set `is_active=False` rather than hard-deleting to preserve
    historical order/bulk-request references. Hard-delete would be
    blocked by `RESTRICT` FK from `BulkRequestItem.variant`.

    **Permissions:** Product-owning vendor only
    """
    vendor = await _get_vendor_or_403(current_user)

    async def _delete():
        await _assert_product_owner(product_id, vendor)
        variant = await ProductSizeVariant.filter(id=variant_id, product_id=product_id).get_or_none()
        if not variant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found")
        variant.is_active = False
        await variant.save(update_fields=["is_active"])

    try:
        await lock(f"product:variant:delete:{variant_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Variant deactivation failed for {variant_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to deactivate variant")

    await invalidate_product_caches(cache, product_id=product_id)
    return APIResponse.no_content(message="Variant deactivated successfully")


# ===========================================================================
# Discounts (staff-managed)
# ===========================================================================

@router.get(
    "/discounts/",
    response_model=PaginatedAPIResponse[List[DiscountRead]],
    summary="[Staff] List discount codes",
)
async def list_discounts(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """
    Paginated list of **active** discount codes (within their date window).

    **Permissions:** Staff, Moderator, Admin
    """
    return await get_paginated_results(
        model=ProductsDiscount,
        schema_class=DiscountRead,
        cache=cache,
        cache_prefix="admin:discounts",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        cache_expiration=900,
        cache_tags=["discounts"],
    )


@router.post(
    "/discounts/",
    response_model=APIResponse[DiscountRead],
    summary="[Staff] Create a discount code",
    status_code=status.HTTP_201_CREATED,
)
async def create_discount(
    payload: DiscountCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a time-windowed discount code.

    **Permissions:** Staff, Moderator, Admin
    """
    created: ProductsDiscount | None = None

    async def _create():
        nonlocal created
        if await ProductsDiscount.all_objects.filter(discount_code__iexact=payload.discount_code).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Discount code '{payload.discount_code}' already exists.",
            )
        created = await ProductsDiscount.create(
            discount_code=payload.discount_code.upper(),
            discount_percentage=payload.discount_percentage,
            max_uses=payload.max_uses,
            start_date=payload.start_date,
            end_date=payload.end_date,
        )

    try:
        await lock(f"discount:create:{payload.discount_code.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Discount creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create discount")

    await cache.invalidate_by_tags(["discounts"])
    CLogger.info(f"Discount '{created.discount_code}' created by {staff_user.email}")  # type: ignore
    return APIResponse.created(data=DiscountRead.model_validate(created), message="Discount created")


@router.patch(
    "/discounts/{discount_id}",
    response_model=APIResponse[DiscountRead],
    summary="[Staff] Update a discount code",
)
async def update_discount(
    payload: DiscountUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    discount_id: UUID = Path(...),
):
    """
    Partially update a discount code.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: ProductsDiscount | None = None

    async def _update():
        nonlocal updated
        discount = await ProductsDiscount.all_objects.get_or_none(id=discount_id).select_for_update()  # type: ignore
        if not discount:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Discount not found")
        for key, value in payload.model_dump(exclude_unset=True).items():
            setattr(discount, key, value)
        await discount.save()
        updated = discount

    try:
        await lock(f"discount:update:{discount_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Discount update failed for {discount_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update discount")

    await cache.invalidate_by_tags(["discounts"])
    return APIResponse.ok(data=DiscountRead.model_validate(updated), message="Discount updated")


@router.delete(
    "/discounts/{discount_id}",
    response_model=APIResponse[None],
    summary="[Staff] Delete a discount code",
)
async def delete_discount(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    discount_id: UUID = Path(...),
):
    """
    Delete a discount code.

    **Permissions:** Staff, Moderator, Admin
    """
    async def _delete():
        discount = await ProductsDiscount.all_objects.get_or_none(id=discount_id).select_for_update()  # type: ignore
        if not discount:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Discount not found")
        await discount.delete()

    try:
        await lock(f"discount:delete:{discount_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Discount deletion failed for {discount_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete discount")

    await cache.invalidate_by_tags(["discounts"])
    return APIResponse.no_content(message="Discount deleted")
