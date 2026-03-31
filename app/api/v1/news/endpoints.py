"""
app/api/routers/blog.py

Endpoint / content-type map:
─────────────────────────────────────────────────────────────────────────────
GET    /                         query params
GET    /{slug}                   —
GET    /{slug}/images            —
POST   /                         JSON body   (text fields only — no files)
PATCH  /{slug}                   JSON body   (text fields only — no files)
DELETE /{slug}                   —

POST   /{blog_id}/images         multipart   (file upload only)
DELETE /{blog_id}/images/{image_id}  —
─────────────────────────────────────────────────────────────────────────────

Flow for creating a post with images:
  1. POST /blogs/            → JSON body → returns blog with id
  2. POST /blogs/{id}/images → multipart, one or more files
"""
from typing import Any, List, Optional
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Path, Query, Request, UploadFile, status
from tortoise.exceptions import DoesNotExist, IntegrityError
from tortoise.transactions import in_transaction

from app.core.logging import CLogger
from app.dependencies.user_session import StaffDep
from app.dependencies.redis_dependency import CacheDep, WorkerPoolDep
from app.dependencies.lock_dependency import LockDep
from app.models.blog import Blog, BlogImages
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.blog_response import (
    BlogCreate,
    BlogImageRead,
    BlogRead,
    BlogSummaryWithImagesRead,
    BlogUpdate,
    BlogWithImagesRead,
)
from app.invalidators.blog_invalidators import invalidate_blog_caches
from app.services.temp_file_storage import storage_service
from app.utils.slugify import generate_unique_slug

router = APIRouter()


# ---------------------------------------------------------------------------
# List + search (paginated)
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=PaginatedAPIResponse[List[BlogSummaryWithImagesRead]],
    summary="List blog posts",
    responses={
        200: {"description": "Blog posts retrieved successfully"},
        500: {"description": "Internal server error"},
    },
)
async def list_blogs(
    cache: CacheDep,
    cursor: Optional[str] = Query(
        None,
        description="ISO datetime cursor for forward pagination. Pass `next_cursor` from the previous response.",
        example="2026-03-01T12:34:56.789Z",
    ),
    limit: int = Query(20, ge=1, le=100, description="Items per page. Min 1, max 100."),
    search: Optional[str] = Query(None, description="Case-insensitive partial match on title."),
    published: Optional[bool] = Query(None, description="`true` → published only. `false` → drafts only."),
    featured: Optional[bool] = Query(None, description="`true` → featured posts only."),
    author_id: Optional[UUID] = Query(None, description="Filter by author UUID."),
):
    """
    Cursor-paginated list of blog posts with up to 3 preview images each.

    Ordered by `created_at` descending. Each unique filter combination is
    cached independently for 30 minutes.

    **Permissions:** Public
    """
    extra_filters: dict = {}

    if search is not None:
        extra_filters["title__icontains"] = search
    if published is not None:
        extra_filters["published"] = published
    if featured is not None:
        extra_filters["featured"] = featured
    if author_id is not None:
        extra_filters["author_id"] = author_id

    result = await get_paginated_results(
        model=Blog,
        schema_class=BlogSummaryWithImagesRead,
        cache=cache,
        cache_prefix="blogs:list",
        cursor=cursor,
        limit=limit,
        prefetch=["images"],
        order_by="created_at",
        extra_filters=extra_filters or None,
        cache_expiration=1800,
        cache_tags=["blogs", "blog-list"],
    )

    # Cap images to 3 per post at response time — cache stores full list
    for item in result.data or []:
        if isinstance(item, dict) and "images" in item:
            item["images"] = item["images"][:3]

    return result


# ---------------------------------------------------------------------------
# Get single post
# ---------------------------------------------------------------------------

@router.get(
    "/{slug}",
    response_model=APIResponse[BlogWithImagesRead],
    summary="Get a blog post by slug",
    responses={
        200: {"description": "Blog post retrieved successfully"},
        404: {"description": "Blog post not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_blog(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the blog post"),
):
    """
    Retrieve a single blog post by slug, including all associated images.

    Cached for 30 minutes. Busted on any write to the post or its images,
    and by the ARQ worker immediately after each Cloudinary upload completes.

    **Permissions:** Public
    """
    async def _fetch():
        blog = await Blog.filter(slug=slug).prefetch_related("images").get_or_none()
        if not blog:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blog post not found")
        return BlogWithImagesRead.model_validate(blog).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"blog:{slug}",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["blogs", f"blog:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve blog post")

    return APIResponse.ok(data=data, message="Blog post retrieved successfully")


# ---------------------------------------------------------------------------
# Get images for a single post
# ---------------------------------------------------------------------------

@router.get(
    "/{slug}/images",
    response_model=APIResponse[List[BlogImageRead]],
    summary="Get all images for a blog post",
    responses={
        200: {"description": "Images retrieved successfully"},
        404: {"description": "Blog post not found"},
        500: {"description": "Internal server error"},
    },
)
async def get_blog_images(
    cache: CacheDep,
    slug: str = Path(..., description="URL slug of the blog post"),
):
    """
    Retrieve all images associated with a blog post.

    Cached separately from the post detail under `blog:{slug}:images`.
    Busted by the ARQ worker immediately after each Cloudinary upload.

    **Permissions:** Public
    """
    async def _fetch():
        blog = await Blog.get_or_none(slug=slug)
        if not blog:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blog post not found")
        images = await BlogImages.filter(blog=blog).all()
        return [BlogImageRead.model_validate(img).model_dump(mode="json") for img in images]

    try:
        data = await cache.cache_data(
            key=f"blog:{slug}:images",
            fetch_fn=_fetch,
            ttl=1800,
            tags=["blogs", f"blog:{slug}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog images fetch failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve blog images")

    return APIResponse.ok(data=data, message="Blog images retrieved successfully")


# ---------------------------------------------------------------------------
# Create — JSON body, no files
# ---------------------------------------------------------------------------

@router.post(
    "/",
    response_model=APIResponse[BlogRead],
    summary="Create a blog post",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Blog post created successfully"},
        401: {"description": "Unauthorized — staff session required"},
        409: {"description": "A post with this title already exists"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def create_blog(
    payload: BlogCreate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Create a new blog post.

    **Body:** `application/json`
    ```json
    {
      "title": "My Post",
      "content": "Full post content...",
      "published": false,
      "featured": false
    }
    ```

    **Slug** is auto-generated from `title` — do not submit it.

    To attach images, call `POST /{blog_id}/images` after creation with the
    returned `id`.

    **Permissions:** Staff, Moderator, Admin
    """
    created: Blog | None = None

    async def _create():
        nonlocal created

        if await Blog.filter(title__iexact=payload.title).exists():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A blog post with the title '{payload.title}' already exists.",
            )

        slug = await generate_unique_slug(payload.title, Blog)
        created = await Blog.create(
            title=payload.title,
            slug=slug,
            content=payload.content,
            published=payload.published,
            featured=payload.featured,
            author=current_user,
        )

    try:
        await lock(f"blog:create:{payload.title.lower()}", _create, timeout=10)
    except HTTPException:
        raise
    except IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A blog post with this title or slug already exists.",
        )
    except Exception as exc:
        CLogger.error(f"Blog creation failed: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create blog post")

    await invalidate_blog_caches(cache)
    CLogger.info(f"Blog '{created.title}' created by {current_user.email}")  # type: ignore
    return APIResponse.created(
        data=BlogRead.model_validate(created),
        message="Blog post created. Use POST /{id}/images to attach images.",
    )


# ---------------------------------------------------------------------------
# Upload images to an existing post — multipart, files only
# ---------------------------------------------------------------------------

@router.post(
    "/{blog_id}/images",
    response_model=APIResponse[List[BlogImageRead]],
    summary="Upload images to a blog post",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Images queued for upload"},
        400: {"description": "No valid image files provided"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Blog post not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def upload_blog_images(
    request: Request,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    blog_id: UUID = Path(..., description="UUID of the blog post to attach images to"),
    images: List[UploadFile] = File(..., description="One or more image files to attach to the post."),
):
    """
    Upload one or more images and attach them to an existing blog post.

    **Request format:** `multipart/form-data`
    ```
    images: <file1>
    images: <file2>
    ```

    **Flow for each file:**
    1. Validated as an image by `Content-Type`.
    2. Saved locally — a `BlogImages` row is created with a temp URL immediately.
    3. An ARQ job (`upload_to_cloudinary`) is enqueued per file.
    4. The worker uploads to Cloudinary, writes back the final `image_url` and
       `image_public_id`, and busts `blog:{slug}` and `blog:{slug}:images`
       cache keys immediately on completion.

    The response returns the newly created image rows with their temp URLs.
    The final Cloudinary URLs are served on the next `GET /{slug}` or
    `GET /{slug}/images` request after the worker completes — no polling needed.

    **Permissions:** Staff, Moderator, Admin
    """
    created_rows: list[BlogImages] = []

    async def _upload():
        nonlocal created_rows

        # Fetch the blog and its slug in a single query — slug is needed for
        # cache key invalidation passed to the worker
        blog = await Blog.get_or_none(id=blog_id)
        if not blog:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blog post not found")

        valid_files = [
            f for f in images
            if f.content_type and f.content_type.startswith("image/")
        ]
        if not valid_files:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No valid image files provided. All files must be images.",
            )

        async with in_transaction():
            for file in valid_files:
                local_path = storage_service.save_temporary(file)
                temp_url = (
                    f"{str(request.base_url).rstrip('/')}"
                    f"{storage_service.get_public_url(local_path)}"
                )

                image_row = await BlogImages.create(
                    blog=blog,
                    image_url=temp_url,
                    image_public_id="",
                )
                created_rows.append(image_row)

                # Worker uploads to Cloudinary and busts the cache on completion
                await worker.enqueue_job(
                    "upload_to_cloudinary",
                    local_path=local_path,
                    folder="onna/blogs",
                    model=BlogImages,
                    lookup_field="id",
                    lookup_value=image_row.id,
                    image_field="image_url",
                    public_id_field="image_public_id",
                    invalidate_keys=[f"blog:{blog.slug}", f"blog:{blog.slug}:images"],
                    invalidate_tags=["blogs", "blog-list"],
                )

    try:
        await lock(f"blog:images:upload:{blog_id}", _upload, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog image upload failed for post {blog_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to upload images")

    # Bust the post caches so the new temp URLs appear immediately
    blog = await Blog.get_or_none(id=blog_id)
    if blog:
        await invalidate_blog_caches(cache, blog.slug)

    CLogger.info(f"{len(created_rows)} image(s) queued for blog {blog_id} by {current_user.email}")
    return APIResponse.created(
        data=[BlogImageRead.model_validate(row) for row in created_rows],
        message=f"{len(created_rows)} image(s) uploading in the background.",
    )


# ---------------------------------------------------------------------------
# Delete a single image from a post
# ---------------------------------------------------------------------------

@router.delete(
    "/{blog_id}/images/{image_id}",
    response_model=APIResponse[None],
    summary="Delete an image from a blog post",
    responses={
        200: {"description": "Image deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Blog post or image not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_blog_image(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    blog_id: UUID = Path(..., description="UUID of the blog post"),
    image_id: UUID = Path(..., description="UUID of the image to delete"),
):
    """
    Delete a single image from a blog post.

    The `BlogImages` DB row is deleted immediately. If the image was already
    uploaded to Cloudinary (`image_public_id` is set), a
    `delete_cloudinary_asset` ARQ job is enqueued — best-effort cleanup,
    failure is logged but does not fail the response.

    **No body required.**

    **Permissions:** Staff, Moderator, Admin
    """
    public_id_to_delete: str | None = None
    blog_slug: str | None = None

    async def _delete():
        nonlocal public_id_to_delete, blog_slug

        # Single query — validates both blog and image ownership together
        image = await BlogImages.filter(
            id=image_id,
            blog_id=blog_id,
        ).select_related("blog").get_or_none()

        if not image:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Image not found or does not belong to this blog post.",
            )

        if image.image_public_id:
            public_id_to_delete = image.image_public_id

        blog_slug = image.blog.slug  # type: ignore
        await image.delete()

    try:
        await lock(f"blog:image:delete:{image_id}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog image deletion failed for image {image_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete image")

    if public_id_to_delete:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset",
                public_id=public_id_to_delete,
                resource_type="image",
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id_to_delete}: {exc}")

    if blog_slug:
        await invalidate_blog_caches(cache, blog_slug)

    CLogger.info(f"Image {image_id} deleted from blog {blog_id} by {current_user.email}")
    return APIResponse.no_content(message="Image deleted successfully")


# ---------------------------------------------------------------------------
# Update — JSON body, no files
# ---------------------------------------------------------------------------

@router.patch(
    "/{slug}",
    response_model=APIResponse[BlogWithImagesRead],
    summary="Update a blog post",
    responses={
        200: {"description": "Blog post updated successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Blog post not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def update_blog(
    payload: BlogUpdate,
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    slug: str = Path(..., description="URL slug of the blog post to update"),
):
    """
    Partially update a blog post's text fields.

    **Body:** `application/json` — include only the fields to change.
    ```json
    {
      "title": "Updated Title",
      "published": true
    }
    ```

    If `title` changes, `slug` is auto-regenerated. To manage images use the
    dedicated `POST /{blog_id}/images` and `DELETE /{blog_id}/images/{image_id}`
    endpoints.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: Blog | None = None
    old_slug: str = slug

    async def _update():
        nonlocal updated, old_slug

        blog = await Blog.get_or_none(slug=slug).select_for_update()  # type: ignore
        if not blog:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blog post not found")

        update_data = payload.model_dump(exclude_unset=True)

        if "title" in update_data and update_data["title"] != blog.title:
            update_data["slug"] = await generate_unique_slug(
                update_data["title"], Blog, exclude_slug=blog.slug
            )

        if update_data:
            for key, value in update_data.items():
                setattr(blog, key, value)
            await blog.save()

        updated = blog

    try:
        await lock(f"blog:update:{slug}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog update failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to update blog post")

    await invalidate_blog_caches(cache, old_slug)
    if updated and updated.slug != old_slug:  # type: ignore
        await invalidate_blog_caches(cache, updated.slug)  # type: ignore

    CLogger.info(f"Blog '{slug}' updated by {current_user.email}")

    blog_with_images = await Blog.filter(id=updated.id).prefetch_related("images").get()  # type: ignore
    return APIResponse.ok(
        data=BlogWithImagesRead.model_validate(blog_with_images),
        message="Blog post updated successfully",
    )


# ---------------------------------------------------------------------------
# Delete post
# ---------------------------------------------------------------------------

@router.delete(
    "/{slug}",
    response_model=APIResponse[None],
    summary="Delete a blog post",
    responses={
        200: {"description": "Blog post deleted successfully"},
        401: {"description": "Unauthorized — staff session required"},
        404: {"description": "Blog post not found"},
        503: {"description": "Resource locked — retry shortly"},
        500: {"description": "Internal server error"},
    },
)
async def delete_blog(
    current_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
    slug: str = Path(..., description="URL slug of the blog post to delete"),
):
    """
    Delete a blog post and all its associated images.

    `BlogImages` rows are deleted via FK CASCADE. For each image already
    uploaded to Cloudinary (`image_public_id` non-empty), a
    `delete_cloudinary_asset` ARQ job is enqueued. Cleanup is best-effort.

    **No body required.**

    **Permissions:** Staff, Moderator, Admin
    """
    images_to_clean: list[str] = []

    async def _delete():
        nonlocal images_to_clean

        blog = await Blog.filter(slug=slug).prefetch_related("images").get_or_none()
        if not blog:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blog post not found")

        for img in blog.images:  # type: ignore
            if img.image_public_id:
                images_to_clean.append(img.image_public_id)

        await blog.delete()

    try:
        await lock(f"blog:delete:{slug}", _delete, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Blog deletion failed for '{slug}': {exc}")
        raise HTTPException(status_code=500, detail="Failed to delete blog post")

    for public_id in images_to_clean:
        try:
            await worker.enqueue_job(
                "delete_cloudinary_asset",
                public_id=public_id,
                resource_type="image",
            )
        except Exception as exc:
            CLogger.error(f"Failed to enqueue Cloudinary delete for {public_id}: {exc}")

    await invalidate_blog_caches(cache, slug)
    CLogger.info(
        f"Blog '{slug}' deleted by {current_user.email}. "
        f"{len(images_to_clean)} Cloudinary asset(s) queued for deletion."
    )
    return APIResponse.no_content(message="Blog post deleted successfully")
