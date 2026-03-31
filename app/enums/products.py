from enum import Enum


class Sizes(str, Enum):
    XS = "XS"
    S  = "S"
    M  = "M"
    L  = "L"
    XL = "XL"
    XXL = "XXL"


class OrderStatus(str, Enum):
    PENDING   = "pending"
    PAID      = "paid"
    SHIPPED   = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    REFUNDED  = "refunded"


class RequestStatus(str, Enum):
    PENDING      = "pending"
    APPROVED     = "approved"
    REJECTED     = "rejected"
    DEPOSIT_PAID = "deposit_paid"
    COMPLETED    = "completed"


class VendorStatus(str, Enum):
    PENDING   = "pending"
    APPROVED  = "approved"
    SUSPENDED = "suspended"
    REJECTED  = "rejected"


class ComplianceStatus(str, Enum):
    PENDING = "pending"
    PASSED  = "passed"
    FAILED  = "failed"
    WAIVED  = "waived"


class RegulationCategory(str, Enum):
    HEALTH    = "health"
    PACKAGING = "packaging"
    LABELLING = "labelling"
    STORAGE   = "storage"
    TRANSPORT = "transport"
    LEGAL     = "legal"
    OTHER     = "other"


class BulkRequestStatus(str, Enum):
    PENDING      = "pending"
    UNDER_REVIEW = "under_review"
    QUOTED       = "quoted"
    ACCEPTED     = "accepted"
    FULFILLED    = "fulfilled"
    REJECTED     = "rejected"
    CANCELLED    = "cancelled"
