"""
app/api/v1/marketplace/cart_orders.py

Cart model — Guest + Auth with merge on login
═══════════════════════════════════════════════════════════════════════════════

Guest cart:
  - Created when an unauthenticated user first adds an item.
  - Identified by a `guest_id` (UUID) the frontend stores (cookie / localStorage).
  - Redis key: cart:guest:{guest_id}   TTL: 7 days, refreshed on every write.

Auth cart:
  - Keyed by the authenticated user's UUID.
  - Redis key: cart:user:{user_id}     TTL: 7 days.

Merge on login:
  - Client calls POST /cart/merge after obtaining a JWT, passing the guest_id.
  - Guest items are folded into the user cart:
      • Item only in guest cart  → carried over wholesale.
      • Item in both carts       → quantities summed, capped at 500.
      • Discount                 → user cart's discount wins; guest discount
                                   applied only if user cart has none.
      • Addresses                → never overwritten (guests have no addresses).
  - Guest cart is deleted from Redis after a successful merge.

Order creation flow:
  1. (Optional) Build cart as a guest → server returns guest_id on first add.
  2. Log in → call POST /cart/merge with the guest_id.
  3. Set addresses  (PATCH /cart/addresses).
  4. POST /cart/checkout → returns Paystack authorization_url + reference.
  5. User completes payment on Paystack.
  6. Paystack fires POST /orders/payment-webhook → Order + Transaction created atomically.
  7. Cart flushed from Redis.

Endpoint map:
─────────────────────────────────────────────────────────────────────────────
# Cart
GET    /cart/                        OptionalAuth — view cart
POST   /cart/items                   OptionalAuth — add / update item
DELETE /cart/items/{item_key}        OptionalAuth — remove item
DELETE /cart/                        OptionalAuth — clear cart
PATCH  /cart/discount                OptionalAuth — apply / remove discount
PATCH  /cart/addresses               Auth         — set addresses (auth-only)
POST   /cart/merge                   Auth         — merge guest cart → user cart

# Checkout
POST   /cart/checkout                Auth — initialise Paystack payment

# Orders
GET    /orders/                      Auth — my orders (paginated)
GET    /orders/{order_id}            Auth — order detail
POST   /orders/payment-webhook       Public (HMAC-signed) — Paystack webhook

# Wishlist
GET    /wishlist/                    Auth
POST   /wishlist/                    Auth
DELETE /wishlist/{item_id}           Auth

# Bulk requests
GET    /bulk-requests/               Auth  — my open requests
GET    /bulk-requests/admin/         Staff — all open requests
POST   /bulk-requests/               Auth  — submit request
GET    /bulk-requests/{id}           Auth  — detail
PATCH  /bulk-requests/{id}/status    Staff — advance / close
DELETE /bulk-requests/{id}           Auth  — cancel own pending request
─────────────────────────────────────────────────────────────────────────────
"""
import hashlib
import hmac
import json
import secrets as _secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, List, Optional
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Body, Header, HTTPException, Path, Query, Request, status
from tortoise.transactions import in_transaction

from app.core.config import settings
from app.core.logging import CLogger
from app.dependencies.lock_dependency import LockDep
from app.dependencies.redis_dependency import CacheDep, RedisDep, WorkerPoolDep
from app.dependencies.user_session import CurrentUserDep, OptionalUserDep, StaffDep
from app.enums.products import BulkRequestStatus, OrderStatus
from app.enums.transactions import PaymentMethod, TransactionStatus
from app.invalidators.order_invalidators import invalidate_order_caches
from app.models.marketplace import BulkRequest, BulkRequestItem
from app.models.orders import Order, OrderItem, WishlistItem
from app.models.products import Products, ProductsDiscount, ProductSizeVariant
from app.models.transactions import Transaction
from app.schemas.api_response import APIResponse, PaginatedAPIResponse, get_paginated_results
from app.schemas.market_response import (
    BulkRequestCreate,
    BulkRequestRead,
    BulkRequestStatusUpdate,
    BulkRequestWithItemsRead,
)
from app.schemas.order_response import (
    OrderRead,
    OrderSummaryRead,
    WishlistItemCreate,
    WishlistItemRead,
)

# ═══════════════════════════════════════════════════════════════════════════
# Cache key conventions — cart_orders.py
# ═══════════════════════════════════════════════════════════════════════════
#
# REDIS CART KEYS (managed directly, not via CacheManager):
#   cart:user:{user_id}      — authenticated user's cart  TTL: 7 days
#   cart:guest:{guest_id}    — guest cart                 TTL: 7 days
#   checkout:{reference}     — Paystack cart snapshot     TTL: 24 h
#
# CACHEMANAGER READ keys (prefixed by CACHE_PREFIX):
#   orders:user:{user_id}:cursor=...:...                   — order list pages
#   order:{order_id}:user:{user_id}                        — single order detail
#   wishlist:user:{user_id}:cursor=...:...                 — wishlist pages
#   bulk:user:{user_id}:cursor=...:...                     — bulk request list
#   bulk:{request_id}:user:{user_id}                       — single bulk request
#   admin:bulk-requests:cursor=...:...                     — staff bulk request list
#
# WRITE invalidation tags:
#   Tag "orders:user:{user_id}"   → all order pages for this user
#   Tag "wishlist:{user_id}"      → wishlist pages for this user
#   Tag "bulk:{user_id}"          → bulk request list for this user
#   Tag "bulk-requests"           → admin bulk request list
#   Tag "bulk-list"               → alias
#
# LOCK key patterns (via LockDep / RedisLock):
#   cart:write:user:{user_id}     — serialises cart writes for auth users
#   cart:write:guest:{guest_id}   — serialises cart writes for guests
#   cart:write:cart:guest:{id}    — remove/clear ops on guest cart
#   cart:merge:{user_id}          — prevents concurrent merge attempts
#   wishlist:add:{user_id}:{product_id}
#   bulk:create:{user_id}
#   bulk:status:{request_id}
#   bulk:cancel:{request_id}
# ═══════════════════════════════════════════════════════════════════════════


router = APIRouter()


# ═══════════════════════════════════════════════════════════════════════════
# Redis key helpers & constants
# ═══════════════════════════════════════════════════════════════════════════

_CART_TTL = 60 * 60 * 24 * 7   # 7 days — refreshed on every write
_MAX_ITEM_QTY = 500


def _user_cart_key(user_id) -> str:
    return f"cart:user:{user_id}"


def _guest_cart_key(guest_id: str) -> str:
    return f"cart:guest:{guest_id}"


def _item_key(product_id: UUID, variant_id: Optional[UUID]) -> str:
    """Stable composite key used inside the cart's 'items' map."""
    return f"{product_id}:{variant_id or 'null'}"


def _empty_cart() -> dict:
    return {
        "items": {},
        "discount_code": None,
        "discount_pct": None,
        "shipping_address": None,
        "billing_address": None,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Cart serialization helpers
# ═══════════════════════════════════════════════════════════════════════════

async def _load_cart(redis, key: str) -> dict:
    raw = await redis.get(key)
    return json.loads(raw) if raw else _empty_cart()


async def _save_cart(redis, key: str, cart: dict) -> None:
    await redis.setex(key, _CART_TTL, json.dumps(cart))


def _resolve_cart_key(current_user, guest_id: Optional[str]) -> str:
    """
    Return the Redis cart key based on auth state.

    Authenticated → cart:user:{user_id}   (always preferred)
    Guest + guest_id → cart:guest:{guest_id}
    Neither → 400 (frontend must pass X-Guest-ID for guest ops)
    """
    if current_user:
        return _user_cart_key(current_user.id)
    if guest_id:
        return _guest_cart_key(guest_id)
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            "Pass a JWT (Authorization header) or a guest token "
            "(X-Guest-ID header) to manage your cart."
        ),
    )


def _cart_totals(cart: dict, cart_key: str) -> dict:
    """
    Compute subtotal, discount, and total with Decimal precision.
    Also attaches session-type metadata so the frontend knows whether
    to persist the guest_id.
    """
    subtotal = Decimal("0.00")
    for item in cart["items"].values():
        subtotal += Decimal(str(item["unit_price"])) * item["quantity"]

    discount_pct = Decimal(str(cart.get("discount_pct") or 0))
    discount_amount = (subtotal * discount_pct / 100).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    total = subtotal - discount_amount

    is_guest = cart_key.startswith("cart:guest:")
    return {
        "is_guest": is_guest,
        # Returned so frontend can persist it in localStorage / cookie
        "guest_id": cart_key.split("cart:guest:")[-1] if is_guest else None,
        "items": list(cart["items"].values()),
        "item_count": len(cart["items"]),
        "discount_code": cart.get("discount_code"),
        "discount_pct": str(discount_pct),
        "discount_amount": str(discount_amount),
        "subtotal": str(subtotal),
        "total": str(total),
        "shipping_address": cart.get("shipping_address"),
        "billing_address": cart.get("billing_address"),
    }


# ═══════════════════════════════════════════════════════════════════════════
# Cart — view
# ═══════════════════════════════════════════════════════════════════════════

@router.get(
    "/cart/",
    response_model=APIResponse[dict],
    summary="View cart (guest or authenticated)",
)
async def view_cart(
    redis: RedisDep,
    current_user: OptionalUserDep = None,
    guest_id: Optional[str] = Header(default=None, alias="X-Guest-ID"),
):
    """
    Return the current cart with totals.

    **Guest:** Pass `X-Guest-ID: {uuid}` header. The `guest_id` is returned
    in `data.guest_id` on first item add — persist it on the client.

    **Permissions:** Public (JWT *or* X-Guest-ID)
    """
    cart_key = _resolve_cart_key(current_user, guest_id)
    cart = await _load_cart(redis, cart_key)
    return APIResponse.ok(data=_cart_totals(cart, cart_key), message="Cart retrieved")


# ═══════════════════════════════════════════════════════════════════════════
# Cart — add / update item
# ═══════════════════════════════════════════════════════════════════════════

@router.post(
    "/cart/items",
    response_model=APIResponse[dict],
    summary="Add or update a cart item (guest or authenticated)",
)
async def add_to_cart(
    redis: RedisDep,
    lock: LockDep,
    product_id: UUID = Body(..., embed=True),
    variant_id: Optional[UUID] = Body(default=None, embed=True),
    quantity: int = Body(..., ge=1, le=_MAX_ITEM_QTY, embed=True),
    current_user: OptionalUserDep = None,
    guest_id: Optional[str] = Header(default=None, alias="X-Guest-ID"),
):
    """
    Add a product (+ optional variant) to the cart, or replace its quantity.

    **Guest — first add (no X-Guest-ID):** The server mints a new `guest_id`
    and returns it in `data.guest_id`. The frontend **must** persist this value
    and include it as `X-Guest-ID` on all subsequent cart requests.

    **Guest — subsequent adds:** Pass the same `X-Guest-ID` to modify the
    existing guest cart.

    **Authenticated:** JWT takes precedence; `X-Guest-ID` is ignored.

    `unit_price` is snapshotted **server-side** at add time. Vendor price
    changes after this point do not affect the cart line.

    Sending the same product+variant again **replaces** the quantity (not
    increments). Read the cart first if you need to increment.

    **Permissions:** Public
    """
    # Determine cart key and lock key before the DB round-trip
    if current_user:
        cart_key = _user_cart_key(current_user.id)
        lock_key = f"cart:write:user:{current_user.id}"
    else:
        gid = guest_id or str(uuid4())   # mint a new guest_id if none provided
        cart_key = _guest_cart_key(gid)
        lock_key = f"cart:write:guest:{gid}"

    # Resolve product + price snapshot — read-only, outside the lock
    product = await Products.filter(id=product_id).get_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    unit_price = product.base_price
    variant: Optional[ProductSizeVariant] = None

    if variant_id:
        variant = await ProductSizeVariant.filter(
            id=variant_id, product=product, is_active=True
        ).get_or_none()
        if not variant:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Variant not found or inactive",
            )
        unit_price = (
            variant.unit_price
            if variant.unit_price is not None
            else product.base_price + variant.additional_price
        )

    moq = variant.moq if variant else product.moq
    if quantity < moq:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Minimum order quantity for this item is {moq}.",
        )

    ikey = _item_key(product_id, variant_id)

    async def _add():
        cart = await _load_cart(redis, cart_key)
        cart["items"][ikey] = {
            "product_id": str(product_id),
            "variant_id": str(variant_id) if variant_id else None,
            "product_name": product.name,
            "quantity": quantity,
            "unit_price": str(unit_price),
        }
        await _save_cart(redis, cart_key, cart)
        return cart

    cart = await lock(lock_key, _add, timeout=10)
    return APIResponse.ok(data=_cart_totals(cart, cart_key), message="Cart updated")


# ═══════════════════════════════════════════════════════════════════════════
# Cart — remove item
# ═══════════════════════════════════════════════════════════════════════════

@router.delete(
    "/cart/items/{item_key}",
    response_model=APIResponse[dict],
    summary="Remove a cart item (guest or authenticated)",
)
async def remove_cart_item(
    redis: RedisDep,
    lock: LockDep,
    item_key: str = Path(
        ...,
        description="Composite key from the cart response: {product_id}:{variant_id|null}",
    ),
    current_user: OptionalUserDep = None,
    guest_id: Optional[str] = Header(default=None, alias="X-Guest-ID"),
):
    """
    Remove a specific item from the cart by its composite key.

    **Permissions:** Public (JWT *or* X-Guest-ID)
    """
    cart_key = _resolve_cart_key(current_user, guest_id)
    lock_key = f"cart:write:{cart_key}"

    async def _remove():
        cart = await _load_cart(redis, cart_key)
        if item_key not in cart["items"]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Item not found in cart",
            )
        del cart["items"][item_key]
        await _save_cart(redis, cart_key, cart)
        return cart

    cart = await lock(lock_key, _remove, timeout=10)
    return APIResponse.ok(data=_cart_totals(cart, cart_key), message="Item removed from cart")


# ═══════════════════════════════════════════════════════════════════════════
# Cart — clear
# ═══════════════════════════════════════════════════════════════════════════

@router.delete(
    "/cart/",
    response_model=APIResponse[None],
    summary="Clear cart (guest or authenticated)",
)
async def clear_cart(
    redis: RedisDep,
    current_user: OptionalUserDep = None,
    guest_id: Optional[str] = Header(default=None, alias="X-Guest-ID"),
):
    """
    Remove all items from the cart.

    **Permissions:** Public (JWT *or* X-Guest-ID)
    """
    cart_key = _resolve_cart_key(current_user, guest_id)
    await redis.delete(cart_key)
    return APIResponse.no_content(message="Cart cleared")


# ═══════════════════════════════════════════════════════════════════════════
# Cart — apply / remove discount
# ═══════════════════════════════════════════════════════════════════════════

@router.patch(
    "/cart/discount",
    response_model=APIResponse[dict],
    summary="Apply or remove a discount code (guest or authenticated)",
)
async def apply_discount(
    redis: RedisDep,
    lock: LockDep,
    discount_code: Optional[str] = Body(
        default=None,
        embed=True,
        description="Discount code to apply. Pass null to remove the current discount.",
    ),
    current_user: OptionalUserDep = None,
    guest_id: Optional[str] = Header(default=None, alias="X-Guest-ID"),
):
    """
    Apply a discount code to the cart, or pass `null` to remove it.

    The percentage is snapshotted at application time.

    **Permissions:** Public (JWT *or* X-Guest-ID)
    """
    cart_key = _resolve_cart_key(current_user, guest_id)
    lock_key = f"cart:write:{cart_key}"
    discount_pct: Optional[str] = None

    if discount_code:
        discount = await ProductsDiscount.filter(
            discount_code=discount_code.upper()
        ).get_or_none()
        if not discount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired discount code.",
            )
        discount_pct = str(discount.discount_percentage)

    async def _apply():
        cart = await _load_cart(redis, cart_key)
        cart["discount_code"] = discount_code.upper() if discount_code else None
        cart["discount_pct"] = discount_pct
        await _save_cart(redis, cart_key, cart)
        return cart

    cart = await lock(lock_key, _apply, timeout=10)
    msg = f"Discount '{discount_code}' applied." if discount_code else "Discount removed."
    return APIResponse.ok(data=_cart_totals(cart, cart_key), message=msg)


# ═══════════════════════════════════════════════════════════════════════════
# Cart — set addresses (auth only)
# ═══════════════════════════════════════════════════════════════════════════

@router.patch(
    "/cart/addresses",
    response_model=APIResponse[dict],
    summary="Set shipping and billing addresses (authenticated only)",
)
async def set_cart_addresses(
    current_user: CurrentUserDep,
    redis: RedisDep,
    lock: LockDep,
    shipping_address: str = Body(..., embed=True),
    billing_address: str = Body(..., embed=True),
):
    """
    Attach shipping and billing addresses to the authenticated cart.

    Addresses are only settable on authenticated carts. Guests must
    log in and merge their cart before proceeding to checkout.

    **Permissions:** Authenticated users only
    """
    cart_key = _user_cart_key(current_user.id)
    lock_key = f"cart:write:{cart_key}"

    async def _set():
        cart = await _load_cart(redis, cart_key)
        cart["shipping_address"] = shipping_address
        cart["billing_address"] = billing_address
        await _save_cart(redis, cart_key, cart)
        return cart

    cart = await lock(lock_key, _set, timeout=10)
    return APIResponse.ok(data=_cart_totals(cart, cart_key), message="Addresses saved")


# ═══════════════════════════════════════════════════════════════════════════
# Cart merge — guest → auth
# ═══════════════════════════════════════════════════════════════════════════

@router.post(
    "/cart/merge",
    response_model=APIResponse[dict],
    summary="Merge guest cart into authenticated user cart",
)
async def merge_guest_cart(
    current_user: CurrentUserDep,
    redis: RedisDep,
    lock: LockDep,
    guest_id: str = Body(
        ...,
        embed=True,
        description="The guest_id token returned when the guest first added an item.",
    ),
):
    """
    Merge a pre-login guest cart into the authenticated user's cart.

    Call this immediately after a successful login if the user had a
    guest cart. The frontend should store `guest_id` from the cart response
    and pass it here.

    **Merge rules:**
    - Guest-only items → carried over to the user cart as-is.
    - Items in both carts → quantities **summed**, capped at 500.
    - User cart discount wins; guest discount applied only if user cart has none.
    - Addresses on the user cart are never overwritten.
    - Guest cart is **deleted** from Redis after a successful merge.

    **Idempotent:** If the guest cart has already been deleted (e.g. called
    twice), this is a no-op and the current user cart is returned unchanged.

    **Permissions:** Authenticated users only
    """
    guest_key = _guest_cart_key(guest_id)
    user_key = _user_cart_key(current_user.id)

    async def _merge():
        guest_cart = await _load_cart(redis, guest_key)
        user_cart = await _load_cart(redis, user_key)

        # Nothing to do — guest cart is empty or already consumed
        if not guest_cart["items"]:
            return user_cart

        for ikey, guest_item in guest_cart["items"].items():
            if ikey in user_cart["items"]:
                # Sum quantities, cap at _MAX_ITEM_QTY
                merged_qty = min(
                    user_cart["items"][ikey]["quantity"] + guest_item["quantity"],
                    _MAX_ITEM_QTY,
                )
                user_cart["items"][ikey]["quantity"] = merged_qty
                # User cart's price snapshot wins — it was set at auth-add time
            else:
                user_cart["items"][ikey] = guest_item

        # Discount: user wins; fall back to guest if user has none
        if not user_cart["discount_code"] and guest_cart.get("discount_code"):
            user_cart["discount_code"] = guest_cart["discount_code"]
            user_cart["discount_pct"] = guest_cart["discount_pct"]

        await _save_cart(redis, user_key, user_cart)
        await redis.delete(guest_key)   # guest cart consumed
        return user_cart

    cart = await lock(f"cart:merge:{current_user.id}", _merge, timeout=15)
    CLogger.info(f"Guest cart '{guest_id}' merged into user {current_user.id}")
    return APIResponse.ok(
        data=_cart_totals(cart, user_key),
        message="Guest cart merged. Your items are ready for checkout.",
    )


# ═══════════════════════════════════════════════════════════════════════════
# Checkout — initialise Paystack payment
# ═══════════════════════════════════════════════════════════════════════════

@router.post(
    "/cart/checkout",
    response_model=APIResponse[dict],
    summary="Initialise Paystack payment for authenticated cart",
    status_code=status.HTTP_201_CREATED,
)
async def checkout(
    current_user: CurrentUserDep,
    redis: RedisDep,
):
    """
    Validate the authenticated cart and open a Paystack payment session.

    **Pre-conditions (enforced):**
    - User must be authenticated (merge guest cart first if needed).
    - Cart must be non-empty.
    - Shipping + billing addresses must be set.
    - All products must still be published and listed.

    **What this does NOT do:** Create an Order. The Order is created
    atomically inside `POST /orders/payment-webhook` after Paystack
    fires `charge.success`.

    Returns `authorization_url` — redirect the user there to pay.

    **Permissions:** Authenticated users only
    """
    cart_key = _user_cart_key(current_user.id)
    cart = await _load_cart(redis, cart_key)

    if not cart["items"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your cart is empty.",
        )
    if not cart.get("shipping_address") or not cart.get("billing_address"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Set shipping and billing addresses before checkout (PATCH /cart/addresses).",
        )

    totals = _cart_totals(cart, cart_key)
    total_kobo = int(Decimal(totals["total"]) * 100)   # Paystack uses kobo

    if total_kobo < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order total must be greater than zero.",
        )

    # Re-validate all products are still live at checkout time
    for item in cart["items"].values():
        product = await Products.filter(id=item["product_id"]).get_or_none()
        if not product or not product.is_published or not product.is_listed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"'{item.get('product_name', item['product_id'])}' is no longer "
                    f"available. Please remove it from your cart before checking out."
                ),
            )

    paystack_secret = getattr(settings, "PAYSTACK_SECRET_KEY", None)
    if not paystack_secret:
        raise HTTPException(status_code=500, detail="Payment gateway not configured.")

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.post(
                "https://api.paystack.co/transaction/initialize",
                headers={
                    "Authorization": f"Bearer {paystack_secret}",
                    "Content-Type": "application/json",
                },
                json={
                    "email": current_user.email,
                    "amount": total_kobo,
                    "currency": "NGN",
                    "metadata": {
                        "user_id": str(current_user.id),
                        "cart_key": cart_key,
                    },
                },
            )
            resp.raise_for_status()
            ps_data = resp.json()
        except httpx.HTTPStatusError as exc:
            CLogger.error(
                f"Paystack init failed for user {current_user.id}: {exc.response.text}"
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Payment gateway error. Please try again.",
            )

    reference: str = ps_data["data"]["reference"]
    authorization_url: str = ps_data["data"]["authorization_url"]

    # Snapshot cart under checkout:{reference}  TTL 24 h
    await redis.setex(
        f"checkout:{reference}",
        86400,
        json.dumps({
            "user_id": str(current_user.id),
            "cart": cart,
            "totals": totals,
        }),
    )

    CLogger.info(
        f"Checkout initialised | user={current_user.id} | "
        f"ref={reference} | total=₦{totals['total']}"
    )
    return APIResponse.created(
        data={"authorization_url": authorization_url, "reference": reference},
        message="Redirect the user to authorization_url to complete payment.",
    )


# ═══════════════════════════════════════════════════════════════════════════
# Paystack webhook — atomically creates Order + Transaction
# ═══════════════════════════════════════════════════════════════════════════

@router.post(
    "/orders/payment-webhook",
    include_in_schema=False,   # internal — not in public API docs
    status_code=status.HTTP_200_OK,
)
async def paystack_webhook(
    request: Request,
    redis: RedisDep,
    cache: CacheDep,
    x_paystack_signature: Optional[str] = Header(default=None),
):
    """
    Paystack `charge.success` webhook.

    Signature verification: HMAC-SHA512 using PAYSTACK_SECRET_KEY.

    On `charge.success`:
      1. Load the cart snapshot stored at `checkout:{reference}`.
      2. Atomically create Order + OrderItems + Transaction (SUCCESS).
      3. Flush the user cart and checkout snapshot from Redis.

    Idempotent — duplicate deliveries for the same reference are silently
    ignored (Transaction.reference has a unique DB constraint).
    """
    body = await request.body()

    paystack_secret = getattr(settings, "PAYSTACK_SECRET_KEY", "")
    expected_sig = hmac.new(
        paystack_secret.encode("utf-8"),
        body,
        hashlib.sha512,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, x_paystack_signature or ""):
        CLogger.warning("Paystack webhook rejected: invalid HMAC signature")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid signature",
        )

    payload = json.loads(body)
    if payload.get("event") != "charge.success":
        return {"status": "ignored"}

    reference: str = payload["data"]["reference"]

    # Idempotency guard — unique constraint on Transaction.reference
    if await Transaction.filter(reference=reference).exists():
        CLogger.info(f"Webhook: duplicate ref={reference} — skipping")
        return {"status": "ok"}

    raw_snapshot = await redis.get(f"checkout:{reference}")
    if not raw_snapshot:
        CLogger.error(f"Webhook: no cart snapshot for ref={reference}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unknown payment reference",
        )

    snapshot = json.loads(raw_snapshot)
    user_id: str = snapshot["user_id"]
    cart: dict = snapshot["cart"]
    totals: dict = snapshot["totals"]
    order_number = f"ORD-{_secrets.token_hex(5).upper()}"

    try:
        async with in_transaction():
            from app.models.account import User
            user = await User.get(id=user_id)

            order = await Order.create(
                user=user,
                order_number=order_number,
                status=OrderStatus.PAID,
                subtotal=Decimal(totals["subtotal"]),
                discount_code=cart.get("discount_code"),
                total=Decimal(totals["total"]),
                shipping_address=cart.get("shipping_address"),
                billing_address=cart.get("billing_address"),
            )

            for item in cart["items"].values():
                product = await Products.all_objects.get_or_none(id=item["product_id"])
                if not product:
                    CLogger.warning(
                        f"Webhook: product {item['product_id']} not found — "
                        f"skipping line item for order {order_number}"
                    )
                    continue

                variant = None
                if item.get("variant_id"):
                    variant = await ProductSizeVariant.get_or_none(id=item["variant_id"])

                await OrderItem.create(
                    order=order,
                    product=product,
                    size_variant=variant,
                    quantity=item["quantity"],
                    unit_price=Decimal(str(item["unit_price"])),   # snapshotted price
                )

            await Transaction.create(
                user=user,
                order=order,
                amount=Decimal(totals["total"]),
                reference=reference,
                status=TransactionStatus.SUCCESS,
                payment_method=PaymentMethod.CARD,
            )

        # Flush outside the DB transaction — non-critical
        await redis.delete(_user_cart_key(user_id))
        await redis.delete(f"checkout:{reference}")
        await invalidate_order_caches(cache, user_id=user_id)

        CLogger.info(
            f"Order {order_number} created | user={user_id} | "
            f"ref={reference} | total=₦{totals['total']}"
        )

    except Exception as exc:
        CLogger.exception(f"Webhook: order creation failed for ref={reference}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Order creation failed",
        )

    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════════════════
# Orders
# ═══════════════════════════════════════════════════════════════════════════

@router.get(
    "/orders/",
    response_model=PaginatedAPIResponse[List[OrderSummaryRead]],
    summary="List my orders",
)
async def list_my_orders(
    current_user: CurrentUserDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    order_status: Optional[OrderStatus] = Query(None, description="Filter by order status."),
):
    """
    Cursor-paginated list of the authenticated user's orders.

    **Permissions:** Authenticated users
    """
    extra_filters: dict = {"user_id": current_user.id}
    if order_status:
        extra_filters["status"] = order_status

    return await get_paginated_results(
        model=Order,
        schema_class=OrderSummaryRead,
        cache=cache,
        cache_prefix=f"orders:user:{current_user.id}",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters=extra_filters,
        cache_expiration=300,
        cache_tags=[f"orders:user:{current_user.id}"],
    )


@router.get(
    "/orders/{order_id}",
    response_model=APIResponse[OrderRead],
    summary="Get an order by ID",
)
async def get_order(
    current_user: CurrentUserDep,
    cache: CacheDep,
    order_id: UUID = Path(...),
):
    """
    Retrieve a single order with all line items.

    Users can only access their own orders.

    **Permissions:** Authenticated users (own orders only)
    """
    async def _fetch():
        order = await (
            Order.all_objects.filter(id=order_id, user=current_user)
            .prefetch_related("items__product__images", "items__size_variant")
            .get_or_none()
        )
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        return OrderRead.model_validate(order).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"order:{order_id}:user:{current_user.id}",
            fetch_fn=_fetch,
            ttl=300,
            tags=[f"orders:user:{current_user.id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Order fetch failed for {order_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve order")

    return APIResponse.ok(data=data, message="Order retrieved successfully")


# ═══════════════════════════════════════════════════════════════════════════
# Wishlist
# ═══════════════════════════════════════════════════════════════════════════

@router.get(
    "/wishlist/",
    response_model=PaginatedAPIResponse[List[WishlistItemRead]],
    summary="Get my wishlist",
)
async def get_wishlist(
    current_user: CurrentUserDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """Cursor-paginated wishlist. **Permissions:** Authenticated users"""
    return await get_paginated_results(
        model=WishlistItem,
        schema_class=WishlistItemRead,
        cache=cache,
        cache_prefix=f"wishlist:user:{current_user.id}",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters={"user_id": current_user.id},
        select=["product"],
        cache_expiration=600,
        cache_tags=[f"wishlist:{current_user.id}"],
    )


@router.post(
    "/wishlist/",
    response_model=APIResponse[WishlistItemRead],
    summary="Add to wishlist",
    status_code=status.HTTP_201_CREATED,
)
async def add_to_wishlist(
    payload: WishlistItemCreate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
):
    """
    Add a product to the wishlist. Idempotent — duplicate adds are ignored.

    **Permissions:** Authenticated users
    """
    created: WishlistItem | None = None

    async def _add():
        nonlocal created
        product = await Products.filter(id=payload.product_id).get_or_none()
        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Product not found"
            )
        item, _ = await WishlistItem.get_or_create(user=current_user, product=product)
        await item.fetch_related("product__images")
        created = item

    try:
        await lock(
            f"wishlist:add:{current_user.id}:{payload.product_id}", _add, timeout=10
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Wishlist add failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to add to wishlist")

    await cache.invalidate_by_tags([f"wishlist:{current_user.id}"])
    return APIResponse.created(
        data=WishlistItemRead.model_validate(created),
        message="Added to wishlist",
    )


@router.delete(
    "/wishlist/{item_id}",
    response_model=APIResponse[None],
    summary="Remove from wishlist",
)
async def remove_from_wishlist(
    current_user: CurrentUserDep,
    cache: CacheDep,
    item_id: UUID = Path(...),
):
    """Remove a wishlist item. **Permissions:** Authenticated users (own items only)"""
    item = await WishlistItem.filter(id=item_id, user=current_user).get_or_none()
    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Wishlist item not found"
        )
    await item.delete()
    await cache.invalidate_by_tags([f"wishlist:{current_user.id}"])
    return APIResponse.no_content(message="Removed from wishlist")


# ═══════════════════════════════════════════════════════════════════════════
# Bulk requests
# ═══════════════════════════════════════════════════════════════════════════

@router.get(
    "/bulk-requests/",
    response_model=PaginatedAPIResponse[List[BulkRequestRead]],
    summary="List my bulk requests",
)
async def list_my_bulk_requests(
    current_user: CurrentUserDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """
    Open bulk requests for the authenticated user (terminal statuses excluded).

    **Permissions:** Authenticated users
    """
    return await get_paginated_results(
        model=BulkRequest,
        schema_class=BulkRequestRead,
        cache=cache,
        cache_prefix=f"bulk:user:{current_user.id}",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters={"requester_id": current_user.id},
        cache_expiration=300,
        cache_tags=[f"bulk:{current_user.id}"],
    )


@router.get(
    "/bulk-requests/admin/",
    response_model=PaginatedAPIResponse[List[BulkRequestRead]],
    summary="[Staff] List all open bulk requests",
)
async def admin_list_bulk_requests(
    staff_user: StaffDep,
    cache: CacheDep,
    cursor: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    bulk_status: Optional[str] = Query(None),
):
    """All open bulk requests for staff review. **Permissions:** Staff, Moderator, Admin"""
    extra_filters: dict = {}
    if bulk_status:
        extra_filters["status"] = bulk_status

    return await get_paginated_results(
        model=BulkRequest,
        schema_class=BulkRequestRead,
        cache=cache,
        cache_prefix="admin:bulk-requests",
        cursor=cursor,
        limit=limit,
        order_by="created_at",
        extra_filters=extra_filters or None,
        cache_expiration=300,
        cache_tags=["bulk-requests", "bulk-list"],
    )


@router.post(
    "/bulk-requests/",
    response_model=APIResponse[BulkRequestWithItemsRead],
    summary="Submit a bulk purchase request",
    status_code=status.HTTP_201_CREATED,
)
async def create_bulk_request(
    payload: BulkRequestCreate,
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    worker: WorkerPoolDep,
):
    """
    Submit a bulk purchase inquiry with one or more variant line items.

    Price, label, unit, and size are snapshotted at submission time.
    A staff notification email is enqueued via ARQ.

    **Permissions:** Authenticated users
    """
    created: BulkRequest | None = None

    async def _create():
        nonlocal created

        variant_ids = [item.variant_id for item in payload.items]
        variants = await ProductSizeVariant.filter(
            id__in=variant_ids, is_active=True
        ).all()

        if len(variants) != len(variant_ids):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="One or more variant IDs are invalid or inactive.",
            )

        vmap = {v.id: v for v in variants}

        async with in_transaction():
            req = await BulkRequest.create(
                requester=current_user,
                message=payload.message,
                destination_country=payload.destination_country,
            )
            for line in payload.items:
                v = vmap[line.variant_id]
                await BulkRequestItem.create(
                    bulk_request=req,
                    variant=v,
                    quantity=line.quantity,
                    notes=line.notes,
                    label_snapshot=v.label,
                    unit_snapshot=v.unit,
                    size_snapshot=v.size_quantity,
                    unit_price_snapshot=v.unit_price,
                )
            created = req

    try:
        await lock(f"bulk:create:{current_user.id}", _create, timeout=15)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Bulk request creation failed for user {current_user.id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to create bulk request")

    await cache.invalidate_by_tags([f"bulk:{current_user.id}", "bulk-requests"])

    try:
        await worker.enqueue_job(
            "send_bulk_request_notification",
            request_id=str(created.id),  # type: ignore
            requester_email=current_user.email,
            item_count=len(payload.items),
            destination_country=payload.destination_country,
        )
    except Exception as exc:
        CLogger.warning(f"Failed to enqueue bulk notification: {exc}")

    full = await (
        BulkRequest.all_objects.filter(id=created.id)  # type: ignore
        .prefetch_related("items__variant__product__images")
        .get()
    )
    CLogger.info(f"Bulk request {created.id} submitted by {current_user.email}")  # type: ignore
    return APIResponse.created(
        data=BulkRequestWithItemsRead.model_validate(full),
        message="Bulk request submitted. A team member will review it shortly.",
    )


@router.get(
    "/bulk-requests/{request_id}",
    response_model=APIResponse[BulkRequestWithItemsRead],
    summary="Get a bulk request",
)
async def get_bulk_request(
    current_user: CurrentUserDep,
    cache: CacheDep,
    request_id: UUID = Path(...),
):
    """
    Retrieve a bulk request with all line items.

    **Permissions:** Authenticated users (own requests only)
    """
    async def _fetch():
        req = await (
            BulkRequest.all_objects.filter(id=request_id, requester=current_user)
            .prefetch_related("items__variant__product__images")
            .get_or_none()
        )
        if not req:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Bulk request not found"
            )
        return BulkRequestWithItemsRead.model_validate(req).model_dump(mode="json")

    try:
        data = await cache.cache_data(
            key=f"bulk:{request_id}:user:{current_user.id}",
            fetch_fn=_fetch,
            ttl=300,
            tags=[f"bulk:{current_user.id}"],
        )
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Bulk request fetch failed for {request_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to retrieve bulk request")

    return APIResponse.ok(data=data, message="Bulk request retrieved")


@router.patch(
    "/bulk-requests/{request_id}/status",
    response_model=APIResponse[BulkRequestRead],
    summary="[Staff] Update bulk request status",
)
async def update_bulk_request_status(
    payload: BulkRequestStatusUpdate,
    staff_user: StaffDep,
    cache: CacheDep,
    lock: LockDep,
    request_id: UUID = Path(...),
):
    """
    Advance or close a bulk request. `response_note` is visible to the requester.

    **Permissions:** Staff, Moderator, Admin
    """
    updated: BulkRequest | None = None

    async def _update():
        nonlocal updated
        req = await BulkRequest.all_objects.get_or_none(id=request_id).select_for_update()  # type: ignore
        if not req:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Bulk request not found"
            )
        req.status = payload.status
        req.response_note = payload.response_note
        from datetime import datetime, timezone
        req.reviewed_at = datetime.now(tz=timezone.utc)
        req.reviewed_by = staff_user
        await req.save()
        updated = req

    try:
        await lock(f"bulk:status:{request_id}", _update, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Bulk status update failed for {request_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to update status")

    await cache.invalidate_by_tags(["bulk-requests", "bulk-list"])
    CLogger.info(f"Bulk request {request_id} → {payload.status} by {staff_user.email}")
    return APIResponse.ok(
        data=BulkRequestRead.model_validate(updated),
        message=f"Status updated to '{payload.status}'.",
    )


@router.delete(
    "/bulk-requests/{request_id}",
    response_model=APIResponse[None],
    summary="Cancel a bulk request",
)
async def cancel_bulk_request(
    current_user: CurrentUserDep,
    cache: CacheDep,
    lock: LockDep,
    request_id: UUID = Path(...),
):
    """
    Cancel a bulk request while it is still `pending`.

    Only the requester can cancel their own request. Once the request
    moves to `under_review` or later, only staff can close it.

    **Permissions:** Authenticated users (own pending requests only)
    """
    async def _cancel():
        req = await BulkRequest.all_objects.filter(
            id=request_id, requester=current_user
        ).select_for_update().get_or_none()

        if not req:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Bulk request not found"
            )
        if req.status != BulkRequestStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Only pending requests can be cancelled. "
                    f"Current status: '{req.status}'."
                ),
            )
        req.status = BulkRequestStatus.CANCELLED
        await req.save(update_fields=["status"])

    try:
        await lock(f"bulk:cancel:{request_id}", _cancel, timeout=10)
    except HTTPException:
        raise
    except Exception as exc:
        CLogger.error(f"Bulk cancel failed for {request_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to cancel request")

    await cache.invalidate_by_tags([f"bulk:{current_user.id}", "bulk-requests"])
    CLogger.info(f"Bulk request {request_id} cancelled by {current_user.email}")
    return APIResponse.no_content(message="Bulk request cancelled")
