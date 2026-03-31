"""
app/models/marketplace.py

Vendor, compliance, and bulk request domain models.

Domain overview:
  Vendor             — local producer profile linked 1-to-1 with User
  Regulation         — export standard rule managed by staff
  CategoryRegulation — M2M: which regulations apply to which product categories
  VendorCompliance   — per-vendor per-regulation assessment record
  BulkRequest        — international order inquiry from a customer/agency
  BulkRequestItem    — one line in a BulkRequest (ProductSizeVariant + qty)

Compliance flow:
  1. Staff creates Regulations and links them to product Categories.
  2. When a Vendor is approved, VendorCompliance rows are auto-created
     (one per active Regulation, status=pending).
  3. Staff update each VendorCompliance record after inspection.
  4. Products in a category are only listed if the vendor has PASSED all
     mandatory Regulations linked to that category.
  5. When compliance is regained, products are auto-relisted.

Bulk request flow:
  pending → under_review → quoted → accepted → fulfilled
                                   → rejected
  pending → cancelled (by requester)
"""
from typing import TYPE_CHECKING
from tortoise import fields
from tortoise.manager import Manager
from tortoise.queryset import QuerySet

from app.enums.products import (
    BulkRequestStatus,
    ComplianceStatus,
    RegulationCategory,
    VendorStatus,
)
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

if TYPE_CHECKING:
    from app.models.products import Products


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------

class ApprovedVendorManager(Manager):
    """
    Default manager for Vendor.
    Standard queries only surface approved vendors.
    Use Vendor.all_objects for the full set (admin, staff dashboards).
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(status=VendorStatus.APPROVED)


class AllVendorManager(Manager):
    """Named manager — Vendor.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class ActiveRegulationManager(Manager):
    """
    Default manager for Regulation.
    Only surfaces regulations that are currently active.
    Use Regulation.all_objects to reach deactivated regulations.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_active=True)


class AllRegulationManager(Manager):
    """Named manager — Regulation.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class OpenBulkRequestManager(Manager):
    """
    Default manager for BulkRequest.
    Surfaces requests that are not yet fulfilled, rejected, or cancelled
    so dashboards only show active work.
    Use BulkRequest.all_objects for full history.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().exclude(
            status__in=[
                BulkRequestStatus.FULFILLED,
                BulkRequestStatus.REJECTED,
                BulkRequestStatus.CANCELLED,
            ]
        )


class AllBulkRequestManager(Manager):
    """Named manager — BulkRequest.all_objects. Returns every row."""
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


# ---------------------------------------------------------------------------
# Vendor
# ---------------------------------------------------------------------------

class Vendor(BaseModel, TimestampMixin):
    """
    Local producer / vendor profile.

    Linked 1-to-1 with User. Goes through an approval flow before the vendor
    can list products on the marketplace.

    Default manager (ApprovedVendorManager) surfaces only approved vendors
    for public-facing queries. Staff use Vendor.all_objects to see all.
    """
    user = fields.OneToOneField(
        "models.User",
        related_name="vendor_profile",
        on_delete=fields.CASCADE,
    )
    business_name = fields.CharField(max_length=255, unique=True)
    slug          = fields.CharField(max_length=255, unique=True)
    description   = fields.TextField(null=True)
    address       = fields.TextField(null=True)
    phone         = fields.CharField(max_length=50, null=True)
    website       = fields.CharField(max_length=500, null=True)

    # Approval flow — CharEnumField validates against VendorStatus values
    status      = fields.CharEnumField(VendorStatus, default=VendorStatus.PENDING)
    # Staff rejection / suspension note shown to the vendor
    status_note = fields.TextField(null=True)

    # Profile image (Cloudinary)
    image_url       = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    # Reverse relations
    products:    fields.ReverseRelation["Products"]
    compliances: fields.ReverseRelation["VendorCompliance"]

    all_objects = AllVendorManager()

    def __str__(self) -> str:
        return self.business_name

    class Meta:  # type: ignore
        table = "vendors"
        ordering = ["-created_at"]
        manager = ApprovedVendorManager()


# ---------------------------------------------------------------------------
# Regulation
# ---------------------------------------------------------------------------

class Regulation(BaseModel, TimestampMixin):
    """
    An export standard rule that vendors must comply with.

    Assigned to product Categories via CategoryRegulation (M2M) to define
    which product types require which regulations.

    is_mandatory=True  → failure blocks vendor from listing in that category.
    is_mandatory=False → failure is advisory; products remain listed with a warning.
    auto_assess=True   → on creation, VendorCompliance rows are immediately
                         created (status=pending) for all currently approved vendors.
    """
    title       = fields.CharField(max_length=255, unique=True)
    slug        = fields.CharField(max_length=255, unique=True)
    description = fields.TextField()

    # RegulationCategory enum — health, packaging, labelling, etc.
    category     = fields.CharEnumField(RegulationCategory, default=RegulationCategory.OTHER)
    is_mandatory = fields.BooleanField(default=True)
    auto_assess  = fields.BooleanField(default=False)
    is_active    = fields.BooleanField(default=True)

    # Reverse relations
    vendor_compliances: fields.ReverseRelation["VendorCompliance"]
    category_links:     fields.ReverseRelation["CategoryRegulation"]

    all_objects = AllRegulationManager()

    def __str__(self) -> str:
        return self.title

    class Meta:  # type: ignore
        table = "regulations"
        ordering = ["category", "title"]
        manager = ActiveRegulationManager()


# ---------------------------------------------------------------------------
# CategoryRegulation — M2M between Category and Regulation
# ---------------------------------------------------------------------------

class CategoryRegulation(BaseModel, TimestampMixin):
    """
    Junction table linking a Regulation to a product Category.

    When a vendor lists a product in a category, the system checks that the
    vendor has PASSED all Regulations linked to that category where
    is_mandatory=True. If any mandatory regulation is pending or failed,
    the product is created with is_listed=False until compliance is achieved.
    """
    category = fields.ForeignKeyField(
        "models.Category",
        related_name="regulation_links",
        on_delete=fields.CASCADE,
    )
    regulation = fields.ForeignKeyField(
        "models.Regulation",
        related_name="category_links",
        on_delete=fields.CASCADE,
    )

    def __str__(self) -> str:
        return f"Category#{str(self.category.id)} ↔ Regulation#{str(self.regulation.id)}"

    class Meta:  # type: ignore
        table = "category_regulations"
        unique_together = [("category", "regulation")]


# ---------------------------------------------------------------------------
# VendorCompliance
# ---------------------------------------------------------------------------

class VendorCompliance(BaseModel, TimestampMixin):
    """
    Per-vendor per-regulation assessment record.

    Lifecycle:
      - Auto-created (status=pending) when a vendor is approved, or when a
        new Regulation is added with auto_assess=True.
      - Staff update status to passed / failed / waived after inspection.
      - On transition to passed  → re-list products where all mandatory
        regulations for that category are now passed.
      - On transition to failed  → delist products in affected categories.
      - assessed_by / assessed_at provide a full audit trail.
    """
    vendor = fields.ForeignKeyField(
        "models.Vendor",
        related_name="compliances",
        on_delete=fields.CASCADE,
    )
    regulation = fields.ForeignKeyField(
        "models.Regulation",
        related_name="vendor_compliances",
        on_delete=fields.CASCADE,
    )
    # ComplianceStatus enum — pending / passed / failed / waived
    status      = fields.CharEnumField(ComplianceStatus, default=ComplianceStatus.PENDING)
    # Internal assessor notes — staff-only, not exposed to the vendor
    notes       = fields.TextField(null=True)
    assessed_at = fields.DatetimeField(null=True)
    assessed_by = fields.ForeignKeyField(
        "models.User",
        related_name="compliance_assessments",
        null=True,
        on_delete=fields.SET_NULL,
    )

    def __str__(self) -> str:
        return f"Vendor#{str(self.vendor.id)} / Reg#{str(self.regulation.id)} → {self.status}"

    class Meta:  # type: ignore
        table = "vendor_compliances"
        unique_together = [("vendor", "regulation")]
        ordering = ["-created_at"]


# ---------------------------------------------------------------------------
# BulkRequest
# ---------------------------------------------------------------------------

class BulkRequest(BaseModel, TimestampMixin):
    """
    An inquiry from an international customer or agency to purchase
    products in bulk for export.

    One request holds multiple line items (BulkRequestItem) which can span
    products from multiple vendors. Staff manage the lifecycle.

    Status flow:
      pending → under_review → quoted → accepted → fulfilled
                                       → rejected
      pending → cancelled (by requester)

    Default manager (OpenBulkRequestManager) excludes terminal statuses
    (fulfilled / rejected / cancelled) for dashboard queries.
    Use BulkRequest.all_objects for full history.
    """
    requester = fields.ForeignKeyField(
        "models.User",
        related_name="bulk_requests",
        on_delete=fields.CASCADE,
    )
    # BulkRequestStatus enum
    status = fields.CharEnumField(BulkRequestStatus, default=BulkRequestStatus.PENDING)

    # Free-text requirements from the requester
    message = fields.TextField(null=True)
    # Destination country for export compliance context
    destination_country = fields.CharField(max_length=100, null=True)
    # Staff or vendor response (quote, rejection reason, etc.)
    response_note = fields.TextField(null=True)

    # Audit trail for status transitions
    reviewed_at = fields.DatetimeField(null=True)
    reviewed_by = fields.ForeignKeyField(
        "models.User",
        related_name="reviewed_bulk_requests",
        null=True,
        on_delete=fields.SET_NULL,
    )

    items: fields.ReverseRelation["BulkRequestItem"]

    all_objects = AllBulkRequestManager()

    def __str__(self) -> str:
        return f"BulkRequest#{str(self.id)} [{self.status}] by User#{str(self.requester.id)}"

    class Meta:  # type: ignore
        table = "bulk_requests"
        ordering = ["-created_at"]
        manager = OpenBulkRequestManager()


# ---------------------------------------------------------------------------
# BulkRequestItem
# ---------------------------------------------------------------------------

class BulkRequestItem(BaseModel, TimestampMixin):
    """
    One line item in a BulkRequest — a specific ProductSizeVariant and quantity.

    References ProductSizeVariant so the exact packaging size, unit, and price
    at submission time are captured via snapshots. Subsequent changes to the
    variant by the vendor do not affect historical request records.

    quantity is in units of the variant:
      e.g. quantity=50 on a "25 kg drum" variant = 50 drums = 1,250 kg total.

    on_delete=RESTRICT on variant prevents deleting a variant that has open
    request items — the vendor must first close the request or deactivate the
    variant instead.
    """
    bulk_request = fields.ForeignKeyField(
        "models.BulkRequest",
        related_name="items",
        on_delete=fields.CASCADE,
    )
    variant = fields.ForeignKeyField(
        "models.ProductSizeVariant",
        related_name="request_items",
        on_delete=fields.RESTRICT,
    )
    quantity = fields.IntField()

    # Snapshots at submission time
    label_snapshot      = fields.CharField(max_length=100, null=True)
    unit_snapshot       = fields.CharField(max_length=50, null=True)
    size_snapshot       = fields.DecimalField(max_digits=10, decimal_places=3, null=True)
    unit_price_snapshot = fields.DecimalField(max_digits=12, decimal_places=2, null=True)

    # Requester notes for this specific line
    notes = fields.TextField(null=True)

    def __str__(self) -> str:
        return f"Item#{str(self.id)} — {self.quantity}× variant#{str(self.variant.id)}"

    class Meta:  # type: ignore
        table = "bulk_request_items"
        unique_together = [("bulk_request", "variant")]
