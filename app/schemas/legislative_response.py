"""
app/schemas/legislatives.py
"""
from datetime import datetime
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Tenure
# ---------------------------------------------------------------------------

class LegislativeTenureRead(BaseModel):
    id: UUID
    start_year: int
    end_year: Optional[int] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class LegislativeTenureCreate(BaseModel):
    start_year: int = Field(..., ge=1900, le=2100, description="Year the tenure started.")
    end_year: Optional[int] = Field(
        None, ge=1900, le=2100,
        description="Year the tenure ended. Null means currently serving."
    )


class LegislativeTenureUpdate(BaseModel):
    start_year: Optional[int] = Field(None, ge=1900, le=2100)
    end_year: Optional[int] = Field(
        None, ge=1900, le=2100,
        description="Set to a past year to mark this tenure as ended."
    )

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Legislative
# ---------------------------------------------------------------------------

class LegislativeRead(BaseModel):
    id: UUID
    name: str
    slug: str
    role: str
    short_bio: Optional[str] = None
    office_contact: Optional[str] = None
    task_executing: Optional[str] = None
    facebook: Optional[str] = None
    twitter: Optional[str] = None
    instagram: Optional[str] = None
    linkedin: Optional[str] = None
    image_url: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class LegislativeWithTenuresRead(LegislativeRead):
    """Detail schema — includes all tenure records."""
    tenures: List[LegislativeTenureRead] = Field(default_factory=list)


class LegislativeCreate(BaseModel):
    """
    Fields accepted on create. Slug is auto-generated from name.
    Image is submitted as a separate UploadFile. Initial tenure is optional
    — it can be added later via POST /{slug}/tenures.
    """
    name: str = Field(..., max_length=255)
    role: str = Field(..., max_length=100)
    short_bio: Optional[str] = None
    office_contact: Optional[str] = Field(None, max_length=255)
    task_executing: Optional[str] = Field(None, max_length=255)
    facebook: Optional[str] = Field(None, max_length=255)
    twitter: Optional[str] = Field(None, max_length=255)
    instagram: Optional[str] = Field(None, max_length=255)
    linkedin: Optional[str] = Field(None, max_length=255)
    # Optional initial tenure — creates a LegislativeTenure row alongside the member
    tenure_start_year: Optional[int] = Field(None, ge=1900, le=2100, description="Start year of initial tenure.")
    tenure_end_year: Optional[int] = Field(None, ge=1900, le=2100, description="End year of initial tenure. Null = currently serving.")


class LegislativeUpdate(BaseModel):
    """Partial update — all fields optional. Slug regenerated if name changes."""
    name: Optional[str] = Field(None, max_length=255)
    role: Optional[str] = Field(None, max_length=100)
    short_bio: Optional[str] = None
    office_contact: Optional[str] = Field(None, max_length=255)
    task_executing: Optional[str] = Field(None, max_length=255)
    facebook: Optional[str] = Field(None, max_length=255)
    twitter: Optional[str] = Field(None, max_length=255)
    instagram: Optional[str] = Field(None, max_length=255)
    linkedin: Optional[str] = Field(None, max_length=255)

    model_config = ConfigDict(from_attributes=True)
