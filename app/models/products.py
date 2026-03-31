"""
app/models/products.py

Unified product model covering both the existing e-commerce catalogue
(size variants, measurements, discounts, tags, images) and the LGA marketplace
(vendor ownership, compliance gating, bulk request variants).
"""
from typing import TYPE_CHECKING
from datetime import datetime
from tortoise import fields
from tortoise.manager import Manager
from tortoise.queryset import QuerySet

from app.enums.products import Sizes  # Sizes lives in enums — import from there
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

if TYPE_CHECKING:
    from app.models.marketplace import BulkRequestItem, Vendor


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------

class PublishedProductManager(Manager):
    """
    Default manager for Products.
    Scopes to published AND listed products — the only rows that should be
    visible in public catalogue and marketplace queries.
    Use Products.all_objects to reach unpublished/unlisted rows (admin, CMS).
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_published=True, is_listed=True)


class AllProductManager(Manager):
    """Named manager — Products.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class FeaturedProductManager(Manager):
    """Named manager — Products.featured. Published + listed + featured only."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(
            is_published=True, is_listed=True, is_featured=True
        )


class VendorProductManager(Manager):
    """
    Named manager — Products.vendor_products.
    Returns all products regardless of published/listed status.
    Used by vendor dashboards so vendors can see their own drafts and
    compliance-gated listings.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class ActiveDiscountManager(Manager):
    """
    Default manager for ProductsDiscount.
    Scopes to discounts whose date window contains right now.
    Use ProductsDiscount.all_objects for expired or future codes.
    """
    def get_queryset(self) -> QuerySet:
        now = datetime.now()
        return super().get_queryset().filter(start_date__lte=now, end_date__gte=now)


class AllDiscountManager(Manager):
    """Named manager — ProductsDiscount.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

class Products(BaseModel, TimestampMixin):
    """
    Unified product model for both e-commerce and marketplace use cases.

    Platform catalogue products (vendor=null):
      - is_listed is always True once published (managed by staff).
      - size_variants use the Sizes enum + additional_price for e-commerce.
      - base_price is the sell price.

    Vendor / marketplace products (vendor set):
      - is_listed is managed automatically by compliance checks.
        Set False when the vendor fails a mandatory regulation for this
        product's category; restored by _relist_compliant_products().
      - size_variants carry label, unit, size_quantity, unit_price, moq
        for bulk ordering.
      - base_price is a reference / display price; actual pricing lives on
        each ProductSizeVariant.unit_price.
    """
    name              = fields.CharField(max_length=255)
    slug              = fields.CharField(max_length=255, unique=True)
    description       = fields.TextField(null=True)
    short_description = fields.CharField(max_length=500, null=True)

    # ── Category & Tags ────────────────────────────────────────────────────
    category = fields.ForeignKeyField(
        "models.Category",
        related_name="products",
        null=True,
        on_delete=fields.SET_NULL,
    )
    tags = fields.ManyToManyField("models.Tag", related_name="products")

    # ── Pricing ────────────────────────────────────────────────────────────
    base_price       = fields.DecimalField(max_digits=10, decimal_places=2)
    compare_at_price = fields.DecimalField(max_digits=10, decimal_places=2, null=True)

    # ── Visibility ─────────────────────────────────────────────────────────
    is_published = fields.BooleanField(default=False)
    is_featured  = fields.BooleanField(default=False)
    # Marketplace compliance gate — do not expose a setter to vendors
    is_listed    = fields.BooleanField(default=True)

    # ── Marketplace ownership ──────────────────────────────────────────────
    # null  → platform-owned catalogue product
    # set   → vendor-produced marketplace listing
    # SET_NULL so deleting a Vendor profile does not cascade-delete products;
    # staff can review orphaned listings before removal.
    vendor = fields.ForeignKeyField(
        "models.Vendor",
        related_name="products",
        null=True,
        on_delete=fields.SET_NULL,
    )

    # Product-level minimum order quantity.
    # Each ProductSizeVariant carries its own moq that takes precedence.
    moq = fields.IntField(default=1)

    # ── Reverse relations ──────────────────────────────────────────────────
    images:        fields.ReverseRelation["ProductsImage"]
    size_variants: fields.ReverseRelation["ProductSizeVariant"]

    # ── Named managers ─────────────────────────────────────────────────────
    all_objects     = AllProductManager()
    featured        = FeaturedProductManager()
    vendor_products = VendorProductManager()

    # ── Helpers ────────────────────────────────────────────────────────────
    async def get_sizes(self):
        """Prefer prefetch_related('size_variants') at query time."""
        return await self.size_variants.all()  # type: ignore

    async def get_images(self):
        """Prefer prefetch_related('images') at query time."""
        return await self.images.all()  # type: ignore

    async def get_tags(self):
        """Prefer prefetch_related('tags') at query time."""
        return await self.tags.all()  # type: ignore

    @property
    def is_vendor_product(self) -> bool:
        """True when this is a vendor/producer listing."""
        return self.vendor.id is not None  # type: ignore

    def __str__(self):
        return self.name

    class Meta:  # type: ignore
        table = "products"
        ordering = ["-created_at"]
        manager = PublishedProductManager()


# ---------------------------------------------------------------------------
# ProductsImage
# ---------------------------------------------------------------------------

class ProductsImage(BaseModel, TimestampMixin):
    """
    Cloudinary-hosted image for a product.
    Multiple images allowed — is_cover marks the primary display image.
    """
    product         = fields.ForeignKeyField(
        "models.Products", related_name="images", on_delete=fields.CASCADE
    )
    image_url       = fields.CharField(max_length=1500)
    image_public_id = fields.CharField(max_length=500, null=True)
    alt_text        = fields.CharField(max_length=255, null=True)
    caption         = fields.CharField(max_length=255, null=True)
    is_cover        = fields.BooleanField(default=False)

    def __str__(self):
        return f"Image for product#{str(self.product.id)}"  # type: ignore

    class Meta:  # type: ignore
        table = "products_images"
        ordering = ["-is_cover", "created_at"]


# ---------------------------------------------------------------------------
# ProductSizeVariant
# ---------------------------------------------------------------------------

class ProductSizeVariant(BaseModel, TimestampMixin):
    """
    A specific size / packaging option for a product.

    E-commerce flow (platform products, vendor=null):
      size             → Sizes enum value (XS / S / M / L / XL / XXL)
      additional_price → price delta added to Products.base_price
      label / unit / size_quantity / unit_price → null / unused

    Marketplace / bulk flow (vendor products):
      label        → human-readable name e.g. "25 kg drum", "5 kg jerry can"
      unit         → base unit e.g. "kg", "litre", "bale"
      size_quantity → decimal amount of that unit (25.000 for "25 kg drum")
      unit_price   → standalone price for this variant (not a delta)
      moq          → minimum order quantity in units of this variant
      note         → e.g. "export-grade", "food-safe packaging"
      size / additional_price → null / 0 / unused

    BulkRequestItem references ProductSizeVariant directly, capturing the
    exact packaging option and its price at the time of the request.
    """
    product = fields.ForeignKeyField(
        "models.Products", related_name="size_variants", on_delete=fields.CASCADE
    )

    # ── E-commerce fields ──────────────────────────────────────────────────
    # CharEnumField validates against the Sizes enum; null=True so marketplace
    # variants can leave this unset.
    size             = fields.CharEnumField(Sizes, null=True)
    additional_price = fields.DecimalField(max_digits=10, decimal_places=2, default=0)

    # ── Marketplace / bulk fields ──────────────────────────────────────────
    label         = fields.CharField(max_length=100, null=True)
    unit          = fields.CharField(max_length=50, null=True)
    size_quantity = fields.DecimalField(max_digits=10, decimal_places=3, null=True)
    unit_price    = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    moq           = fields.IntField(default=1)
    note          = fields.CharField(max_length=255, null=True)

    is_active = fields.BooleanField(default=True)

    # ── Reverse relations ──────────────────────────────────────────────────
    measurements: fields.ReverseRelation["ProductsSizeMeasurements"]
    request_items: fields.ReverseRelation["BulkRequestItem"]

    async def get_measurements(self):
        """Prefer prefetch_related('measurements') at query time."""
        return await self.measurements.all()  # type: ignore

    @property
    def effective_price(self):
        """
        Canonical price for this variant.
        Marketplace variant → unit_price (standalone).
        E-commerce variant  → None (caller adds additional_price to product.base_price).
        Requires product to be loaded via select_related('product') for the e-commerce path.
        """
        return self.unit_price  # None signals e-commerce delta pricing to the caller

    def __str__(self):
        if self.label:
            return f"Product#{str(self.product.id)} — {self.label}"
        return f"Product#{str(self.product.id)} — {self.size}"

    class Meta:  # type: ignore
        table = "product_size_variants"
        ordering = ["size_quantity", "size"]


# ---------------------------------------------------------------------------
# ProductsSizeMeasurements
# ---------------------------------------------------------------------------

class ProductsSizeMeasurements(BaseModel, TimestampMixin):
    """
    Key-value physical measurements for a size variant.
    e.g. chest=96.5, length=72.0, shoulder=44.0 (in cm).

    select_related("size_variant__product") for the full chain in one query.
    """
    size_variant = fields.ForeignKeyField(
        "models.ProductSizeVariant",
        related_name="measurements",
        on_delete=fields.CASCADE,
    )
    key   = fields.CharField(max_length=255)
    value = fields.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        return f"Measurement#{str(self.id)} — {self.key}={self.value}"

    class Meta:  # type: ignore
        table = "products_size_measurements"


# ---------------------------------------------------------------------------
# ProductsDiscount
# ---------------------------------------------------------------------------

class ProductsDiscount(BaseModel, TimestampMixin):
    """
    Time-windowed discount codes.
    Default manager (ActiveDiscountManager) only returns currently active codes.
    Use ProductsDiscount.all_objects for expired or future discounts.
    """
    discount_code       = fields.CharField(max_length=50, unique=True)
    discount_percentage = fields.DecimalField(max_digits=5, decimal_places=2)
    max_uses            = fields.IntField(default=1)
    start_date          = fields.DatetimeField()
    end_date            = fields.DatetimeField()

    all_objects = AllDiscountManager()

    def is_expired(self) -> bool:
        now = datetime.now()
        return now < self.start_date or now > self.end_date

    def __str__(self):
        return f"Discount: {self.discount_percentage}% [{self.discount_code}]"

    class Meta:  # type: ignore
        table = "products_discounts"
        ordering = ["-created_at"]
        manager = ActiveDiscountManager()
