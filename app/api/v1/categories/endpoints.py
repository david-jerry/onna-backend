"""
app/api/routers/categories.py
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, status
from tortoise.exceptions import DoesNotExist

from app.core.logging import CLogger
from app.dependencies.user_session import StaffDep
from app.dependencies.redis_dependency import CacheDep
from app.dependencies.lock_dependency import LockDep
from app.models.category_tags import Category
from app.schemas.category_response import CategoryCreate, CategoryRead, CategoryUpdate
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.invalidators.category_invalidators import invalidate_category_caches
from app.utils.slugify import generate_unique_slug

router = APIRouter()


@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[CategoryRead]],
    summary="List all categories",
    responses={
        200: {"description": "Categories fetched successfully"},
        500: {"description": "Internal server error"},
    },
)
async def list_categories(
    cache: CacheDep,
    cursor: Optional[str] = Query(
        None,
        description="ISO datetime cursor for forward pagination. Pass `next_cursor` from the previous response.",
        example="2026-03-01T12:34:56.789Z",
    ),
    limit: int = Query(50, ge=1, le=200, description="Items per page. Min 1, max 200."),
):
    """
    Retrieve a cursor-paginated list of all product categories.

    Results are ordered by `created_at` ascending and cached for 1 hour.
    Each unique cursor + limit combination is cached independently.

    **Pagination**

    Pass `next_cursor` from the response into `cursor` to advance to the next page.
    When `has_more` is `false`, you have reached the last page.

    **Caching**

    Results are cached in Redis under the `categories:list` prefix.
    The cache is automatically invalidated when any category is created, updated, or deleted.

    **Permissions:** Public — no authentication required.
    """
    return await get_paginated_results(
        model=Category,
        schema_class=CategoryRead,
        cache=cache,
        cache_prefix="categories:list",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        cache_expiration=3600,
        cache_tags=["categories", "category-list"],
    )


@router.post(
    "/",
    response_model=APIResponse[CategoryRead],
    summary="Create a category",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Category created successfully"},
        401: {"description": "Unauthorized — valid staff or admin session required"},
        409: {"description": "A category with this name already exists"},
        503: {"description": "Resource locked — another operation is in progress, retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_category(
    payload: CategoryCreate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new product category.

    A URL-safe slug is automatically generated from the category name.
    If the generated slug already exists, a numeric suffix is appended to ensure uniqueness.

    A distributed lock is held on the category name during creation to prevent two concurrent
    requests with the same name from both passing the duplicate check and creating duplicate rows.
    The lock is released before cache invalidation.

    Invalidates all paginated category list caches on success so the new category
    appears immediately on the next list request.

    **Permissions:** Staff, Moderator, Admin
    """
    created: Category | None = None

    async def _create():
        nonlocal created
        if await Category.filter(name__iexact=payload.name).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Category '{payload.name}' already exists.",
            )
        slug = await generate_unique_slug(payload.name, Category)
        created = await Category.create(
            name=payload.name,
            slug=slug,
            description=payload.description,
        )

    try:
        await lock(f"category:create:{payload.name.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Category creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create category")

    await invalidate_category_caches(cache, created.id)  # type: ignore
    CLogger.info(f"Category created: '{created.name}' by {current_user.email}")  # type: ignore
    return APIResponse.created(
        data=CategoryRead.model_validate(created),
        message="Category created successfully",
    )


@router.get(
    "/{category_id}",
    response_model=APIResponse[CategoryRead],
    summary="Get a category by ID",
    responses={
        200: {"description": "Category retrieved successfully"},
        404: {"description": "No category exists with the given UUID"},
        500: {"description": "Internal server error"},
    },
)
async def get_category(
    cache: CacheDep,
    category_id: UUID = Path(..., description="UUID of the category to retrieve"),
):
    """
    Retrieve a single category by its UUID.

    The result is cached for 30 minutes under `category:{category_id}` and is
    automatically invalidated whenever the category is updated or deleted.

    **Permissions:** Public — no authentication required.
    """
    async def _fetch():
        try:
            category = await Category.get(id=category_id)
        except DoesNotExist:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Category not found",
            )
        return CategoryRead.model_validate(category).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"category:{category_id}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["categories", f"category:{category_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Category fetch failed {category_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve category")

    return APIResponse.ok(data=data, message="Category retrieved successfully")


@router.patch(
    "/{category_id}",
    response_model=APIResponse[CategoryRead],
    summary="Update a category",
    responses={
        200: {"description": "Category updated successfully"},
        401: {"description": "Unauthorized — valid staff or admin session required"},
        404: {"description": "No category exists with the given UUID"},
        503: {"description": "Resource locked — another operation is in progress, retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_category(
    payload: CategoryUpdate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    category_id: UUID = Path(..., description="UUID of the category to update"),
):
    """
    Partially update a category.

    Only the fields provided in the request body are updated — omitted fields are left unchanged.
    If `name` is updated, the slug is automatically regenerated from the new name.
    If the new slug already exists on a different category, a numeric suffix is appended.

    `select_for_update()` locks the DB row for the duration of the transaction to prevent
    lost updates from concurrent requests. The distributed lock prevents two requests from
    even entering the transaction simultaneously.

    Invalidates the category detail cache and all paginated list caches on success.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Category | None = None

    async def _update():
        nonlocal updated
        try:
            category = await Category.get(id=category_id).select_for_update()  # type: ignore
        except DoesNotExist:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Category not found",
            )

        update_data = payload.model_dump(exclude_unset=True)

        if "name" in update_data and update_data["name"] != category.name:
            update_data["slug"] = await generate_unique_slug(
                update_data["name"], Category, exclude_slug=category.slug
            )

        for key, value in update_data.items():
            setattr(category, key, value)

        await category.save()
        updated = category

    try:
        await lock(f"category:update:{category_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Category update failed {category_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update category")

    await invalidate_category_caches(cache, category_id)
    CLogger.info(f"Category {category_id} updated by {current_user.email}")
    return APIResponse.ok(
        data=CategoryRead.model_validate(updated),
        message="Category updated successfully",
    )


@router.delete(
    "/{category_id}",
    response_model=APIResponse[None],
    summary="Delete a category",
    responses={
        200: {"description": "Category deleted successfully"},
        401: {"description": "Unauthorized — valid staff or admin session required"},
        404: {"description": "No category exists with the given UUID"},
        503: {"description": "Resource locked — another operation is in progress, retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_category(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    category_id: UUID = Path(..., description="UUID of the category to delete"),
):
    """
    Delete a category.

    Products assigned to this category will have their `category` field set to `null`
    (via `SET NULL` on the foreign key) — they are not deleted.

    A distributed lock is held during deletion to prevent a concurrent update from
    operating on a row that is about to be removed. `select_for_update()` additionally
    locks the DB row for the transaction duration.

    Invalidates the category detail cache and all paginated list caches on success.

    **Permissions:** Staff, Moderator, Admin
    """
    async def _delete():
        try:
            category = await Category.get(id=category_id).select_for_update()  # type: ignore
        except DoesNotExist:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Category not found",
            )
        await category.delete()

    try:
        await lock(f"category:delete:{category_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Category deletion failed {category_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete category")

    await invalidate_category_caches(cache, category_id)
    CLogger.info(f"Category {category_id} deleted by {current_user.email}")
    return APIResponse.no_content(message="Category deleted successfully")
