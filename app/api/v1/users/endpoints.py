"""
app/api/routers/admin/users.py
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Path, Query, status
from tortoise.exceptions import DoesNotExist

from app.core.logging import CLogger
from app.enums.auth import Role
from app.models.account import User
from app.dependencies.user_session import AdminDep, StaffDep
from app.dependencies.redis_dependency import CacheDep
from app.dependencies.lock_dependency import LockDep
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.auth_response import UserDetailedRead, UserRead, UserRoleRequest
from app.invalidators.user_invalidators import invalidate_user_caches
from app.worker.arq_worker import generate_signed_url

router = APIRouter()


def _sign_profile_image(data: dict) -> dict:
    """
    Replace the stored Cloudinary secure_url with a fresh time-limited signed
    delivery URL. Authenticated Cloudinary assets return 401 without a signature.
    Falls back to the stored URL if image_public_id is not yet set
    (e.g. while the ARQ worker is still processing the upload).
    """
    profile = data.get("profile")
    if not profile:
        return data
    public_id = profile.get("image_public_id")
    if public_id:
        profile["image"] = generate_signed_url(public_id, expiry_seconds=3600)
    return data


# ---------------------------------------------------------------------------
# List users
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[UserDetailedRead]],
    summary="List all users",
    responses={
        200: {"description": "Users fetched successfully"},
        401: {"description": "Unauthorized — valid staff or admin session required"},
        500: {"description": "Internal server error"},
    },
)
async def get_all_users(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(
        None,
        description="ISO datetime cursor for forward pagination. Pass `next_cursor` from the previous response.",
        example="2026-03-01T12:34:56.789Z",
    ),
    previous_cursor: Optional[str] = Query(
        None,
        description="ISO datetime cursor for backward pagination. Pass `previous_cursor` from the current response.",
        example="2026-02-28T10:00:00.000Z",
    ),
    limit: int = Query(50, ge=1, le=200, description="Items per page. Min 1, max 200."),
    email: Optional[str] = Query(
        None,
        description="Case-insensitive partial match on email. e.g. `jerry` matches `jerry@example.com`.",
        example="jerry@",
    ),
    role: Optional[Role] = Query(
        None,
        description="Filter by exact role: `USER`, `STAFF`, `MODERATOR`, or `ADMIN`.",
        example="USER",
    ),
    is_active: Optional[bool] = Query(
        None,
        description="`true` → active accounts only. `false` → deactivated accounts only.",
    ),
    email_verified: Optional[bool] = Query(
        None,
        description="`true` → verified users only. `false` → unverified users only.",
    ),
):
    """
    Cursor-paginated list of all users with optional search filters.

    **Pagination** — cursor-based for stable traversal of large datasets.
    Pass `next_cursor` → `cursor` to go forward; `previous_cursor` → `previous_cursor` to go back.

    **Filters** — all optional, fully combinable, cached independently per combination.

    | Filter           | Behaviour                                     |
    |------------------|-----------------------------------------------|
    | `email`          | Case-insensitive partial match (`icontains`)  |
    | `role`           | Exact enum match                              |
    | `is_active`      | Boolean active/deactivated filter             |
    | `email_verified` | Boolean verification status filter            |

    **Permissions:** Staff, Moderator, Admin
    """
    extra_filters: dict = {}

    if email is not None:
        extra_filters["email__icontains"] = email
    if role is not None:
        extra_filters["role"] = role
    if is_active is not None:
        extra_filters["is_active"] = is_active
    if email_verified is not None:
        extra_filters["email_verified"] = email_verified

    return await get_paginated_results(
        model=User,
        schema_class=UserDetailedRead,
        cache=cache,
        cache_prefix="admin:users",
        cursor=cursor,
        previous_cursor=previous_cursor,
        limit=limit,
        order_by="joined",          # User model uses joined, not created_at
        prefetch=[
            "profile",
            "mfa",
            "settings",
            "notification_settings",
            "sso_accounts",
            "passkeys",
        ],
        extra_filters=extra_filters or None,
        cache_tags=["users", "user-list"],
    )


# ---------------------------------------------------------------------------
# Get single user
# ---------------------------------------------------------------------------

@router.get(
    "/{user_id}",
    response_model=APIResponse[UserDetailedRead],
    summary="Get a user by ID",
    responses={
        200: {"description": "User retrieved successfully"},
        401: {"description": "Unauthorized — valid staff or admin session required"},
        404: {"description": "No user exists with the given UUID"},
        500: {"description": "Internal server error"},
    },
)
async def get_user(
    staff_user: StaffDep,
    cache: CacheDep,
    user_id: UUID = Path(..., description="UUID of the user to retrieve"),
):
    """
    Retrieve the full profile of a specific user by UUID.

    Returns `UserDetailedRead` with all relations prefetched:
    `profile`, `mfa`, `settings`, `notification_settings`, `sso_accounts`, `passkeys`.

    Result is cached for 30 minutes under `user:full:{user_id}` and busted
    automatically on any write to this user's data.

    `all_objects` is used so staff can look up deactivated accounts.

    **Permissions:** Staff, Moderator, Admin
    """
    async def _fetch():
        # all_objects bypasses ActiveUserManager — staff can look up inactive users
        # prefetch_related chains via double underscore are supported by Tortoise:
        # e.g. "profile" fetches the OneToOne, "passkeys" fetches the ReverseRelation
        user = await (
            User.all_objects
            .get_or_none(id=user_id)
            .prefetch_related(
                "profile",
                "mfa",
                "settings",
                "notification_settings",
                "sso_accounts",
                "passkeys",
            )
        )
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )
        return UserDetailedRead.model_validate(user).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"user:full:{user_id}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["users", f"user:{user_id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Error fetching user {user_id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    # Sign the profile image URL at response time — not at cache-write time —
    # so the signature is always within its 1-hour expiry window.
    data = _sign_profile_image(data)

    return APIResponse.ok(data=data, message="User retrieved successfully")


# ---------------------------------------------------------------------------
# Delete user
# ---------------------------------------------------------------------------

@router.delete(
    "/{user_id}",
    response_model=APIResponse[None],
    summary="Delete a user",
    responses={
        200: {"description": "User deleted successfully"},
        401: {"description": "Unauthorized — admin session required"},
        404: {"description": "No user exists with the given UUID"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_user(
    admin_user: AdminDep,
    cache: CacheDep,
    lock: LockDep,
    user_id: UUID = Path(..., description="UUID of the user to permanently delete"),
):
    """
    Permanently delete a user and all CASCADE-linked data.

    Irreversible. Removes: Profile, MFA, passkeys, SSO accounts, settings,
    notification preferences, orders, wishlist items, and transactions.

    Invalidates:
    - `user:{user_id}`, `user:full:{user_id}`, `user:sso:{user_id}` — detail caches
    - tag `"users"`, `"user-list"` — all paginated admin list pages

    **Permissions:** Admin only
    """
    async def _delete():
        # all_objects bypasses ActiveUserManager — admins can delete inactive users
        user = await User.all_objects.get_or_none(id=user_id).select_for_update()  # type: ignore
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )
        await user.delete()

    try:
        await lock(f"user:delete:{user_id}", _delete, timeout=15)
    except HTTPException:
        raise
    except DoesNotExist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    except Exception as exc:
        CLogger.error(f"Error deleting user {user_id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    await invalidate_user_caches(cache, user_id)
    CLogger.critical(f"User {user_id} permanently deleted by admin {admin_user.email}")
    return APIResponse.no_content(message="User deleted successfully")


# ---------------------------------------------------------------------------
# Update role
# ---------------------------------------------------------------------------

@router.patch(
    "/{user_id}",
    response_model=APIResponse[UserRead],
    summary="Update a user's role",
    responses={
        200: {"description": "User role updated successfully"},
        400: {"description": "Invalid role value"},
        401: {"description": "Unauthorized — admin session required"},
        404: {"description": "No user exists with the given UUID"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_user_role(
    admin_user: AdminDep,
    cache: CacheDep,
    lock: LockDep,
    payload: UserRoleRequest = Form(..., description="New role for the user"),
    user_id: UUID = Path(..., description="UUID of the user whose role should be updated"),
):
    """
    Update a user's role.

    Accepts `USER`, `STAFF`, `MODERATOR`, `ADMIN` (case-insensitive via schema validator).
    Uses `all_objects` so deactivated users can also have their role changed — useful in
    reactivation flows where the role is set before the account is re-enabled.

    `save(update_fields=["role"])` performs a partial save — only the role column is
    written, preventing concurrent writes to other fields from being overwritten.

    **Permissions:** Admin only
    """
    updated_user: User | None = None

    async def _update():
        nonlocal updated_user
        user = await User.all_objects.get_or_none(id=user_id).select_for_update()  # type: ignore
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        try:
            user.role = Role[payload.role]
        except KeyError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid role '{payload.role}'. Must be one of: {', '.join(Role.__members__)}",
            )

        # update_fields prevents overwriting concurrent changes to other columns
        await user.save(update_fields=["role"])
        updated_user = user

    try:
        await lock(f"user:update:{user_id}", _update, timeout=15)
    except HTTPException:
        raise
    except DoesNotExist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    except Exception as exc:
        CLogger.error(f"Error updating role for user {user_id}: {exc}")
        raise HTTPException(status_code=500, detail="Internal server error")

    await invalidate_user_caches(cache, user_id)
    CLogger.info(f"User {user_id} role → {updated_user.role} by admin {admin_user.email}")  # type: ignore
    return APIResponse.ok(
        data=UserRead.model_validate(updated_user),
        message="User role updated successfully",
    )
