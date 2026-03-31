"""
app/schemas/orders.py

Pydantic schemas for Order, OrderItem, WishlistItem, and Transaction.

Works with both platform (e-commerce) and vendor (marketplace) products.
OrderItem.unit_price is always server-side — never trusted from the client.
"""
from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.enums.products import OrderStatus
from app.enums.transactions import PaymentMethod, TransactionStatus
from app.schemas.products_response import ProductSummaryRead, ProductSizeVariantSummaryRead


# ---------------------------------------------------------------------------
# Order items
# ---------------------------------------------------------------------------

class OrderItemCreate(BaseModel):
    """
    Client provides product + optional variant + quantity.
    unit_price is calculated server-side at order creation:
      - Platform product: base_price + size_variant.additional_price
      - Vendor product:   size_variant.unit_price
    Never accept price from the client.
    """
    product_id: UUID
    size_variant_id: Optional[UUID] = None
    quantity: int = Field(..., ge=1)


class OrderItemRead(BaseModel):
    id: UUID
    quantity: int
    unit_price: Decimal
    created_at: datetime
    modified_at: datetime
    product: ProductSummaryRead
    size_variant: Optional[ProductSizeVariantSummaryRead] = None
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

class OrderCreate(BaseModel):
    """
    Client sends addresses + line items.
    user_id is injected server-side from the auth token.
    discount_code is optional — validated and applied server-side.
    """
    shipping_address: str = Field(..., max_length=500)
    billing_address: str = Field(..., max_length=500)
    discount_code: Optional[str] = Field(None, max_length=50)
    items: List[OrderItemCreate] = Field(..., min_length=1)


class OrderUpdate(BaseModel):
    """Staff-only partial update — status transitions, address corrections."""
    status: Optional[OrderStatus] = None
    shipping_address: Optional[str] = Field(None, max_length=500)
    billing_address: Optional[str] = Field(None, max_length=500)
    model_config = ConfigDict(from_attributes=True)


class OrderRead(BaseModel):
    """
    Full order with all line items.
    Fetch with:
      Order.filter(...).prefetch_related(
          "items__product__images",
          "items__size_variant",
      )
    """
    id: UUID
    order_number: str
    status: OrderStatus
    subtotal: Optional[Decimal] = None
    discount_code: Optional[str] = None
    total: Optional[Decimal] = None
    shipping_address: Optional[str] = None
    billing_address: Optional[str] = None
    user_id: UUID
    created_at: datetime
    modified_at: datetime
    items: List[OrderItemRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class OrderSummaryRead(BaseModel):
    """
    Lightweight order schema for list endpoints and transaction embeds.
    Does not include line items.
    """
    id: UUID
    order_number: str
    status: OrderStatus
    total: Optional[Decimal] = None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Wishlist
# ---------------------------------------------------------------------------

class WishlistItemCreate(BaseModel):
    """user_id injected server-side — not from the request body."""
    product_id: UUID


class WishlistItemRead(BaseModel):
    id: UUID
    product: ProductSummaryRead
    created_at: datetime
    modified_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

class TransactionRead(BaseModel):
    """
    Read-only — transactions are created by the payment service,
    never directly by the client.
    """
    id: UUID
    amount: Decimal
    reference: str
    status: TransactionStatus
    payment_method: PaymentMethod
    is_milestone_deposit: bool
    is_final_settlement: bool
    created_at: datetime
    order: Optional[OrderSummaryRead] = None
    model_config = ConfigDict(from_attributes=True)
