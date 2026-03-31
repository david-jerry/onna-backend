"""
app/schemas/response.py

Uniform response wrappers and cursor-based pagination utility.

Single object:   APIResponse[UserRead]
List:            APIResponse[List[UserRead]]
Paginated:       PaginatedAPIResponse[UserRead]

Route usage:

    @router.get("/users", response_model=PaginatedAPIResponse[UserRead])
    async def list_users(cache: CacheDep, cursor: str | None = None):
        return await get_paginated_results(
            model=User,
            schema_class=UserRead,
            cache=cache,
            cache_prefix="admin:users",
            cursor=cursor,
            prefetch=["profile"],
            cache_tags=["users"],
        )

Write invalidation:

    @router.patch("/users/{user_id}")
    async def update_user(user_id: UUID, cache: CacheDep, ...):
        # ... do update ...
        await cache.invalidate_by_tags(["users", f"user:{user_id}"])
"""

import json
from datetime import datetime
from typing import Any, Callable, Dict, Generic, List, Optional, Type, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from tortoise import Model
from tortoise.queryset import QuerySet

from app.core.logging import CLogger
from app.services.cache_manager import CacheManager

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class APIResponse(BaseModel, Generic[T]):
    """Standardised envelope for every API response."""
    success: bool
    message: str
    data: Optional[T] = None
    timestamp: datetime = Field(default_factory=datetime.now)
    error_code: Optional[str] = None

    model_config = ConfigDict(
        json_encoders={datetime: lambda v: v.isoformat()},
        populate_by_name=True,
        from_attributes=True,
    )

    @classmethod
    def ok(
        cls,
        data: Optional[T] = None,
        message: str = "Success",
        error_code: Optional[str] = None,
    ) -> "APIResponse[T]":
        return cls(success=True, message=message, data=data, error_code=error_code)

    @classmethod
    def created(
        cls,
        data: Optional[T] = None,
        message: str = "Created successfully",
    ) -> "APIResponse[T]":
        return cls(success=True, message=message, data=data)

    @classmethod
    def no_content(cls, message: str = "Deleted successfully") -> "APIResponse[None]":
        return APIResponse(success=True, message=message, data=None)

class PaginatedAPIResponse(APIResponse[T], Generic[T]):
    """Extends APIResponse with cursor-based pagination metadata."""
    next_cursor: Optional[str] = None
    previous_cursor: Optional[str] = None
    total_returned: Optional[int] = None
    has_more: Optional[bool] = None


# ---------------------------------------------------------------------------
# Pagination helper
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Pagination helper
# ---------------------------------------------------------------------------

def _parse_cursor(cursor: str, order_by: str) -> Any:
    """
    Try to parse the cursor as an ISO datetime.
    If it fails (e.g. the order_by field is a string like 'name'),
    return the raw string so it can be used in a direct string comparison.
    """
    try:
        return datetime.fromisoformat(cursor.replace("Z", "+00:00"))
    except ValueError:
        return cursor

async def get_paginated_results(
    model: Type[Model],
    schema_class: Type[Any],
    cache: CacheManager,
    cache_prefix: str,
    cursor: Optional[str] = None,
    previous_cursor: Optional[str] = None,
    limit: int = 50,
    order_by: str = "created_at",
    prefetch: Optional[List[str]] = None,
    select: Optional[List[str]] = None,
    extra_filters: Optional[Dict[str, Any]] = None,
    cache_expiration: int = 3600,
    serialize_func: Optional[Callable[[Any], dict]] = None,
    cache_tags: Optional[List[str]] = None,
) -> PaginatedAPIResponse:
    """
    Cursor-based pagination with tag-aware Redis caching via CacheManager.

    Args:
        model:           Tortoise model class
        schema_class:    Pydantic read schema for serialization
        cache:           CacheManager instance (from CacheDep)
        cache_prefix:    Unique prefix for this resource, e.g. "admin:users"
        cursor:          Forward pagination cursor (ISO datetime string)
        previous_cursor: Backward pagination cursor (ISO datetime string)
        limit:           Items per page (default 50)
        order_by:        Datetime field for stable cursor ordering
        prefetch:        Relations for .prefetch_related() — reverse FK / M2M
        select:          Relations for .select_related() — forward FK / OneToOne
        extra_filters:   Additional .filter() kwargs
        cache_expiration: TTL in seconds
        serialize_func:  Optional custom model -> dict serializer
        cache_tags:      Tag strings for group invalidation after writes.
                         Defaults to [domain, model_name] from cache_prefix.

    Returns:
        PaginatedAPIResponse

    Raises:
        HTTPException 400: invalid cursor format
        HTTPException 500: unexpected error
    """
    cache_key = (
        f"{cache_prefix}:"
        f"cursor={cursor}:"
        f"prev={previous_cursor}:"
        f"limit={limit}:"
        f"filters={json.dumps(extra_filters or {}, sort_keys=True)}"
    )

    resolved_tags = cache_tags or [
        cache_prefix.split(":")[0],
        model.__name__.lower(),
    ]

    async def _fetch_page() -> dict:
        """Build, execute, serialize the query and return the response dict."""
        query: QuerySet = model.all().order_by(order_by, "id") or model.all_objects.order_by(order_by, "id")  # type: ignore

        if extra_filters:
            query = query.filter(**extra_filters)

        if select:
            query = query.select_related(*select)

        if prefetch:
            query = query.prefetch_related(*prefetch)

        if cursor:
            try:
                cursor_dt = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
                query = query.filter(**{f"{order_by}__lt": cursor_dt})
            except ValueError:
                raise HTTPException(400, "Invalid cursor — must be ISO datetime")

        if previous_cursor:
            try:
                prev_dt = datetime.fromisoformat(previous_cursor.replace("Z", "+00:00"))
                query = query.filter(**{f"{order_by}__gt": prev_dt})
                query = query.order_by(f"-{order_by}", "-id")
            except ValueError:
                raise HTTPException(400, "Invalid previous_cursor — must be ISO datetime")

        items = await query.limit(limit)

        if serialize_func:
            serialized = [serialize_func(item) for item in items]
        else:
            serialized = [
                schema_class.model_validate(item).model_dump(mode="json")
                for item in items
            ]

        total_returned = len(serialized)
        has_more = total_returned == limit
        next_cursor_out: Optional[str] = None
        previous_cursor_out: Optional[str] = None

        if items:
            last_val = getattr(items[-1], order_by, None)
            first_val = getattr(items[0], order_by, None)
            if last_val:
                next_cursor_out = last_val.isoformat() if hasattr(last_val, "isoformat") else str(last_val)
            if first_val:
                previous_cursor_out = first_val.isoformat() if hasattr(first_val, "isoformat") else str(first_val)

        CLogger.info(
            f"Paginated {model.__name__}: total={total_returned} "
            f"has_more={has_more} next={next_cursor_out}"
        )

        return {
            "success": True,
            "message": f"{model.__name__}s retrieved successfully",
            "data": serialized,
            "next_cursor": next_cursor_out,
            "previous_cursor": previous_cursor_out,
            "total_returned": total_returned,
            "has_more": has_more,
        }

    try:
        response_data = await cache.cache_data(
            key=cache_key,
            fetch_fn=_fetch_page,
            ttl=cache_expiration,
            tags=resolved_tags,
        )
        return PaginatedAPIResponse(**response_data)

    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Pagination error for {model.__name__}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")
