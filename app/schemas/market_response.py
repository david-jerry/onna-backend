"""
app/schemas/marketplace.py

Pydantic schemas for Vendor, Regulation, CategoryRegulation,
VendorCompliance, BulkRequest, and BulkRequestItem.
"""
from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.enums.products import (
    BulkRequestStatus,
    ComplianceStatus,
    RegulationCategory,
    VendorStatus,
)
from app.schemas.products_response import ProductSizeVariantSummaryRead, ProductSummaryRead


# ---------------------------------------------------------------------------
# Vendor
# ---------------------------------------------------------------------------

class VendorRead(BaseModel):
    id: UUID
    user_id: UUID
    business_name: str
    slug: str
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    status: VendorStatus
    status_note: Optional[str] = None
    image_url: Optional[str] = None
    image_public_id: Optional[str] = None
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class VendorCreate(BaseModel):
    """Authenticated user registers their business as a vendor."""
    business_name: str = Field(..., max_length=255)
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = Field(None, max_length=50)
    website: Optional[str] = Field(None, max_length=500)


class VendorUpdate(BaseModel):
    """Vendor updates their own profile text fields."""
    business_name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = Field(None, max_length=50)
    website: Optional[str] = Field(None, max_length=500)
    model_config = ConfigDict(from_attributes=True)


class VendorStatusUpdate(BaseModel):
    """Staff-only — move vendor through the approval flow."""
    status: VendorStatus
    status_note: Optional[str] = Field(
        None,
        description="Reason shown to the vendor on suspension or rejection.",
    )


# ---------------------------------------------------------------------------
# Regulation
# ---------------------------------------------------------------------------

class RegulationRead(BaseModel):
    id: UUID
    title: str
    slug: str
    description: str
    category: RegulationCategory
    is_mandatory: bool
    auto_assess: bool
    is_active: bool
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class RegulationCreate(BaseModel):
    title: str = Field(..., max_length=255)
    description: str
    category: RegulationCategory = RegulationCategory.OTHER
    is_mandatory: bool = True
    auto_assess: bool = False


class RegulationUpdate(BaseModel):
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    category: Optional[RegulationCategory] = None
    is_mandatory: Optional[bool] = None
    auto_assess: Optional[bool] = None
    is_active: Optional[bool] = None
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# CategoryRegulation
# ---------------------------------------------------------------------------

class CategoryRegulationLink(BaseModel):
    """Staff — link or unlink a regulation from a product category."""
    regulation_id: UUID


# ---------------------------------------------------------------------------
# VendorCompliance
# ---------------------------------------------------------------------------

class VendorComplianceRead(BaseModel):
    id: UUID
    vendor_id: UUID
    regulation_id: UUID
    status: ComplianceStatus
    notes: Optional[str] = None
    assessed_at: Optional[datetime] = None
    assessed_by_id: Optional[UUID] = None
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class VendorComplianceWithRegulationRead(VendorComplianceRead):
    """Detail view — embeds the regulation for display without a second request."""
    regulation: RegulationRead


class VendorComplianceUpdate(BaseModel):
    """Staff-only — record the outcome of a compliance inspection."""
    status: ComplianceStatus
    notes: Optional[str] = Field(
        None,
        description="Internal assessor notes. Not shown to the vendor.",
    )


# ---------------------------------------------------------------------------
# BulkRequestItem
# ---------------------------------------------------------------------------

class BulkRequestItemCreate(BaseModel):
    """
    One line in a bulk request.
    variant_id references a ProductSizeVariant — the exact packaging option.
    quantity is in units of that variant.
    """
    variant_id: UUID
    quantity: int = Field(..., ge=1)
    notes: Optional[str] = None


class BulkRequestItemRead(BaseModel):
    id: UUID
    variant_id: UUID
    quantity: int
    # Snapshots at submission time — immune to later vendor price changes
    label_snapshot: Optional[str] = None
    unit_snapshot: Optional[str] = None
    size_snapshot: Optional[Decimal] = None
    unit_price_snapshot: Optional[Decimal] = None
    notes: Optional[str] = None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class BulkRequestItemWithVariantRead(BulkRequestItemRead):
    """
    Detail view — embeds the variant summary (and its parent product summary)
    so the requester can see exactly what they ordered without extra requests.
    Fetch with prefetch_related("items__variant__product__images").
    """
    variant: ProductSizeVariantSummaryRead


# ---------------------------------------------------------------------------
# BulkRequest
# ---------------------------------------------------------------------------

class BulkRequestCreate(BaseModel):
    """
    Submitted in a single JSON body with all line items.
    All variant_ids are validated server-side before creation.
    """
    message: Optional[str] = None
    destination_country: Optional[str] = Field(None, max_length=100)
    items: List[BulkRequestItemCreate] = Field(
        ...,
        min_length=1,
        description="At least one variant line item required.",
    )


class BulkRequestRead(BaseModel):
    id: UUID
    requester_id: UUID
    status: BulkRequestStatus
    message: Optional[str] = None
    destination_country: Optional[str] = None
    response_note: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    reviewed_by_id: Optional[UUID] = None
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class BulkRequestWithItemsRead(BulkRequestRead):
    """
    Full detail — includes all line items with embedded variant + product.
    Fetch with:
      BulkRequest.filter(...).prefetch_related(
          "items__variant__product__images"
      )
    """
    items: List[BulkRequestItemWithVariantRead] = Field(default_factory=list)


class BulkRequestStatusUpdate(BaseModel):
    """Staff-only — advance or close a bulk request."""
    status: BulkRequestStatus
    response_note: Optional[str] = Field(
        None,
        description="Shown to the requester — e.g. a quotation or rejection reason.",
    )
