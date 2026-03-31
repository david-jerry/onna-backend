"""
app/schemas/products.py

Pydantic schemas for Products, ProductsImage, ProductSizeVariant,
ProductsSizeMeasurements, and ProductsDiscount.

Covers both e-commerce (platform) and marketplace (vendor) product flows.
"""
from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.enums.products import Sizes


# ---------------------------------------------------------------------------
# Measurements
# ---------------------------------------------------------------------------

class ProductMeasurementRead(BaseModel):
    id: UUID
    key: str
    value: Decimal
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class ProductMeasurementCreate(BaseModel):
    key: str = Field(..., max_length=255)
    value: Decimal = Field(..., gt=0)


class ProductMeasurementUpdate(BaseModel):
    key: Optional[str] = Field(None, max_length=255)
    value: Optional[Decimal] = Field(None, gt=0)
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Size Variants
# ---------------------------------------------------------------------------

class ProductSizeVariantRead(BaseModel):
    """
    Full variant read — covers both e-commerce and marketplace flows.
    Fields irrelevant to the flow will be null.

    E-commerce variant:   size + additional_price set; label/unit/unit_price null.
    Marketplace variant:  label + unit + size_quantity + unit_price set; size null.
    """
    id: UUID
    product_id: UUID
    # E-commerce fields
    size: Optional[Sizes] = None
    additional_price: Decimal
    # Marketplace / bulk fields
    label: Optional[str] = None
    unit: Optional[str] = None
    size_quantity: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    moq: int
    note: Optional[str] = None
    is_active: bool
    created_at: datetime
    modified_at: datetime
    measurements: List[ProductMeasurementRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class ProductSizeVariantSummaryRead(BaseModel):
    """Lightweight variant — used inside OrderItemRead and BulkRequestItemRead."""
    id: UUID
    size: Optional[Sizes] = None
    label: Optional[str] = None
    unit: Optional[str] = None
    size_quantity: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    additional_price: Decimal
    moq: int
    model_config = ConfigDict(from_attributes=True)


class ProductSizeVariantCreate(BaseModel):
    """
    Create either an e-commerce or marketplace variant.
    At least one of (size) or (label + unit + size_quantity + unit_price) must be set.
    """
    # E-commerce
    size: Optional[Sizes] = None
    additional_price: Decimal = Field(Decimal("0.00"), ge=0)
    # Marketplace
    label: Optional[str] = Field(None, max_length=100)
    unit: Optional[str] = Field(None, max_length=50)
    size_quantity: Optional[Decimal] = Field(None, gt=0)
    unit_price: Optional[Decimal] = Field(None, ge=0)
    moq: int = Field(1, ge=1)
    note: Optional[str] = Field(None, max_length=255)

    @model_validator(mode="after")
    def requires_one_flow(self) -> "ProductSizeVariantCreate":
        has_ecommerce = self.size is not None
        has_marketplace = self.label is not None and self.unit_price is not None
        if not has_ecommerce and not has_marketplace:
            raise ValueError(
                "Provide either 'size' (e-commerce) or 'label' + 'unit_price' (marketplace)."
            )
        return self


class ProductSizeVariantUpdate(BaseModel):
    size: Optional[Sizes] = None
    additional_price: Optional[Decimal] = Field(None, ge=0)
    label: Optional[str] = Field(None, max_length=100)
    unit: Optional[str] = Field(None, max_length=50)
    size_quantity: Optional[Decimal] = Field(None, gt=0)
    unit_price: Optional[Decimal] = Field(None, ge=0)
    moq: Optional[int] = Field(None, ge=1)
    note: Optional[str] = Field(None, max_length=255)
    is_active: Optional[bool] = None
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

class ProductImageRead(BaseModel):
    id: UUID
    image_url: str
    image_public_id: Optional[str] = None
    alt_text: Optional[str] = None
    caption: Optional[str] = None
    is_cover: bool
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class ProductImageUpdate(BaseModel):
    alt_text: Optional[str] = Field(None, max_length=255)
    caption: Optional[str] = Field(None, max_length=255)
    is_cover: Optional[bool] = None
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

class ProductRead(BaseModel):
    """
    Full product detail including relations.
    Fetch with:
      select_related("category", "vendor")
      prefetch_related("tags", "images", "size_variants__measurements")
    """
    id: UUID
    name: str
    slug: str
    description: Optional[str] = None
    short_description: Optional[str] = None
    base_price: Decimal
    compare_at_price: Optional[Decimal] = None
    is_published: bool
    is_featured: bool
    is_listed: bool
    # vendor_id is null for platform products
    vendor_id: Optional[UUID] = None
    category_id: Optional[UUID] = None
    moq: int
    created_at: datetime
    modified_at: datetime
    images: List[ProductImageRead] = Field(default_factory=list)
    size_variants: List[ProductSizeVariantRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class ProductSummaryRead(BaseModel):
    """
    Lightweight product schema for list endpoints, order receipts, and
    wishlist embeds. Does not include size variants or measurements.
    """
    id: UUID
    name: str
    slug: str
    base_price: Decimal
    compare_at_price: Optional[Decimal] = None
    is_featured: bool
    is_listed: bool
    vendor_id: Optional[UUID] = None
    images: List[ProductImageRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class ProductCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: Optional[str] = None
    short_description: Optional[str] = Field(None, max_length=500)
    base_price: Decimal = Field(..., gt=0)
    compare_at_price: Optional[Decimal] = Field(None, gt=0)
    is_published: bool = False
    is_featured: bool = False
    category_id: Optional[UUID] = None
    tag_ids: List[UUID] = Field(default_factory=list)
    moq: int = Field(1, ge=1)


class ProductUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    short_description: Optional[str] = Field(None, max_length=500)
    base_price: Optional[Decimal] = Field(None, gt=0)
    compare_at_price: Optional[Decimal] = Field(None, gt=0)
    is_published: Optional[bool] = None
    is_featured: Optional[bool] = None
    category_id: Optional[UUID] = None
    tag_ids: Optional[List[UUID]] = None
    moq: Optional[int] = Field(None, ge=1)
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Discounts
# ---------------------------------------------------------------------------

class DiscountRead(BaseModel):
    id: UUID
    discount_code: str
    discount_percentage: Decimal
    max_uses: int
    start_date: datetime
    end_date: datetime
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


class DiscountCreate(BaseModel):
    discount_code: str = Field(..., max_length=50)
    discount_percentage: Decimal = Field(..., gt=0, le=100)
    max_uses: int = Field(1, ge=1)
    start_date: datetime
    end_date: datetime

    @model_validator(mode="after")
    def end_after_start(self) -> "DiscountCreate":
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


class DiscountUpdate(BaseModel):
    discount_code: Optional[str] = Field(None, max_length=50)
    discount_percentage: Optional[Decimal] = Field(None, gt=0, le=100)
    max_uses: Optional[int] = Field(None, ge=1)
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)
