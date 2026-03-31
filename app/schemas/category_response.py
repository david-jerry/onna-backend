"""
app/schemas/categories.py

Pydantic schemas for Category and Tag models.
Matches the flat Category model (no parent/children nesting).
"""
from datetime import datetime
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Category
# ---------------------------------------------------------------------------

class CategoryBase(BaseModel):
    name: str = Field(..., max_length=100)
    description: Optional[str] = None


class CategoryCreate(CategoryBase):
    pass


class CategoryUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=100)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class CategoryRead(CategoryBase):
    id: UUID
    slug: str
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Tag
# ---------------------------------------------------------------------------

class TagBase(BaseModel):
    name: str = Field(..., max_length=50)


class TagCreate(TagBase):
    pass


class TagUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=50)

    model_config = ConfigDict(from_attributes=True)


class TagRead(TagBase):
    id: UUID
    slug: str
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)
