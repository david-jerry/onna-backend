"""
app/api/routers/tags.py
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Path, Query, status
from tortoise.exceptions import DoesNotExist, IntegrityError

from app.core.logging import CLogger
from app.dependencies.user_session import StaffDep
from app.dependencies.redis_dependency import CacheDep
from app.dependencies.lock_dependency import LockDep
from app.models.category_tags import Tag
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.category_response import TagCreate, TagRead, TagUpdate
from app.invalidators.category_invalidators import invalidate_tag_caches
from app.utils.slugify import generate_unique_slug

router = APIRouter()


@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[TagRead]],
    responses={
        200: {"description": "Tags fetched successfully"},
        500: {"description": "Internal server error"},
    },
)
async def list_tags(
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination"),
    limit: int = Query(50, ge=1, le=200, description="Items per page"),
):
    return await get_paginated_results(
        model=Tag,
        schema_class=TagRead,
        cache=cache,
        cache_prefix="tags:list",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        cache_expiration=3600,
        cache_tags=["tags", "tag-list"],
    )


@router.post(
    "/",
    response_model=APIResponse[TagRead],
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Tag created successfully"},
        401: {"description": "Unauthorized"},
        409: {"description": "Tag name already exists"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_tag(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    payload: TagCreate,
):
    created: Tag | None = None

    async def _create():
        nonlocal created
        if await Tag.filter(name__iexact=payload.name).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Tag '{payload.name}' already exists.",
            )
        slug = await generate_unique_slug(payload.name, Tag)
        created = await Tag.create(name=payload.name, slug=slug)

    try:
        await lock(f"tag:create:{payload.name.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except IntegrityError:
        # Hard stop from the DB unique constraint — catches any slug race at the edge
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Tag name or slug already exists")
    except Exception as exc:
        CLogger.error(f"Tag creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    await invalidate_tag_caches(cache, created.id)  # type: ignore
    CLogger.info(f"Tag created: '{created.name}' by {current_user.email}")  # type: ignore
    return APIResponse.created(
        data=TagRead.model_validate(created),
        message="Tag created successfully",
    )


@router.get(
    "/{tag_id}",
    response_model=APIResponse[TagRead],
    responses={
        200: {"description": "Tag retrieved successfully"},
        404: {"description": "Tag not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_tag(
    cache: CacheDep,
    tag_id: UUID = Path(..., description="Tag UUID"),
):
    async def _fetch():
        try:
            tag = await Tag.get(id=tag_id)
        except DoesNotExist:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found")
        return TagRead.model_validate(tag).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"tag:{tag_id}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["tags", f"tag:{tag_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tag fetch failed for {tag_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve tag")

    return APIResponse.ok(data=data, message="Tag retrieved successfully")


@router.patch(
    "/{tag_id}",
    response_model=APIResponse[TagRead],
    responses={
        200: {"description": "Tag updated successfully"},
        401: {"description": "Unauthorized"},
        404: {"description": "Tag not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_tag(
    payload: TagUpdate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    tag_id: UUID = Path(..., description="Tag UUID"),
):
    updated: Tag | None = None

    async def _update():
        nonlocal updated
        try:
            tag = await Tag.get(id=tag_id).select_for_update()  # type: ignore
        except DoesNotExist:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found")

        update_data = payload.model_dump(exclude_unset=True)

        if "name" in update_data and update_data["name"] != tag.name:
            update_data["slug"] = await generate_unique_slug(
                update_data["name"], Tag, exclude_slug=tag.slug
            )

        for key, value in update_data.items():
            setattr(tag, key, value)

        await tag.save()
        updated = tag

    try:
        await lock(f"tag:update:{tag_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tag update failed for {tag_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update tag")

    await invalidate_tag_caches(cache, tag_id)
    CLogger.info(f"Tag {tag_id} updated by {current_user.email}")
    return APIResponse.ok(
        data=TagRead.model_validate(updated),
        message="Tag updated successfully",
    )


@router.delete(
    "/{tag_id}",
    response_model=APIResponse[None],
    responses={
        200: {"description": "Tag deleted successfully"},
        401: {"description": "Unauthorized"},
        404: {"description": "Tag not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_tag(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    tag_id: UUID = Path(..., description="Tag UUID"),
):
    async def _delete():
        try:
            tag = await Tag.get(id=tag_id).select_for_update()  # type: ignore
        except DoesNotExist:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found")
        await tag.delete()

    try:
        await lock(f"tag:delete:{tag_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tag deletion failed for {tag_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete tag")

    await invalidate_tag_caches(cache, tag_id)
    CLogger.info(f"Tag {tag_id} deleted by {current_user.email}")
    return APIResponse.no_content(message="Tag deleted successfully")
