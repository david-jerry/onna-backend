"""
app/models/orders.py

Order, OrderItem, and WishlistItem.

Works with both platform products (e-commerce) and vendor marketplace products.
The key difference is in get_total_amount():

  Platform product variant:
    unit_price (stored on OrderItem at creation) + size_variant.additional_price

  Marketplace / vendor variant:
    unit_price (stored on OrderItem at creation) — size_variant.unit_price is
    snapshotted into OrderItem.unit_price at creation time, so additional_price
    is irrelevant and the stored value is already the full price.

In both cases the actual price calculation uses OrderItem.unit_price which is
always set server-side at order creation — the variant fields are for display
only on the receipt.
"""
from decimal import Decimal
from tortoise import fields
from tortoise.manager import Manager
from tortoise.queryset import QuerySet

from app.enums.products import OrderStatus
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------

class ActiveOrderManager(Manager):
    """
    Default manager for Order.
    Excludes cancelled and refunded orders from all standard queries.
    Use Order.all_objects when you explicitly need the full history.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().exclude(
            status__in=[OrderStatus.CANCELLED, OrderStatus.REFUNDED]
        )


class AllOrderManager(Manager):
    """Named manager — Order.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class PendingOrderManager(Manager):
    """Named manager — Order.pending. Orders awaiting payment."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(status=OrderStatus.PENDING)


class FulfilledOrderManager(Manager):
    """Named manager — Order.fulfilled. Paid + delivered orders."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(
            status__in=[OrderStatus.PAID, OrderStatus.DELIVERED]
        )


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------

class Order(BaseModel, TimestampMixin):
    user         = fields.ForeignKeyField("models.User", related_name="orders")
    order_number = fields.CharField(max_length=20, unique=True)
    status       = fields.CharEnumField(OrderStatus, default=OrderStatus.PENDING)

    subtotal      = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    discount_code = fields.CharField(max_length=50, null=True)
    total         = fields.DecimalField(max_digits=12, decimal_places=2, null=True)

    shipping_address = fields.TextField(null=True)
    billing_address  = fields.TextField(null=True)

    items: fields.ReverseRelation["OrderItem"]

    all_objects = AllOrderManager()
    pending     = PendingOrderManager()
    fulfilled   = FulfilledOrderManager()

    async def get_items(self):
        """Prefer prefetch_related('items') at query time."""
        return await self.items.all()  # type: ignore

    async def get_total_amount(self) -> Decimal:
        """
        Calculates the order total from stored line item prices.

        OrderItem.unit_price is always set server-side at order creation and
        represents the full unit price at that moment (including any variant
        delta for platform products, or the standalone unit_price for vendor
        products). quantity is the only multiplier needed here.

        select_related("size_variant") is kept so callers have access to the
        variant for display purposes, but the total calculation is purely
        unit_price × quantity.
        """
        items = await self.items.all().select_related("size_variant")  # type: ignore
        return sum((item.unit_price * item.quantity for item in items), Decimal(0))

    def __str__(self):
        return f"Order {self.order_number} — user#{str(self.user.id)}"  # type: ignore

    class Meta:  # type: ignore
        table = "orders"
        ordering = ["-created_at"]
        manager = ActiveOrderManager()


# ---------------------------------------------------------------------------
# OrderItem
# ---------------------------------------------------------------------------

class OrderItem(BaseModel, TimestampMixin):
    """
    One line in an Order.

    unit_price is always set server-side at the moment of order creation:
      - Platform product: Products.base_price + ProductSizeVariant.additional_price
      - Vendor product:   ProductSizeVariant.unit_price

    This snapshot means the stored price is immune to later product or variant
    price changes, which is critical for order history accuracy.
    """
    order = fields.ForeignKeyField("models.Order", related_name="items")
    product = fields.ForeignKeyField(
        "models.Products",
        on_delete=fields.RESTRICT,  # cannot delete a product with existing orders
    )
    # SET_NULL so deleting a variant doesn't destroy the order history —
    # the unit_price snapshot on this row is the source of truth.
    size_variant = fields.ForeignKeyField(
        "models.ProductSizeVariant",
        null=True,
        on_delete=fields.SET_NULL,
    )
    quantity   = fields.IntField(default=1)
    unit_price = fields.DecimalField(max_digits=12, decimal_places=2)

    def __str__(self):
        return f"{self.quantity}× product#{str(self.product.id)} on order#{str(self.order.id)}"  # type: ignore

    class Meta:  # type: ignore
        table = "order_items"


# ---------------------------------------------------------------------------
# WishlistItem
# ---------------------------------------------------------------------------

class WishlistItem(BaseModel, TimestampMixin):
    user = fields.ForeignKeyField(
        "models.User", related_name="wishlist_items", on_delete=fields.CASCADE
    )
    product = fields.ForeignKeyField(
        "models.Products", related_name="wishlisted_by", on_delete=fields.CASCADE
    )

    def __str__(self):
        return f"product#{str(self.product.id)} in user#{str(self.user.id)}'s wishlist"  # type: ignore

    class Meta:  # type: ignore
        table = "wishlist_items"
        ordering = ["-created_at"]
        unique_together = [("user", "product")]
