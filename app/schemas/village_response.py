"""
Pydantic v2 schemas for Village and all its child models:
  Culture, Landmark, ProminentPersons, NaturalResources, CurrentLeader

Pattern:
  - *Create  → request body (POST)
  - *Update  → request body (PATCH, all fields optional)
  - *Read    → response (flat, no relations)
  - *Detail  → response (with embedded relations, used on detail endpoints)
  - VillageFullRead → Village with all child relations embedded
"""
from datetime import date, datetime
from typing import Any, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ===========================================================================
# Culture
# ===========================================================================

class CultureRead(BaseModel):
    id: UUID
    village_id: UUID
    title: str
    description: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CultureCreate(BaseModel):
    title: str = Field(..., max_length=255)
    description: Optional[str] = None


class CultureUpdate(BaseModel):
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# Landmark
# ===========================================================================

class LandmarkRead(BaseModel):
    id: UUID
    village_id: UUID
    title: str
    description: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class LandmarkCreate(BaseModel):
    title: str = Field(..., max_length=255)
    description: Optional[str] = None


class LandmarkUpdate(BaseModel):
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# ProminentPersons
# ===========================================================================

class ProminentPersonRead(BaseModel):
    id: UUID
    village_id: UUID
    name: str
    description: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ProminentPersonCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: Optional[str] = None


class ProminentPersonUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# NaturalResources
# ===========================================================================

class NaturalResourceRead(BaseModel):
    id: UUID
    village_id: UUID
    name: str
    description: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NaturalResourceCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: Optional[str] = None


class NaturalResourceUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# CurrentLeader
# ===========================================================================

class CurrentLeaderRead(BaseModel):
    id: UUID
    village_id: UUID
    name: str
    title: Optional[str] = None
    description: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CurrentLeaderCreate(BaseModel):
    name: str = Field(..., max_length=255)
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None


class CurrentLeaderUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ===========================================================================
# Village
# ===========================================================================

class VillageRead(BaseModel):
    """
    Flat village read — no child relations embedded.
    Used in paginated list endpoints where embedding all relations would
    cause N+1 queries and bloated payloads.
    """
    id: UUID
    name: str
    slug: str
    population: Optional[int] = None
    established: Optional[date] = None
    brief_history: Optional[str] = None
    spirituality: Optional[str] = None
    image: Optional[str] = None
    image_public_id: Optional[str] = None
    is_published: bool
    created_at: datetime
    modified_at: datetime

    model_config = ConfigDict(from_attributes=True)

    # @field_validator("established", mode="before")
    # @classmethod
    # def coerce_established(cls, v: Any) -> Optional[date]:
    #     if v is None or v == "":
    #         return None
    #     if isinstance(v, date):
    #         return v
    #     if isinstance(v, str):
    #         return date.fromisoformat(v[:10])
    #     return v


class VillageWithRelationsRead(VillageRead):
    """
    Full village detail with all child relations embedded.
    Used on the single-village GET endpoint.
    Fetch with:
      Village.filter(slug=slug).prefetch_related(
          "cultures", "landmarks", "prominent_persons",
          "natural_resources", "current_leader",
      ).get_or_none()
    """
    cultures:           List[CultureRead]        = Field(default_factory=list)
    landmarks:          List[LandmarkRead]        = Field(default_factory=list)
    prominent_persons:  List[ProminentPersonRead] = Field(default_factory=list)
    natural_resources:  List[NaturalResourceRead] = Field(default_factory=list)
    current_leader:     Optional[CurrentLeaderRead] = None

    model_config = ConfigDict(from_attributes=True)


class VillageCreate(BaseModel):
    name: str = Field(..., max_length=255)
    population: Optional[int] = Field(None, ge=0)
    established: Optional[date] = None
    brief_history: Optional[str] = None
    spirituality: Optional[str] = None
    is_published: bool = False


class VillageUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    population: Optional[int] = Field(None, ge=0)
    established: Optional[date] = None
    brief_history: Optional[str] = None
    spirituality: Optional[str] = None
    is_published: Optional[bool] = None

    model_config = ConfigDict(from_attributes=True)
