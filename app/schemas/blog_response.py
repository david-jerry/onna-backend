"""
app/schemas/blog.py

Pydantic schemas for Blog and BlogImages.

Slug is generated server-side from the title — it is never accepted as a
request body field but is always present on read responses.

Images are submitted as a multipart upload alongside the post body.
The actual Cloudinary upload happens in a background ARQ task; the response
returns a temporary URL immediately while the worker processes the upload.
"""
from datetime import datetime
from typing import Annotated, List, Optional
from uuid import UUID

from fastapi import Depends, Form, HTTPException
from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Blog Images
# ---------------------------------------------------------------------------

class BlogImageRead(BaseModel):
    id: UUID
    image_url: str
    image_public_id: str
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Blog
# ---------------------------------------------------------------------------

class BlogCreate(BaseModel):
    """
    Fields accepted when creating a new blog post.

    `slug` is intentionally absent — generated from `title` server-side.
    Images are submitted as multipart file uploads in the same request via
    `UploadFile` parameters on the route, not in this schema body.
    """
    title: str = Field(..., max_length=255)
    content: str
    published: bool = False
    featured: bool = False


class BlogUpdate(BaseModel):
    """
    Partial update schema. All fields optional.
    If `title` is changed, a new slug is regenerated server-side.
    `slug` cannot be set directly by the client.
    """
    title: Optional[str] = Field(None, max_length=255)
    content: Optional[str] = None
    published: Optional[bool] = None
    featured: Optional[bool] = None

    model_config = ConfigDict(from_attributes=True)


class BlogRead(BaseModel):
    """
    Full blog read schema.
    `slug` is always present — generated from title on create/update.
    `author_id` exposes the FK without loading the full user object.
    """
    id: UUID
    title: str
    slug: str
    content: str
    published: bool
    featured: bool
    author_id: UUID
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BlogSummaryRead(BaseModel):
    """
    Lightweight schema for paginated list responses.
    Omits `content` to keep list payloads small.
    """
    id: UUID
    title: str
    slug: str
    published: bool
    content: str
    featured: bool
    author_id: UUID
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BlogSummaryWithImagesRead(BlogSummaryRead):
    """
    List-safe schema: includes up to 3 preview images per post.
    The cap is applied at the route level before serialisation.
    """
    images: List[BlogImageRead] = Field(default_factory=list)


class BlogWithImagesRead(BlogRead):
    """
    Detail schema that includes associated images.
    Images may temporarily show local temp URLs while the ARQ worker
    is still processing the Cloudinary upload.
    Fetch with prefetch_related("images").
    """
    images: List[BlogImageRead] = Field(default_factory=list)
