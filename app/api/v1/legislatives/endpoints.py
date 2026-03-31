"""
app/api/routers/legislatives.py

Endpoint / content-type map:
─────────────────────────────────────────────────────────────────────────────
GET    /                           query params
GET    /past-leaders               query params
GET    /{slug}                     —
POST   /                           JSON body   (member + optional tenure — no file)
PATCH  /{slug}                     JSON body   (text fields only — no file)
DELETE /{slug}                     —

POST   /{legislative_id}/image     multipart   (file upload only)
DELETE /{legislative_id}/image     —

POST   /{slug}/tenures             JSON body
PATCH  /{slug}/tenures/{id}        JSON body
DELETE /{slug}/tenures/{id}        —
─────────────────────────────────────────────────────────────────────────────

Flow for creating a member with an image:
  1. POST /legislatives/                     → JSON body → returns member with id + slug
  2. POST /legislatives/{id}/image           → multipart, single file
"""
from datetime import datetime, timezone
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Path, Query, Request, UploadFile, status
from tortoise.transactions import in_transaction

from app.core.logging import CLogger
from app.dependencies.user_session import StaffDep
from app.dependencies.redis_dependency import CacheDep, WorkerPoolDep
from app.dependencies.lock_dependency import LockDep
from app.models.legislatives import Legislatives, LegislativeTenure
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.legislative_response import (
    LegislativeCreate,
    LegislativeRead,
    LegislativeTenureCreate,
    LegislativeTenureRead,
    LegislativeTenureUpdate,
    LegislativeUpdate,
    LegislativeWithTenuresRead,
)
from app.invalidators.legislative_invalidators import invalidate_legislative_caches
from app.services.temp_file_storage import storage_service
from app.utils.slugify import generate_unique_slug
from app.worker.arq_worker import generate_signed_url

router = APIRouter()


def _current_year() -> int:
    return datetime.now(tz=timezone.utc).year


def _sign_image(data: dict) -> dict:
    """
    Replace image_url with a fresh time-limited signed Cloudinary delivery URL.
    Falls back to stored URL (temp or None) if public_id is not yet set.
    """
    public_id = data.get("image_public_id")
    if public_id:
        data["image_url"] = generate_signed_url(public_id, expiry_seconds=3600)
    return data


# ---------------------------------------------------------------------------
# List active
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[LegislativeWithTenuresRead]],
    summary="List active legislative members",
    responses={
        200: {"description": "Active legislative members retrieved"},
        500: {"description": "Internal server error"},
    },
)
async def list_legislatives(
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(20, ge=1, le=100, description="Items per page."),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on name."),
    role: Optional[str] = Query(None, description="Filter by exact role."),
):
    """
    Paginated list of **active** legislative members.

    A member is active when they have at least one tenure whose `end_year`
    is null (currently serving) or >= the current calendar year.

    Each item includes all tenure records for that member. Images are served
    as signed Cloudinary delivery URLs.

    **Permissions:** Public
    """
    extra_filters: dict = {"tenures__end_year__isnull": True}
    if search:
        extra_filters["name__icontains"] = search
    if role:
        extra_filters["role__iexact"] = role

    result = await get_paginated_results(
        model=Legislatives,
        schema_class=LegislativeWithTenuresRead,
        cache=cache,
        cache_prefix="legislatives:active",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        prefetch=["tenures"],
        extra_filters=extra_filters,
        cache_expiration=1800,
        cache_tags=["legislatives", "legislative-list"],
    )

    for item in result.data or []:
        if isinstance(item, dict):
            _sign_image(item)

    return result


# ---------------------------------------------------------------------------
# Hall of past leaders
# ---------------------------------------------------------------------------

@router.get(
    "/past-leaders",
    response_model=PaginatedAPIResponse[List[LegislativeWithTenuresRead]],
    summary="Hall of past legislative leaders",
    responses={
        200: {"description": "Past leaders retrieved"},
        500: {"description": "Internal server error"},
    },
)
async def list_past_leaders(
    cache: CacheDep,
    cursor: Optional[str] = Query(None, description="ISO datetime cursor for forward pagination."),
    limit: int = Query(20, ge=1, le=100, description="Items per page."),
    role: Optional[str] = Query(None, description="Filter by role."),
):
    """
    Paginated hall of **past** legislative leaders.

    A member appears here when all their tenures have a closed `end_year`
    less than the current year.

    **Permissions:** Public
    """
    year = _current_year()
    extra_filters: dict = {
        "tenures__end_year__lt": year,
        "tenures__end_year__isnull": False,
    }
    if role:
        extra_filters["role__iexact"] = role

    result = await get_paginated_results(
        model=Legislatives,
        schema_class=LegislativeWithTenuresRead,
        cache=cache,
        cache_prefix="legislatives:past",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        prefetch=["tenures"],
        extra_filters=extra_filters,
        cache_expiration=1800,
        cache_tags=["past-leaders", "legislative-list"],
    )

    for item in result.data or []:
        if isinstance(item, dict):
            _sign_image(item)

    return result


# ---------------------------------------------------------------------------
# Get single member
# ---------------------------------------------------------------------------

@router.get(
    "/{slug}",
    response_model=APIResponse[LegislativeWithTenuresRead],
    summary="Get a legislative member by slug",
    responses={
        200: {"description": "Member retrieved"},
        404: {"description": "Member not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_legislative(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the legislative member"),
):
    """
    Retrieve a single legislative member by slug, including all tenure records.

    Visible regardless of tenure status. Cached 30 minutes.

    **Permissions:** Public
    """
    async def _fetch():
        member = await (
            Legislatives.filter(slug=slug)
            .prefetch_related("tenures")
            .get_or_none()
        )
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
        return LegislativeWithTenuresRead.model_validate(member).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"legislative:{slug}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["legislatives", f"legislative:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve member")

    _sign_image(data)
    return APIResponse.ok(data=data, message="Legislative member retrieved successfully")


# ---------------------------------------------------------------------------
# Create — JSON body, no file
# ---------------------------------------------------------------------------

@router.post(
    "/",
    response_model=APIResponse[LegislativeWithTenuresRead],
    summary="Create a legislative member",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Member created successfully"},
        401: {"description": "Unauthorized — staff session required"},
        409: {"description": "A member with this name already exists"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_legislative(
    payload: LegislativeCreate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new legislative member record.

    **Body:** `application/json`
    ```json
    {
      "name": "John Doe",
      "role": "House Representative",
      "short_bio": "Serving since 2020",
      "office_contact": "+234 800 000 0000",
      "task_executing": "Infrastructure Committee",
      "facebook": "https://facebook.com/johndoe",
      "twitter": "https://twitter.com/johndoe",
      "instagram": "https://instagram.com/johndoe",
      "linkedin": "https://linkedin.com/in/johndoe",
      "tenure_start_year": 2023,
      "tenure_end_year": 2027
    }
    ```

    **Slug** is auto-generated from `name` — do not submit it.

    **Initial tenure** — `tenure_start_year` and `tenure_end_year` are optional.
    If supplied, a `LegislativeTenure` row is created atomically alongside the
    member. Additional tenures can be added via `POST /{slug}/tenures`.

    To upload a profile photo, call `POST /{id}/image` with the `id` returned
    from this response.

    **Permissions:** Staff, Moderator, Admin
    """
    created: Legislatives | None = None

    async def _create():
        nonlocal created

        if await Legislatives.filter(name__iexact=payload.name).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A legislative member named '{payload.name}' already exists.",
            )

        slug = await generate_unique_slug(payload.name, Legislatives)

        async with in_transaction():
            member = await Legislatives.create(
                name=payload.name,
                slug=slug,
                role=payload.role,
                short_bio=payload.short_bio,
                office_contact=payload.office_contact,
                task_executing=payload.task_executing,
                facebook=payload.facebook,
                twitter=payload.twitter,
                instagram=payload.instagram,
                linkedin=payload.linkedin,
                image_url=None,
                image_public_id=None,
            )

            if payload.tenure_start_year:
                await LegislativeTenure.create(
                    legislator=member,
                    start_year=payload.tenure_start_year,
                    end_year=payload.tenure_end_year,
                )

            created = member

    try:
        await lock(f"legislative:create:{payload.name.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create legislative member")

    CLogger.info("Passed creation of the leegislative")
    await invalidate_legislative_caches(cache, slug=created.slug)  # type: ignore
    CLogger.info(f"Legislative '{created.name}' created by {current_user.email}")  # type: ignore

    member_with_tenures = await (
        Legislatives.filter(id=created.id) # type: ignore
        .prefetch_related("tenures")
        .get()
    )
    data = LegislativeWithTenuresRead.model_validate(member_with_tenures).model_dump(mode="json")
    return APIResponse.created(
        data=data,
        message="Legislative member created. Use POST /{id}/image to upload a profile photo.",
    )


# ---------------------------------------------------------------------------
# Upload / replace profile image — multipart, file only
# ---------------------------------------------------------------------------

@router.post(
    "/{legislative_id}/image",
    response_model=APIResponse[LegislativeRead],
    summary="Upload or replace a legislative member's profile photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Image queued for upload"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def upload_legislative_image(
    request: Request,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    legislative_id: UUID = Path(..., description="UUID of the legislative member"),
    image: UploadFile = File(..., description="Profile photo. Must be an image (jpeg, png, webp, gif)."),
):
    """
    Upload or replace the profile photo for a legislative member.

    **Request format:** `multipart/form-data`
    ```
    image: <file>
    ```

    **Flow:**
    1. File is validated as an image by `Content-Type`.
    2. Saved locally — the member record is updated with a temp URL immediately.
    3. If the member already has a Cloudinary asset (`image_public_id` set),
       a `delete_cloudinary_asset` job is enqueued to remove the old asset.
    4. An `upload_to_cloudinary` ARQ job uploads the new file to Cloudinary
       under `onna/legislatives/`, writes back `image_url` and `image_public_id`,
       and busts the cache immediately on completion.

    The response returns the member record with the temp URL. The final signed
    Cloudinary URL is served on the next `GET /{slug}` request after the worker
    completes — no polling required.

    **Permissions:** Staff, Moderator, Admin
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Must be an image.")

    old_public_id: Optional[str] = None
    updated: Legislatives | None = None

    async def _upload():
        nonlocal old_public_id, updated

        member = await Legislatives.get_or_none(id=legislative_id).select_for_update()  # type: ignore
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        # Capture existing public_id for cleanup after lock releases
        if member.image_public_id:
            old_public_id = member.image_public_id

        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )

        member.image_url = temp_url
        member.image_public_id = ""  # cleared until worker writes the real one
        await member.save(update_fields=["image_url", "image_public_id"])

        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/legislatives",
            model=Legislatives,
            lookup_field="id",
            lookup_value=member.id,
            image_field="image_url",
            public_id_field="image_public_id",
            invalidate_keys=[
                f"legislative:{member.slug}",
                f"legislative:{member.id}",
            ],
            invalidate_tags=["legislatives", "legislative-list", "past-leaders"],
        )

        updated = member

    try:
        await lock(f"legislative:image:{legislative_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative image upload failed for {legislative_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to upload image")

    # Delete old Cloudinary asset outside the lock — best-effort
    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset",
                public_id=old_public_id,
                resource_type="image",
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_legislative_caches(cache, legislative_id=legislative_id, slug=updated.slug)  # type: ignore
    CLogger.info(f"Image queued for legislative {legislative_id} by {current_user.email}")

    data = LegislativeRead.model_validate(updated).model_dump(mode="json")
    _sign_image(data)  # sign if already uploaded (e.g. replace flow where public_id was non-empty)
    return APIResponse.created(
        data=data,
        message="Profile photo uploading in the background.",
    )


# ---------------------------------------------------------------------------
# Delete profile image
# ---------------------------------------------------------------------------

@router.delete(
    "/{legislative_id}/image",
    response_model=APIResponse[None],
    summary="Remove a legislative member's profile photo",
    responses={
        200: {"description": "Image removed"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member not found or has no image"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_legislative_image(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    legislative_id: UUID = Path(..., description="UUID of the legislative member"),
):
    """
    Remove the profile photo from a legislative member record.

    The `image_url` and `image_public_id` fields are cleared immediately.
    If the image was uploaded to Cloudinary, a `delete_cloudinary_asset`
    ARQ job is enqueued — best-effort cleanup.

    **No body required.**

    **Permissions:** Staff, Moderator, Admin
    """
    public_id_to_delete: Optional[str] = None
    member_slug: Optional[str] = None

    async def _delete():
        nonlocal public_id_to_delete, member_slug

        member = await Legislatives.get_or_none(id=legislative_id).select_for_update()  # type: ignore
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        if not member.image_url and not member.image_public_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This member does not have a profile photo.",
            )

        if member.image_public_id:
            public_id_to_delete = member.image_public_id

        member_slug = member.slug
        member.image_url = None
        member.image_public_id = None
        await member.save(update_fields=["image_url", "image_public_id"])

    try:
        await lock(f"legislative:image:{legislative_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative image deletion failed for {legislative_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove image")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset",
                public_id=public_id_to_delete,
                resource_type="image",
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_legislative_caches(cache, legislative_id=legislative_id, slug=member_slug)
    CLogger.info(f"Image removed from legislative {legislative_id} by {current_user.email}")
    return APIResponse.no_content(message="Profile photo removed successfully")


# ---------------------------------------------------------------------------
# Update — JSON body, no file
# ---------------------------------------------------------------------------

@router.patch(
    "/{slug}",
    response_model=APIResponse[LegislativeWithTenuresRead],
    summary="Update a legislative member",
    responses={
        200: {"description": "Member updated"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_legislative(
    payload: LegislativeUpdate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the member to update"),
):
    """
    Partially update a legislative member's profile fields.

    **Body:** `application/json` — include only the fields to change.
    ```json
    {
      "role": "Senate President",
      "task_executing": "Finance Committee"
    }
    ```

    If `name` changes, `slug` is auto-regenerated.
    To upload or replace the profile photo use `POST /{id}/image`.
    To manage tenures use the `/{slug}/tenures` sub-endpoints.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Legislatives | None = None
    old_slug: str = slug
    CLogger.info(f"Payload: {payload}")

    async def _update():
        nonlocal updated, old_slug

        member = await Legislatives.get_or_none(slug=slug).select_for_update()  # type: ignore
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        update_data = payload.model_dump(exclude_unset=True)

        if "name" in update_data and update_data["name"] != member.name:
            update_data["slug"] = await generate_unique_slug(
                update_data["name"], Legislatives, exclude_slug=member.slug
            )

        if update_data:
            for key, value in update_data.items():
                setattr(member, key, value)
            await member.save()

        updated = member

    try:
        await lock(f"legislative:update:{slug}", _update, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative update failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to update member")

    await invalidate_legislative_caches(cache, legislative_id=updated.id, slug=old_slug)  # type: ignore
    if updated and updated.slug != old_slug:  # type: ignore
        await invalidate_legislative_caches(cache, slug=updated.slug)  # type: ignore

    CLogger.info(f"Legislative '{slug}' updated by {current_user.email}")

    member_with_tenures = await (
        Legislatives.filter(id=updated.id) # type: ignore
        .prefetch_related("tenures")
        .get()
    )
    data = LegislativeWithTenuresRead.model_validate(member_with_tenures).model_dump(mode="json")
    _sign_image(data)
    return APIResponse.ok(data=data, message="Member updated successfully")


# ---------------------------------------------------------------------------
# Delete member
# ---------------------------------------------------------------------------

@router.delete(
    "/{slug}",
    response_model=APIResponse[None],
    summary="Delete a legislative member",
    responses={
        200: {"description": "Member deleted"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_legislative(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(..., description="URL slug of the member to delete"),
):
    """
    Permanently delete a legislative member and all their tenure records
    (via FK CASCADE).

    Cloudinary asset is queued for deletion if present.

    **Tip:** To retire a member without deleting them, close their most recent
    tenure by setting `end_year` via `PATCH /{slug}/tenures/{id}`.

    **No body required.**

    **Permissions:** Staff, Moderator, Admin
    """
    public_id_to_delete: Optional[str] = None
    member_id: Optional[UUID] = None

    async def _delete():
        nonlocal public_id_to_delete, member_id

        member = await Legislatives.get_or_none(slug=slug).select_for_update()  # type: ignore
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        if member.image_public_id:
            public_id_to_delete = member.image_public_id
        member_id = member.id
        await member.delete()

    try:
        await lock(f"legislative:delete:{slug}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Legislative deletion failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete member")

    if public_id_to_delete:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_legislative_caches(cache, legislative_id=member_id, slug=slug)
    CLogger.info(f"Legislative '{slug}' deleted by {current_user.email}")
    return APIResponse.no_content(message="Legislative member deleted successfully")


# ===========================================================================
# Tenure sub-resource — all JSON body
# ===========================================================================

@router.get(
    "/{slug}/tenures",
    response_model=APIResponse[List[LegislativeTenureRead]],
    summary="List tenures for a legislative member",
    responses={
        200: {"description": "Tenures retrieved"},
        404: {"description": "Member not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_tenures(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the legislative member"),
):
    """
    Retrieve all tenure records for a member, ordered by `start_year` descending.

    Cached for 30 minutes under the member's cache tag.

    **Permissions:** Public
    """
    async def _fetch():
        member = await Legislatives.get_or_none(slug=slug)
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
        tenures = await LegislativeTenure.filter(legislator=member).order_by("-start_year").all()
        return [LegislativeTenureRead.model_validate(t).model_dump(mode="json") for t in tenures]

    try:
        data = await cache.cache_data(
            key=f"legislative:{slug}:tenures",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["legislatives", f"legislative:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tenures fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve tenures")

    return APIResponse.ok(data=data, message="Tenures retrieved successfully")


@router.post(
    "/{slug}/tenures",
    response_model=APIResponse[LegislativeTenureRead],
    summary="Add a tenure to a legislative member",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Tenure added"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def add_tenure(
    payload: LegislativeTenureCreate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the legislative member"),
):
    """
    Add a new tenure record to a legislative member.

    **Body:** `application/json`
    ```json
    { "start_year": 2023, "end_year": 2027 }
    ```

    `end_year` is optional — omit it if the member is currently serving.

    **Permissions:** Staff, Moderator, Admin
    """
    created_tenure: LegislativeTenure | None = None

    async def _add():
        nonlocal created_tenure
        member = await Legislatives.get_or_none(slug=slug)
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
        created_tenure = await LegislativeTenure.create(
            legislator=member,
            start_year=payload.start_year,
            end_year=payload.end_year,
        )

    try:
        await lock(f"legislative:tenure:add:{slug}", _add, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Add tenure failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to add tenure")

    await invalidate_legislative_caches(cache, slug=slug)
    CLogger.info(f"Tenure {payload.start_year}–{payload.end_year or 'present'} added to '{slug}' by {current_user.email}")
    return APIResponse.created(
        data=LegislativeTenureRead.model_validate(created_tenure),
        message="Tenure added successfully",
    )


@router.patch(
    "/{slug}/tenures/{tenure_id}",
    response_model=APIResponse[LegislativeTenureRead],
    summary="Update a tenure record",
    responses={
        200: {"description": "Tenure updated"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member or tenure not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_tenure(
    payload: LegislativeTenureUpdate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the legislative member"),
    tenure_id: UUID = Path(..., description="UUID of the tenure record to update"),
):
    """
    Update a specific tenure record.

    **Body:** `application/json` — include only the fields to change.
    ```json
    { "end_year": 2026 }
    ```

    **To retire a member:** Set `end_year` to the year their term ended.
    Once all tenures are closed, the member moves from the active list to
    the hall of past leaders — no deletion required.

    **Permissions:** Staff, Moderator, Admin
    """
    updated_tenure: LegislativeTenure | None = None

    async def _update():
        nonlocal updated_tenure
        member = await Legislatives.get_or_none(slug=slug)
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        # Single query — validates tenure belongs to this member
        tenure = await (
            LegislativeTenure.filter(id=tenure_id, legislator=member)
            .select_for_update()
            .get_or_none()
        )
        if not tenure:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenure not found")

        update_data = payload.model_dump(exclude_unset=True)
        for key, value in update_data.items():
            setattr(tenure, key, value)
        await tenure.save()
        updated_tenure = tenure

    try:
        await lock(f"legislative:tenure:update:{tenure_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tenure update failed for '{slug}' tenure {tenure_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update tenure")

    await invalidate_legislative_caches(cache, slug=slug)
    CLogger.info(f"Tenure {tenure_id} updated on '{slug}' by {current_user.email}")
    return APIResponse.ok(
        data=LegislativeTenureRead.model_validate(updated_tenure),
        message="Tenure updated successfully",
    )


@router.delete(
    "/{slug}/tenures/{tenure_id}",
    response_model=APIResponse[None],
    summary="Delete a tenure record",
    responses={
        200: {"description": "Tenure deleted"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Member or tenure not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_tenure(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the legislative member"),
    tenure_id: UUID = Path(..., description="UUID of the tenure record to delete"),
):
    """
    Permanently delete a specific tenure record.

    **Prefer setting `end_year`** over deleting — closing a tenure preserves
    the historical record in the hall of past leaders.

    **No body required.**

    **Permissions:** Staff, Moderator, Admin
    """
    async def _delete():
        member = await Legislatives.get_or_none(slug=slug)
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
        tenure = await LegislativeTenure.filter(id=tenure_id, legislator=member).get_or_none()
        if not tenure:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenure not found")
        await tenure.delete()

    try:
        await lock(f"legislative:tenure:delete:{tenure_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Tenure delete failed for '{slug}' tenure {tenure_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete tenure")

    await invalidate_legislative_caches(cache, slug=slug)
    CLogger.info(f"Tenure {tenure_id} deleted from '{slug}' by {current_user.email}")
    return APIResponse.no_content(message="Tenure deleted successfully")
