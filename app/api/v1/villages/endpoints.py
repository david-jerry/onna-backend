"""
app/api/routers/villages.py

Endpoint / content-type map:
─────────────────────────────────────────────────────────────────────────────
Village CRUD:
  GET    /                            query params  — public, paginated list
  GET    /{slug}                      —             — public, full detail
  POST   /                            JSON body     — staff only
  PATCH  /{slug}                      JSON body     — staff only
  DELETE /{slug}                      —             — staff only
  POST   /{village_id}/image          multipart     — staff only
  DELETE /{village_id}/image          —             — staff only

Culture sub-resource:
  GET    /{slug}/cultures                    —
  POST   /{slug}/cultures                    JSON body
  PATCH  /{slug}/cultures/{id}               JSON body
  DELETE /{slug}/cultures/{id}               —
  POST   /{slug}/cultures/{id}/image         multipart
  DELETE /{slug}/cultures/{id}/image         —

Landmark sub-resource:
  GET    /{slug}/landmarks                   —
  POST   /{slug}/landmarks                   JSON body
  PATCH  /{slug}/landmarks/{id}              JSON body
  DELETE /{slug}/landmarks/{id}              —
  POST   /{slug}/landmarks/{id}/image        multipart
  DELETE /{slug}/landmarks/{id}/image        —

ProminentPersons sub-resource:
  GET    /{slug}/prominent-persons           —
  POST   /{slug}/prominent-persons           JSON body
  PATCH  /{slug}/prominent-persons/{id}      JSON body
  DELETE /{slug}/prominent-persons/{id}      —
  POST   /{slug}/prominent-persons/{id}/image  multipart
  DELETE /{slug}/prominent-persons/{id}/image  —

NaturalResources sub-resource:
  GET    /{slug}/natural-resources           —
  POST   /{slug}/natural-resources           JSON body
  PATCH  /{slug}/natural-resources/{id}      JSON body
  DELETE /{slug}/natural-resources/{id}      —
  POST   /{slug}/natural-resources/{id}/image  multipart
  DELETE /{slug}/natural-resources/{id}/image  —

CurrentLeader sub-resource (one-to-one — no list endpoint):
  GET    /{slug}/leader                      —
  POST   /{slug}/leader                      JSON body
  PATCH  /{slug}/leader                      JSON body
  DELETE /{slug}/leader                      —
  POST   /{slug}/leader/image                multipart
  DELETE /{slug}/leader/image                —
─────────────────────────────────────────────────────────────────────────────
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Path, Query, Request, UploadFile, status

from app.core.logging import CLogger
from app.dependencies.user_session import StaffDep
from app.dependencies.redis_dependency import CacheDep, WorkerPoolDep
from app.dependencies.lock_dependency import LockDep
from app.models.villages import (
    Culture, CurrentLeader, Landmark,
    NaturalResources, ProminentPersons, Village,
)
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.village_response import (
    CultureCreate, CultureRead, CultureUpdate,
    CurrentLeaderCreate, CurrentLeaderRead, CurrentLeaderUpdate,
    LandmarkCreate, LandmarkRead, LandmarkUpdate,
    NaturalResourceCreate, NaturalResourceRead, NaturalResourceUpdate,
    ProminentPersonCreate, ProminentPersonRead, ProminentPersonUpdate,
    VillageCreate, VillageRead, VillageUpdate, VillageWithRelationsRead,
)
from app.invalidators.village_invalidators import (
    invalidate_village_caches,
    invalidate_village_child_caches,
)
from app.services.temp_file_storage import storage_service
from app.utils.slugify import generate_unique_slug
from app.worker.arq_worker import generate_signed_url

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sign(data: dict) -> dict:
    """
    Replace image_url with a fresh signed Cloudinary delivery URL.
    Falls back to the stored URL (temp or None) when image_public_id is not
    yet set — e.g. while the ARQ worker is still processing the upload.
    """
    public_id = data.get("image_public_id")
    if public_id:
        data["image"] = generate_signed_url(public_id, expiry_seconds=3600)
    return data


def _sign_list(items: list) -> list:
    return [_sign(item) if isinstance(item, dict) else item for item in items]


async def _get_village_or_404(slug: str) -> Village:
    village = await Village.filter(slug=slug).get_or_none()
    if not village:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")
    return village


# ===========================================================================
# Village CRUD
# ===========================================================================

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[VillageRead]],
    summary="List villages",
    responses={
        200: {"description": "Villages retrieved successfully"},
        500: {"description": "Internal server error"},
    },
)
async def list_villages(
    cache: CacheDep,
    cursor: Optional[str] = Query(
        None,
        description="ISO datetime cursor for forward pagination. Pass `next_cursor` from the previous response.",
        example="2026-03-01T12:34:56.789Z",
    ),
    limit: int = Query(20, ge=1, le=100, description="Items per page. Min 1, max 100."),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on village name."),
    published: Optional[bool] = Query(None, description="`true` → published only. `false` → drafts only."),
):
    """
    Cursor-paginated list of villages. Returns flat `VillageRead` — no child
    relations embedded. Use `GET /{slug}` for the full village with all relations.

    **Permissions:** Public
    """
    extra_filters: dict = {}
    if search:
        extra_filters["name__icontains"] = search
    if published is not None:
        extra_filters["is_published"] = published

    result = await get_paginated_results(
        model=Village,
        schema_class=VillageRead,
        cache=cache,
        cache_prefix="villages:list",
        cursor=cursor,
        limit=limit,
        order_by="name",
        extra_filters=extra_filters or None,
        cache_expiration=1800,
        cache_tags=["villages", "village-list"],
    )
    for item in result.data or []:
        if isinstance(item, dict):
            _sign(item)
    return result


@router.get(
    "/{slug}",
    response_model=APIResponse[VillageWithRelationsRead],
    summary="Get a village with all relations",
    responses={
        200: {"description": "Village retrieved successfully"},
        404: {"description": "Village not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_village(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the village"),
):
    """
    Retrieve a single village including cultures, landmarks, prominent persons,
    natural resources, and the current leader.

    Cached for 30 minutes. Busted on any write to the village or any of its
    child records, and by the ARQ worker immediately after each image upload.

    **Permissions:** Public
    """
    async def _fetch():
        village = await (
            Village.filter(slug=slug)
            .prefetch_related(
                "cultures",
                "landmarks",
                "prominent_persons",
                "natural_resources",
                "current_leader",
            )
            .get_or_none()
        )
        if not village:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")
        return VillageWithRelationsRead.model_validate(village).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"village:{slug}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve village")

    _sign(data)
    for child_key in ("cultures", "landmarks", "prominent_persons", "natural_resources"):
        data[child_key] = _sign_list(data.get(child_key, []))
    if data.get("current_leader"):
        _sign(data["current_leader"])

    return APIResponse.ok(data=data, message="Village retrieved successfully")


@router.post(
    "/",
    response_model=APIResponse[VillageRead],
    summary="Create a village",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Village created successfully"},
        401: {"description": "Unauthorized — staff session required"},
        409: {"description": "A village with this name already exists"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_village(
    payload: VillageCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new village record.

    **Body:** `application/json`

    Upload the cover photo afterwards via `POST /{id}/image`.

    **Permissions:** Staff, Admin
    """
    created: Village | None = None

    async def _create():
        nonlocal created
        if await Village.filter(name__iexact=payload.name).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A village with this name already exists.",
            )
        slug = await generate_unique_slug(payload.name, Village)
        created = await Village.create(
            name=payload.name,
            slug=slug,
            population=payload.population,
            established=payload.established,
            brief_history=payload.brief_history,
            spirituality=payload.spirituality,
            is_published=payload.is_published,
        )

    try:
        await lock(f"village:create:{payload.name.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create village")

    await invalidate_village_caches(cache)
    CLogger.info(f"Village '{created.name}' created by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=VillageRead.model_validate(created),
        message="Village created. Use POST /{id}/image to upload a cover photo.",
    )


@router.patch(
    "/{slug}",
    response_model=APIResponse[VillageRead],
    summary="Update a village",
    responses={
        200: {"description": "Village updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_village(
    payload: VillageUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the village to update"),
):
    """
    Partially update a village's text fields.

    **Body:** `application/json` — include only the fields to change.
    If `name` changes, `slug` is auto-regenerated.

    **Permissions:** Staff, Admin
    """
    updated: Village | None = None
    old_slug = slug

    async def _update():
        nonlocal updated, old_slug
        village = await Village.filter(slug=slug).select_for_update().get_or_none()
        if not village:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")
        update_data = payload.model_dump(exclude_unset=True)
        if "name" in update_data and update_data["name"] != village.name:
            update_data["slug"] = await generate_unique_slug(
                update_data["name"], Village, exclude_slug=village.slug
            )
        for k, v in update_data.items():
            setattr(village, k, v)
        await village.save()
        updated = village

    try:
        await lock(f"village:update:{slug}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village update failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to update village")

    await invalidate_village_caches(cache, slug=old_slug)
    if updated and updated.slug != old_slug:  # type: ignore
        await invalidate_village_caches(cache, slug=updated.slug)  # type: ignore

    CLogger.info(f"Village '{slug}' updated by {staff_user.email}")
    data = VillageRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Village updated successfully")


@router.delete(
    "/{slug}",
    response_model=APIResponse[None],
    summary="Delete a village",
    responses={
        200: {"description": "Village deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_village(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(..., description="URL slug of the village to delete"),
):
    """
    Permanently delete a village and all child records via CASCADE.
    All Cloudinary assets across the village and its children are queued for deletion.

    **No body required.**

    **Permissions:** Staff, Admin
    """
    public_ids: list[str] = []

    async def _delete():
        nonlocal public_ids
        village = await (
            Village.filter(slug=slug)
            .prefetch_related(
                "cultures",
                "landmarks",
                "prominent_persons",
                "natural_resources",
            )
            .select_for_update()
            .get_or_none()
        )
        if not village:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")

        # Collect village cover photo
        if village.image_public_id:
            public_ids.append(village.image_public_id)

        # Each prefetched reverse relation is resolved into a list after prefetch_related —
        # access via ._prefetched_objects_cache or re-query each collection explicitly.
        # The safest pattern is to query each child model directly using the village FK.
        cultures = await Culture.filter(village=village).all()
        landmarks = await Landmark.filter(village=village).all()
        persons = await ProminentPersons.filter(village=village).all()
        resources = await NaturalResources.filter(village=village).all()
        leader = await CurrentLeader.filter(village=village).get_or_none()

        for child in (*cultures, *landmarks, *persons, *resources):
            if child.image_public_id:
                public_ids.append(child.image_public_id)

        if leader and leader.image_public_id:
            public_ids.append(leader.image_public_id)

        await village.delete()

    try:
        await lock(f"village:delete:{slug}", _delete, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village deletion failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete village")

    for pid in public_ids:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=pid, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {pid}: {exc}")

    await invalidate_village_caches(cache, slug=slug)
    CLogger.info(
        f"Village '{slug}' deleted by {staff_user.email}. "
        f"{len(public_ids)} Cloudinary asset(s) queued for deletion."
    )
    return APIResponse.no_content(message="Village deleted successfully")


# ---------------------------------------------------------------------------
# Village image — dedicated multipart endpoint
# ---------------------------------------------------------------------------

@router.post(
    "/{village_id}/image",
    response_model=APIResponse[VillageRead],
    summary="Upload or replace the village cover photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Cover photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_village_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    village_id: UUID = Path(..., description="UUID of the village"),
    image: UploadFile = File(..., description="Cover photo. Must be an image (jpeg, png, webp, gif)."),
):
    """
    Upload or replace the village cover photo.

    **Request format:** `multipart/form-data` — `image` field only.

    A temp URL is written immediately so the frontend has something to display.
    The ARQ worker uploads to Cloudinary, writes back the final URL, and busts
    the cache on completion — no polling required.

    **Permissions:** Staff, Admin
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Must be an image.")

    old_public_id: str | None = None
    updated: Village | None = None

    async def _upload():
        nonlocal old_public_id, updated
        village = await Village.filter(id=village_id).select_for_update().get_or_none()
        if not village:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")
        if village.image_public_id:
            old_public_id = village.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        village.image = temp_url
        village.image_public_id = ""
        await village.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages",
            model=Village,
            lookup_field="id",
            lookup_value=village.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{village.slug}"],
            invalidate_tags=["villages", "village-list"],
        )

        updated = village

    try:
        await lock(f"village:image:{village_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village image upload failed for {village_id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_caches(cache, slug=updated.slug)  # type: ignore
    data = VillageRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Cover photo uploading in the background.")


@router.delete(
    "/{village_id}/image",
    response_model=APIResponse[None],
    summary="Remove the village cover photo",
    responses={
        200: {"description": "Cover photo removed"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found or has no cover photo"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_village_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    village_id: UUID = Path(..., description="UUID of the village"),
):
    """
    Remove the village cover photo from the record and queue Cloudinary cleanup.

    **No body required.**

    **Permissions:** Staff, Admin
    """
    public_id_to_delete: str | None = None
    village_slug: str | None = None

    async def _delete():
        nonlocal public_id_to_delete, village_slug
        village = await Village.filter(id=village_id).select_for_update().get_or_none()
        if not village:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village not found")
        if not village.image and not village.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Village has no cover photo.")
        if village.image_public_id:
            public_id_to_delete = village.image_public_id
        village_slug = village.slug
        village.image = None
        village.image_public_id = None
        await village.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:image:{village_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Village image deletion failed for {village_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove cover photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    if village_slug:
        await invalidate_village_caches(cache, slug=village_slug)
    return APIResponse.no_content(message="Cover photo removed successfully.")


# ===========================================================================
# Culture sub-resource
# ===========================================================================

@router.get(
    "/{slug}/cultures",
    response_model=APIResponse[List[CultureRead]],
    summary="List cultures for a village",
    responses={
        200: {"description": "Cultures retrieved successfully"},
        404: {"description": "Village not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_cultures(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the village"),
):
    """
    List all culture records for a village, ordered alphabetically by title.

    Cached separately under `village:{slug}:cultures`.

    **Permissions:** Public
    """
    async def _fetch():
        village = await _get_village_or_404(slug)
        items = await Culture.filter(village=village).order_by("title").all()
        return [CultureRead.model_validate(c).model_dump(mode="json") for c in items]

    try:
        data = await cache.cache_data(
            key=f"village:{slug}:cultures",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Cultures fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve cultures")
    return APIResponse.ok(data=_sign_list(data), message="Cultures retrieved successfully")


@router.post(
    "/{slug}/cultures",
    response_model=APIResponse[CultureRead],
    summary="Add a culture to a village",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Culture added successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_culture(
    payload: CultureCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Add a culture record to a village.

    **Body:** `application/json`

    Upload the photo afterwards via `POST /{slug}/cultures/{id}/image`.

    **Permissions:** Staff, Admin
    """
    created: Culture | None = None

    async def _create():
        nonlocal created
        village = await _get_village_or_404(slug)
        created = await Culture.create(
            village=village,
            title=payload.title,
            description=payload.description,
        )

    try:
        await lock(f"village:culture:create:{slug}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Culture creation failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to create culture")

    await invalidate_village_child_caches(cache, slug, "cultures")
    CLogger.info(f"Culture '{created.title}' added to village '{slug}' by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=CultureRead.model_validate(created),
        message="Culture added. Use POST /{slug}/cultures/{id}/image to upload a photo.",
    )


@router.patch(
    "/{slug}/cultures/{culture_id}",
    response_model=APIResponse[CultureRead],
    summary="Update a culture",
    responses={
        200: {"description": "Culture updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Culture not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_culture(
    payload: CultureUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
    culture_id: UUID = Path(..., description="UUID of the culture record to update"),
):
    """
    Update a culture record's text fields.

    **Body:** `application/json` — include only the fields to change.

    **Permissions:** Staff, Admin
    """
    updated: Culture | None = None

    async def _update():
        nonlocal updated
        # village__slug validates ownership in a single query — no separate village fetch needed
        culture = await (
            Culture.filter(id=culture_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not culture:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Culture not found")
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(culture, k, v)
        await culture.save()
        updated = culture

    try:
        await lock(f"village:culture:update:{culture_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Culture update failed for {culture_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update culture")

    await invalidate_village_child_caches(cache, slug, "cultures")
    data = CultureRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Culture updated successfully")


@router.delete(
    "/{slug}/cultures/{culture_id}",
    response_model=APIResponse[None],
    summary="Delete a culture",
    responses={
        200: {"description": "Culture deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Culture not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_culture(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    culture_id: UUID = Path(..., description="UUID of the culture to delete"),
):
    """
    Delete a culture record. Queues Cloudinary asset for deletion if present.

    **No body required.**

    **Permissions:** Staff, Admin
    """
    public_id: str | None = None

    async def _delete():
        nonlocal public_id
        culture = await Culture.filter(id=culture_id, village__slug=slug).get_or_none()
        if not culture:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Culture not found")
        if culture.image_public_id:
            public_id = culture.image_public_id
        await culture.delete()

    try:
        await lock(f"village:culture:delete:{culture_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Culture deletion failed for {culture_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete culture")

    if public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "cultures")
    CLogger.info(f"Culture {culture_id} deleted from village '{slug}' by {staff_user.email}")
    return APIResponse.no_content(message="Culture deleted successfully")


@router.post(
    "/{slug}/cultures/{culture_id}/image",
    response_model=APIResponse[CultureRead],
    summary="Upload or replace culture photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Culture not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_culture_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    culture_id: UUID = Path(...),
    image: UploadFile = File(..., description="Culture photo. Must be an image."),
):
    """
    Upload or replace the photo for a culture record.

    **Request format:** `multipart/form-data` — `image` field only.

    **Permissions:** Staff, Admin
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    old_public_id: str | None = None
    updated: Culture | None = None

    async def _upload():
        nonlocal old_public_id, updated
        culture = await (
            Culture.filter(id=culture_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not culture:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Culture not found")
        if culture.image_public_id:
            old_public_id = culture.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        culture.image = temp_url
        culture.image_public_id = ""
        await culture.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages/cultures",
            model=Culture,
            lookup_field="id",
            lookup_value=culture.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{slug}:cultures", f"village:{slug}"],
            invalidate_tags=["villages", "village-list"],
        )
        updated = culture

    try:
        await lock(f"village:culture:image:{culture_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Culture image upload failed for {culture_id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "cultures")
    data = CultureRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Culture photo uploading in the background.")


@router.delete(
    "/{slug}/cultures/{culture_id}/image",
    response_model=APIResponse[None],
    summary="Remove culture photo",
    responses={
        200: {"description": "Photo removed"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Culture not found or has no photo"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_culture_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    culture_id: UUID = Path(...),
):
    """Remove the culture photo. **Permissions:** Staff, Admin"""
    public_id_to_delete: str | None = None

    async def _delete():
        nonlocal public_id_to_delete
        culture = await (
            Culture.filter(id=culture_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not culture:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Culture not found")
        if not culture.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Culture has no photo.")
        public_id_to_delete = culture.image_public_id
        culture.image = None
        culture.image_public_id = None
        await culture.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:culture:image:{culture_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Culture image deletion failed for {culture_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_village_child_caches(cache, slug, "cultures")
    return APIResponse.no_content(message="Culture photo removed.")


# ===========================================================================
# Landmark sub-resource
# ===========================================================================

@router.get(
    "/{slug}/landmarks",
    response_model=APIResponse[List[LandmarkRead]],
    summary="List landmarks for a village",
    responses={
        200: {"description": "Landmarks retrieved successfully"},
        404: {"description": "Village not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_landmarks(
    cache: CacheDep,
    slug: str = Path(...),
):
    """List all landmark records for a village, alphabetically by title. **Permissions:** Public"""
    async def _fetch():
        village = await _get_village_or_404(slug)
        items = await Landmark.filter(village=village).order_by("title").all()
        return [LandmarkRead.model_validate(i).model_dump(mode="json") for i in items]

    try:
        data = await cache.cache_data(
            key=f"village:{slug}:landmarks",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmarks fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve landmarks")
    return APIResponse.ok(data=_sign_list(data), message="Landmarks retrieved successfully")


@router.post(
    "/{slug}/landmarks",
    response_model=APIResponse[LandmarkRead],
    summary="Add a landmark to a village",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Landmark added successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_landmark(
    payload: LandmarkCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Add a landmark record to a village.

    **Body:** `application/json`

    Upload the photo afterwards via `POST /{slug}/landmarks/{id}/image`.

    **Permissions:** Staff, Admin
    """
    created: Landmark | None = None

    async def _create():
        nonlocal created
        village = await _get_village_or_404(slug)
        created = await Landmark.create(
            village=village,
            title=payload.title,
            description=payload.description,
        )

    try:
        await lock(f"village:landmark:create:{slug}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmark creation failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to create landmark")

    await invalidate_village_child_caches(cache, slug, "landmarks")
    CLogger.info(f"Landmark '{created.title}' added to village '{slug}' by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=LandmarkRead.model_validate(created),
        message="Landmark added. Use POST /{slug}/landmarks/{id}/image to upload a photo.",
    )


@router.patch(
    "/{slug}/landmarks/{landmark_id}",
    response_model=APIResponse[LandmarkRead],
    summary="Update a landmark",
    responses={
        200: {"description": "Landmark updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Landmark not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_landmark(
    payload: LandmarkUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
    landmark_id: UUID = Path(..., description="UUID of the landmark to update"),
):
    """Update a landmark's text fields. **Body:** `application/json` **Permissions:** Staff, Admin"""
    updated: Landmark | None = None

    async def _update():
        nonlocal updated
        item = await (
            Landmark.filter(id=landmark_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Landmark not found")
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(item, k, v)
        await item.save()
        updated = item

    try:
        await lock(f"village:landmark:update:{landmark_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmark update failed for {landmark_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update landmark")

    await invalidate_village_child_caches(cache, slug, "landmarks")
    data = LandmarkRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Landmark updated successfully")


@router.delete(
    "/{slug}/landmarks/{landmark_id}",
    response_model=APIResponse[None],
    summary="Delete a landmark",
    responses={
        200: {"description": "Landmark deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Landmark not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_landmark(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    landmark_id: UUID = Path(..., description="UUID of the landmark to delete"),
):
    """Delete a landmark and queue Cloudinary cleanup. **Permissions:** Staff, Admin"""
    public_id: str | None = None

    async def _delete():
        nonlocal public_id
        item = await Landmark.filter(id=landmark_id, village__slug=slug).get_or_none()
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Landmark not found")
        if item.image_public_id:
            public_id = item.image_public_id
        await item.delete()

    try:
        await lock(f"village:landmark:delete:{landmark_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmark deletion failed for {landmark_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete landmark")

    if public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "landmarks")
    CLogger.info(f"Landmark {landmark_id} deleted from village '{slug}' by {staff_user.email}")
    return APIResponse.no_content(message="Landmark deleted successfully")


@router.post(
    "/{slug}/landmarks/{landmark_id}/image",
    response_model=APIResponse[LandmarkRead],
    summary="Upload or replace landmark photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Landmark not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_landmark_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    landmark_id: UUID = Path(...),
    image: UploadFile = File(...),
):
    """Upload or replace the landmark photo. **Permissions:** Staff, Admin"""
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    old_public_id: str | None = None
    updated: Landmark | None = None

    async def _upload():
        nonlocal old_public_id, updated
        item = await (
            Landmark.filter(id=landmark_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Landmark not found")
        if item.image_public_id:
            old_public_id = item.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        item.image = temp_url
        item.image_public_id = ""
        await item.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages/landmarks",
            model=Landmark,
            lookup_field="id",
            lookup_value=item.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{slug}:landmarks", f"village:{slug}"],
            invalidate_tags=["villages", "village-list"],
        )
        updated = item

    try:
        await lock(f"village:landmark:image:{landmark_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmark image upload failed for {landmark_id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "landmarks")
    data = LandmarkRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Landmark photo uploading in the background.")


@router.delete(
    "/{slug}/landmarks/{landmark_id}/image",
    response_model=APIResponse[None],
    summary="Remove landmark photo",
)
async def delete_landmark_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    landmark_id: UUID = Path(...),
):
    """Remove the landmark photo. **Permissions:** Staff, Admin"""
    public_id_to_delete: str | None = None

    async def _delete():
        nonlocal public_id_to_delete
        item = await (
            Landmark.filter(id=landmark_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Landmark not found")
        if not item.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Landmark has no photo.")
        public_id_to_delete = item.image_public_id
        item.image = None
        item.image_public_id = None
        await item.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:landmark:image:{landmark_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Landmark image deletion failed for {landmark_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_village_child_caches(cache, slug, "landmarks")
    return APIResponse.no_content(message="Landmark photo removed.")


# ===========================================================================
# ProminentPersons sub-resource
# ===========================================================================

@router.get(
    "/{slug}/prominent-persons",
    response_model=APIResponse[List[ProminentPersonRead]],
    summary="List prominent persons for a village",
    responses={
        200: {"description": "Prominent persons retrieved successfully"},
        404: {"description": "Village not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_prominent_persons(
    cache: CacheDep,
    slug: str = Path(...),
):
    """List all prominent persons for a village, alphabetically by name. **Permissions:** Public"""
    async def _fetch():
        village = await _get_village_or_404(slug)
        items = await ProminentPersons.filter(village=village).order_by("name").all()
        return [ProminentPersonRead.model_validate(i).model_dump(mode="json") for i in items]

    try:
        data = await cache.cache_data(
            key=f"village:{slug}:prominent-persons",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent persons fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve prominent persons")
    return APIResponse.ok(data=_sign_list(data), message="Prominent persons retrieved successfully")


@router.post(
    "/{slug}/prominent-persons",
    response_model=APIResponse[ProminentPersonRead],
    summary="Add a prominent person to a village",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Person added successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_prominent_person(
    payload: ProminentPersonCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Add a prominent person record to a village.

    **Body:** `application/json`

    Upload the photo afterwards via `POST /{slug}/prominent-persons/{id}/image`.

    **Permissions:** Staff, Admin
    """
    created: ProminentPersons | None = None

    async def _create():
        nonlocal created
        village = await _get_village_or_404(slug)
        created = await ProminentPersons.create(
            village=village,
            name=payload.name,
            description=payload.description,
        )

    try:
        await lock(f"village:person:create:{slug}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent person creation failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to create prominent person")

    await invalidate_village_child_caches(cache, slug, "prominent-persons")
    CLogger.info(f"Prominent person '{created.name}' added to village '{slug}' by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=ProminentPersonRead.model_validate(created),
        message="Person added. Use POST /{slug}/prominent-persons/{id}/image to upload a photo.",
    )


@router.patch(
    "/{slug}/prominent-persons/{person_id}",
    response_model=APIResponse[ProminentPersonRead],
    summary="Update a prominent person",
    responses={
        200: {"description": "Person updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Prominent person not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_prominent_person(
    payload: ProminentPersonUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
    person_id: UUID = Path(..., description="UUID of the prominent person to update"),
):
    """Update a prominent person's text fields. **Body:** `application/json` **Permissions:** Staff, Admin"""
    updated: ProminentPersons | None = None

    async def _update():
        nonlocal updated
        item = await (
            ProminentPersons.filter(id=person_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prominent person not found")
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(item, k, v)
        await item.save()
        updated = item

    try:
        await lock(f"village:person:update:{person_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent person update failed for {person_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update person")

    await invalidate_village_child_caches(cache, slug, "prominent-persons")
    data = ProminentPersonRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Person updated successfully")


@router.delete(
    "/{slug}/prominent-persons/{person_id}",
    response_model=APIResponse[None],
    summary="Delete a prominent person",
    responses={
        200: {"description": "Person deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Prominent person not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_prominent_person(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    person_id: UUID = Path(..., description="UUID of the prominent person to delete"),
):
    """Delete a prominent person and queue Cloudinary cleanup. **Permissions:** Staff, Admin"""
    public_id: str | None = None

    async def _delete():
        nonlocal public_id
        item = await ProminentPersons.filter(id=person_id, village__slug=slug).get_or_none()
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prominent person not found")
        if item.image_public_id:
            public_id = item.image_public_id
        await item.delete()

    try:
        await lock(f"village:person:delete:{person_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent person deletion failed for {person_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete person")

    if public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "prominent-persons")
    CLogger.info(f"Prominent person {person_id} deleted from village '{slug}' by {staff_user.email}")
    return APIResponse.no_content(message="Person deleted successfully")


@router.post(
    "/{slug}/prominent-persons/{person_id}/image",
    response_model=APIResponse[ProminentPersonRead],
    summary="Upload or replace prominent person photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Prominent person not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_prominent_person_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    person_id: UUID = Path(...),
    image: UploadFile = File(...),
):
    """Upload or replace the prominent person's photo. **Permissions:** Staff, Admin"""
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    old_public_id: str | None = None
    updated: ProminentPersons | None = None

    async def _upload():
        nonlocal old_public_id, updated
        item = await (
            ProminentPersons.filter(id=person_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prominent person not found")
        if item.image_public_id:
            old_public_id = item.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        item.image = temp_url
        item.image_public_id = ""
        await item.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages/persons",
            model=ProminentPersons,
            lookup_field="id",
            lookup_value=item.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{slug}:prominent-persons", f"village:{slug}"],
            invalidate_tags=["villages", "village-list"],
        )
        updated = item

    try:
        await lock(f"village:person:image:{person_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent person image upload failed for {person_id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "prominent-persons")
    data = ProminentPersonRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Photo uploading in the background.")


@router.delete(
    "/{slug}/prominent-persons/{person_id}/image",
    response_model=APIResponse[None],
    summary="Remove prominent person photo",
)
async def delete_prominent_person_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    person_id: UUID = Path(...),
):
    """Remove the prominent person's photo. **Permissions:** Staff, Admin"""
    public_id_to_delete: str | None = None

    async def _delete():
        nonlocal public_id_to_delete
        item = await (
            ProminentPersons.filter(id=person_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prominent person not found")
        if not item.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person has no photo.")
        public_id_to_delete = item.image_public_id
        item.image = None
        item.image_public_id = None
        await item.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:person:image:{person_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Prominent person image deletion failed for {person_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_village_child_caches(cache, slug, "prominent-persons")
    return APIResponse.no_content(message="Photo removed.")


# ===========================================================================
# NaturalResources sub-resource
# ===========================================================================

@router.get(
    "/{slug}/natural-resources",
    response_model=APIResponse[List[NaturalResourceRead]],
    summary="List natural resources for a village",
    responses={
        200: {"description": "Natural resources retrieved successfully"},
        404: {"description": "Village not found"},
        500: {"description": "Internal server error"},
    },
)
async def list_natural_resources(
    cache: CacheDep,
    slug: str = Path(...),
):
    """List all natural resource records for a village, alphabetically. **Permissions:** Public"""
    async def _fetch():
        village = await _get_village_or_404(slug)
        items = await NaturalResources.filter(village=village).order_by("name").all()
        return [NaturalResourceRead.model_validate(i).model_dump(mode="json") for i in items]

    try:
        data = await cache.cache_data(
            key=f"village:{slug}:natural-resources",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resources fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve natural resources")
    return APIResponse.ok(data=_sign_list(data), message="Natural resources retrieved successfully")


@router.post(
    "/{slug}/natural-resources",
    response_model=APIResponse[NaturalResourceRead],
    summary="Add a natural resource to a village",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Resource added successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_natural_resource(
    payload: NaturalResourceCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Add a natural resource record to a village.

    **Body:** `application/json`

    Upload the photo afterwards via `POST /{slug}/natural-resources/{id}/image`.

    **Permissions:** Staff, Admin
    """
    created: NaturalResources | None = None

    async def _create():
        nonlocal created
        village = await _get_village_or_404(slug)
        created = await NaturalResources.create(
            village=village,
            name=payload.name,
            description=payload.description,
        )

    try:
        await lock(f"village:resource:create:{slug}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resource creation failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to create natural resource")

    await invalidate_village_child_caches(cache, slug, "natural-resources")
    CLogger.info(f"Natural resource '{created.name}' added to village '{slug}' by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=NaturalResourceRead.model_validate(created),
        message="Resource added. Use POST /{slug}/natural-resources/{id}/image to upload a photo.",
    )


@router.patch(
    "/{slug}/natural-resources/{resource_id}",
    response_model=APIResponse[NaturalResourceRead],
    summary="Update a natural resource",
    responses={
        200: {"description": "Resource updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Natural resource not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_natural_resource(
    payload: NaturalResourceUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
    resource_id: UUID = Path(..., description="UUID of the natural resource to update"),
):
    """Update a natural resource's text fields. **Body:** `application/json` **Permissions:** Staff, Admin"""
    updated: NaturalResources | None = None

    async def _update():
        nonlocal updated
        item = await (
            NaturalResources.filter(id=resource_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Natural resource not found")
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(item, k, v)
        await item.save()
        updated = item

    try:
        await lock(f"village:resource:update:{resource_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resource update failed for {resource_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update resource")

    await invalidate_village_child_caches(cache, slug, "natural-resources")
    data = NaturalResourceRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Resource updated successfully")


@router.delete(
    "/{slug}/natural-resources/{resource_id}",
    response_model=APIResponse[None],
    summary="Delete a natural resource",
    responses={
        200: {"description": "Resource deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Natural resource not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_natural_resource(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    resource_id: UUID = Path(..., description="UUID of the natural resource to delete"),
):
    """Delete a natural resource and queue Cloudinary cleanup. **Permissions:** Staff, Admin"""
    public_id: str | None = None

    async def _delete():
        nonlocal public_id
        item = await NaturalResources.filter(id=resource_id, village__slug=slug).get_or_none()
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Natural resource not found")
        if item.image_public_id:
            public_id = item.image_public_id
        await item.delete()

    try:
        await lock(f"village:resource:delete:{resource_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resource deletion failed for {resource_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete resource")

    if public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "natural-resources")
    CLogger.info(f"Natural resource {resource_id} deleted from village '{slug}' by {staff_user.email}")
    return APIResponse.no_content(message="Resource deleted successfully")


@router.post(
    "/{slug}/natural-resources/{resource_id}/image",
    response_model=APIResponse[NaturalResourceRead],
    summary="Upload or replace natural resource photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Natural resource not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_natural_resource_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    resource_id: UUID = Path(...),
    image: UploadFile = File(...),
):
    """Upload or replace the natural resource photo. **Permissions:** Staff, Admin"""
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    old_public_id: str | None = None
    updated: NaturalResources | None = None

    async def _upload():
        nonlocal old_public_id, updated
        item = await (
            NaturalResources.filter(id=resource_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Natural resource not found")
        if item.image_public_id:
            old_public_id = item.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        item.image = temp_url
        item.image_public_id = ""
        await item.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages/resources",
            model=NaturalResources,
            lookup_field="id",
            lookup_value=item.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{slug}:natural-resources", f"village:{slug}"],
            invalidate_tags=["villages", "village-list"],
        )
        updated = item

    try:
        await lock(f"village:resource:image:{resource_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resource image upload failed for {resource_id}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "natural-resources")
    data = NaturalResourceRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Photo uploading in the background.")


@router.delete(
    "/{slug}/natural-resources/{resource_id}/image",
    response_model=APIResponse[None],
    summary="Remove natural resource photo",
)
async def delete_natural_resource_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    resource_id: UUID = Path(...),
):
    """Remove the natural resource photo. **Permissions:** Staff, Admin"""
    public_id_to_delete: str | None = None

    async def _delete():
        nonlocal public_id_to_delete
        item = await (
            NaturalResources.filter(id=resource_id, village__slug=slug)
            .select_for_update()
            .get_or_none()
        )
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Natural resource not found")
        if not item.image_public_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource has no photo.")
        public_id_to_delete = item.image_public_id
        item.image = None
        item.image_public_id = None
        await item.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:resource:image:{resource_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Natural resource image deletion failed for {resource_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_village_child_caches(cache, slug, "natural-resources")
    return APIResponse.no_content(message="Photo removed.")


# ===========================================================================
# CurrentLeader sub-resource (one-to-one — no list endpoint)
# ===========================================================================

@router.get(
    "/{slug}/leader",
    response_model=APIResponse[CurrentLeaderRead],
    summary="Get the current village leader",
    responses={
        200: {"description": "Current leader retrieved successfully"},
        404: {"description": "Village not found or no leader set"},
        500: {"description": "Internal server error"},
    },
)
async def get_leader(
    cache: CacheDep,
    slug: str = Path(...),
):
    """
    Retrieve the current leader for a village.

    Returns 404 if no leader has been set. Use `POST /{slug}/leader` to set one.

    **Permissions:** Public
    """
    async def _fetch():
        village = await _get_village_or_404(slug)
        leader = await CurrentLeader.filter(village=village).get_or_none()
        if not leader:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No current leader set for this village.",
            )
        return CurrentLeaderRead.model_validate(leader).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"village:{slug}:leader",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["villages", f"village:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve leader")
    _sign(data)
    return APIResponse.ok(data=data, message="Current leader retrieved successfully")


@router.post(
    "/{slug}/leader",
    response_model=APIResponse[CurrentLeaderRead],
    summary="Set the current village leader",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Leader set successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found"},
        409: {"description": "A leader already exists — use PATCH to update"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_leader(
    payload: CurrentLeaderCreate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Set the current leader for a village.

    Only one leader per village (OneToOneField). Returns 409 if a leader
    already exists — use `PATCH /{slug}/leader` to update the existing record.

    **Body:** `application/json`

    Upload the photo afterwards via `POST /{slug}/leader/image`.

    **Permissions:** Staff, Admin
    """
    created: CurrentLeader | None = None

    async def _create():
        nonlocal created
        village = await _get_village_or_404(slug)
        if await CurrentLeader.filter(village=village).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A leader already exists for this village. Use PATCH /{slug}/leader to update.",
            )
        created = await CurrentLeader.create(
            village=village,
            name=payload.name,
            title=payload.title,
            description=payload.description,
        )

    try:
        await lock(f"village:leader:create:{slug}", _create, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader creation failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to set leader")

    await invalidate_village_child_caches(cache, slug, "leader")
    CLogger.info(f"Leader '{created.name}' set for village '{slug}' by {staff_user.email}")  # type: ignore
    return APIResponse.created(
        data=CurrentLeaderRead.model_validate(created),
        message="Leader set. Use POST /{slug}/leader/image to upload a photo.",
    )


@router.patch(
    "/{slug}/leader",
    response_model=APIResponse[CurrentLeaderRead],
    summary="Update the current village leader",
    responses={
        200: {"description": "Leader updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found or no leader set"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_leader(
    payload: CurrentLeaderUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(...),
):
    """
    Update the current leader's text fields.

    **Body:** `application/json` — include only the fields to change.

    **Permissions:** Staff, Admin
    """
    updated: CurrentLeader | None = None

    async def _update():
        nonlocal updated
        village = await _get_village_or_404(slug)
        leader = await CurrentLeader.filter(village=village).select_for_update().get_or_none()
        if not leader:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No leader set for this village.",
            )
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(leader, k, v)
        await leader.save()
        updated = leader

    try:
        await lock(f"village:leader:update:{slug}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader update failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to update leader")

    await invalidate_village_child_caches(cache, slug, "leader")
    CLogger.info(f"Leader updated for village '{slug}' by {staff_user.email}")
    data = CurrentLeaderRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.ok(data=data, message="Leader updated successfully")


@router.delete(
    "/{slug}/leader",
    response_model=APIResponse[None],
    summary="Remove the current village leader",
    responses={
        200: {"description": "Leader removed successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found or no leader set"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_leader(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
):
    """
    Delete the current leader record for a village.
    Queues Cloudinary asset for deletion if a photo is present.

    **No body required.**

    **Permissions:** Staff, Admin
    """
    public_id: str | None = None

    async def _delete():
        nonlocal public_id
        village = await _get_village_or_404(slug)
        leader = await CurrentLeader.filter(village=village).get_or_none()
        if not leader:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No leader set for this village.",
            )
        if leader.image_public_id:
            public_id = leader.image_public_id
        await leader.delete()

    try:
        await lock(f"village:leader:delete:{slug}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader deletion failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete leader")

    if public_id:
        try:
            await worker.enqueue_job("delete_cloudinary_asset", public_id=public_id, resource_type="image")
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "leader")
    CLogger.info(f"Leader removed from village '{slug}' by {staff_user.email}")
    return APIResponse.no_content(message="Leader removed successfully")


@router.post(
    "/{slug}/leader/image",
    response_model=APIResponse[CurrentLeaderRead],
    summary="Upload or replace the leader photo",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Photo uploading in the background"},
        400: {"description": "Invalid file type"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found or no leader set"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Processing failed"},
    },
)
async def upload_leader_image(
    request: Request,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
    image: UploadFile = File(..., description="Leader photo. Must be an image."),
):
    """
    Upload or replace the current leader's photo.

    **Request format:** `multipart/form-data` — `image` field only.

    **Permissions:** Staff, Admin
    """
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    old_public_id: str | None = None
    updated: CurrentLeader | None = None

    async def _upload():
        nonlocal old_public_id, updated
        village = await _get_village_or_404(slug)
        leader = await CurrentLeader.filter(village=village).select_for_update().get_or_none()
        if not leader:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No leader set for this village.",
            )
        if leader.image_public_id:
            old_public_id = leader.image_public_id
        local_path = storage_service.save_temporary(image)
        temp_url = (
            f"{str(request.base_url).rstrip('/')}"
            f"{storage_service.get_public_url(local_path)}"
        )
        leader.image = temp_url
        leader.image_public_id = ""
        await leader.save(update_fields=["image", "image_public_id"])
        await worker.enqueue_job(
            "upload_to_cloudinary",
            local_path=local_path,
            folder="onna/villages/leaders",
            model=CurrentLeader,
            lookup_field="village_id",
            lookup_value=village.id,
            image_field="image",
            public_id_field="image_public_id",
            invalidate_keys=[f"village:{slug}:leader", f"village:{slug}"],
            invalidate_tags=["villages", "village-list"],
        )
        updated = leader

    try:
        await lock(f"village:leader:image:{slug}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader image upload failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Processing failed")

    if old_public_id:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=old_public_id, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {old_public_id}: {exc}")

    await invalidate_village_child_caches(cache, slug, "leader")
    data = CurrentLeaderRead.model_validate(updated).model_dump(mode="json")
    _sign(data)
    return APIResponse.created(data=data, message="Leader photo uploading in the background.")


@router.delete(
    "/{slug}/leader/image",
    response_model=APIResponse[None],
    summary="Remove the leader photo",
    responses={
        200: {"description": "Photo removed successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Village not found, no leader set, or leader has no photo"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_leader_image(
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(...),
):
    """
    Remove the current leader's photo from the record and queue Cloudinary cleanup.

    **No body required.**

    **Permissions:** Staff, Admin
    """
    public_id_to_delete: str | None = None

    async def _delete():
        nonlocal public_id_to_delete
        village = await _get_village_or_404(slug)
        leader = await CurrentLeader.filter(village=village).select_for_update().get_or_none()
        if not leader:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No leader set for this village.",
            )
        if not leader.image_public_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Leader has no photo.",
            )
        public_id_to_delete = leader.image_public_id
        leader.image = None
        leader.image_public_id = None
        await leader.save(update_fields=["image", "image_public_id"])

    try:
        await lock(f"village:leader:image:{slug}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Leader image deletion failed for village '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to remove photo")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset", public_id=public_id_to_delete, resource_type="image"
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    await invalidate_village_child_caches(cache, slug, "leader")
    return APIResponse.no_content(message="Leader photo removed successfully.")
