"""
ARQ background tasks for marketplace operations.

Add these functions to WorkerSettings.functions and WorkerSettings.cron_jobs
in app/worker/arq_worker.py:

    from app.worker.marketplace_tasks import (
        expire_abandoned_carts,
        send_order_confirmation_email,
        send_bulk_request_notification,
        audit_order_payment_status,
    )

    # In WorkerSettings:
    functions = [
        ...existing...,
        send_order_confirmation_email,
        send_bulk_request_notification,
    ]

    cron_jobs = [
        ...existing...,
        cron(expire_abandoned_carts, hour={0}, minute={0}),         # midnight daily
        cron(audit_order_payment_status, minute={i for i in range(0, 60, 15)}),  # every 15 min
    ]
"""

import json
from typing import Any

from arq.cron import cron
from tortoise import Tortoise

from app.core.config import settings
from app.core.logging import CLogger as log


# ---------------------------------------------------------------------------
# Expire abandoned carts (cron — daily at midnight)
# ---------------------------------------------------------------------------

async def expire_abandoned_carts(ctx: dict[str, Any]) -> None:
    """
    Cron task: remove Redis cart keys for users with no activity in 7+ days.

    ARQ TTL-based expiry handles most cases automatically (cart keys are set
    with SETEX _CART_TTL=7days on every write). This task is a belt-and-braces
    cleanup for any orphaned keys not touched by SETEX.

    We scan for `cart:*` keys whose TTL has already elapsed (TTL = -1 means
    the key has no expiry — shouldn't happen but handled defensively).
    """
    log.info("expire_abandoned_carts: scanning for stale cart keys")
    redis = ctx["redis"]
    count = 0

    async for key in redis.scan_iter(match="cart:*"):
        ttl = await redis.ttl(key)
        # TTL -1 = no expiry set (shouldn't happen; set a 7-day TTL to self-heal)
        # TTL -2 = already expired (Redis handles deletion; log only)
        if ttl == -1:
            await redis.expire(key, 7 * 86400)
            count += 1

    log.info(f"expire_abandoned_carts: fixed TTL on {count} orphaned cart key(s)")


# ---------------------------------------------------------------------------
# Send order confirmation email (enqueued by webhook handler)
# ---------------------------------------------------------------------------

async def send_order_confirmation_email(
    ctx: dict[str, Any],
    *,
    order_id: str,
    user_email: str,
    user_name: str,
    order_number: str,
    total: str,
) -> None:
    """
    Background task: send order confirmation email after successful payment.

    Enqueue from the Paystack webhook handler after the Order is created:

        await worker.enqueue_job(
            "send_order_confirmation_email",
            order_id=str(order.id),
            user_email=user.email,
            user_name=profile_name,
            order_number=order.order_number,
            total=str(order.total),
        )
    """
    from app.services.email import email_service
    bound = log.bind(order_id=order_id, order_number=order_number, recipient=user_email)
    bound.info("Sending order confirmation email")

    try:
        # Reuses the existing email_service pattern — add a send_order_confirmation
        # method to EmailService following the same template approach, or use
        # the generic send_queued_email with a custom template key.
        await email_service._send_async_email(
            recipient_email=user_email,
            subject=f"Order Confirmed — {order_number} | {settings.PROJECT_NAME}",
            html_body=_render_order_confirmation(
                user_name=user_name,
                order_number=order_number,
                total=total,
            ),
        )
        bound.info("Order confirmation email sent")
    except Exception as exc:
        bound.exception("Failed to send order confirmation email: {}", exc)
        raise


def _render_order_confirmation(user_name: str, order_number: str, total: str) -> str:
    """
    Minimal inline HTML for order confirmation.
    Replace with a proper Jinja2 template in app/templates/email/order_confirmation.html
    following the same pattern as existing email templates.
    """
    return f"""
    <html><body style="font-family: sans-serif; padding: 24px; color: #333;">
      <h2>Order Confirmed</h2>
      <p>Hi {user_name},</p>
      <p>Your order <strong>{order_number}</strong> has been confirmed and paid.</p>
      <p>Total: <strong>₦{total}</strong></p>
      <p>We will notify you when your order ships.</p>
      <p>Thank you for shopping with {settings.PROJECT_NAME}.</p>
    </body></html>
    """


# ---------------------------------------------------------------------------
# Notify staff of new bulk request (enqueued on BulkRequest creation)
# ---------------------------------------------------------------------------

async def send_bulk_request_notification(
    ctx: dict[str, Any],
    *,
    request_id: str,
    requester_email: str,
    item_count: int,
    destination_country: str | None,
) -> None:
    """
    Background task: notify staff email when a new bulk request is submitted.

    Enqueue from create_bulk_request after the DB transaction commits:

        await worker.enqueue_job(
            "send_bulk_request_notification",
            request_id=str(created.id),
            requester_email=current_user.email,
            item_count=len(payload.items),
            destination_country=payload.destination_country,
        )
    """
    from app.services.email import email_service
    bound = log.bind(request_id=request_id, requester=requester_email)
    bound.info("Notifying staff of new bulk request")

    try:
        await email_service._send_async_email(
            recipient_email=settings.ADMIN_EMAIL,
            subject=f"New Bulk Request — {request_id[:8]} | {settings.PROJECT_NAME}",
            html_body=f"""
            <html><body style="font-family: sans-serif; padding: 24px; color: #333;">
              <h2>New Bulk Request Submitted</h2>
              <p><strong>Request ID:</strong> {request_id}</p>
              <p><strong>Requester:</strong> {requester_email}</p>
              <p><strong>Items:</strong> {item_count}</p>
              <p><strong>Destination:</strong> {destination_country or 'Not specified'}</p>
              <p>Please log in to the admin panel to review and respond.</p>
            </body></html>
            """,
        )
        bound.info("Bulk request notification sent to staff")
    except Exception as exc:
        bound.exception("Failed to send bulk request notification: {}", exc)
        raise


# ---------------------------------------------------------------------------
# Audit pending orders (cron — every 15 minutes)
# ---------------------------------------------------------------------------

async def audit_order_payment_status(ctx: dict[str, Any]) -> None:
    """
    Cron task: find PENDING orders older than 30 minutes with no associated
    successful Transaction and mark them as CANCELLED.

    This handles edge cases where:
    - The user abandoned the Paystack checkout flow.
    - The webhook delivery failed and was never retried.
    - A race condition left an orphaned checkout reference in Redis.

    Orders are only moved to CANCELLED — never deleted — to preserve the audit
    trail. A Transaction with status=FAILED is created for each cancelled order
    to record the outcome.
    """
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal

    from app.enums.products import OrderStatus
    from app.enums.transactions import PaymentMethod, TransactionStatus
    from app.models.orders import Order
    from app.models.transactions import Transaction

    cutoff = datetime.now(tz=timezone.utc) - timedelta(minutes=30)

    log.info("audit_order_payment_status: checking for stale pending orders")

    try:
        await Tortoise.init(config=settings.tortoise_config)

        stale_orders = await Order.all_objects.filter(
            status=OrderStatus.PENDING,
            created_at__lt=cutoff,
        ).all()

        cancelled = 0
        for order in stale_orders:
            # Check for a successful transaction — if found, skip
            if await Transaction.filter(
                order=order,
                status=TransactionStatus.SUCCESS,
            ).exists():
                continue

            # Mark cancelled and record a FAILED transaction for the audit trail
            order.status = OrderStatus.CANCELLED
            await order.save(update_fields=["status"])

            await Transaction.create(
                user_id=order.user_id,
                order=order,
                amount=order.total or Decimal("0.00"),
                reference=f"TIMEOUT-{order.order_number}",
                status=TransactionStatus.FAILED,
                payment_method=PaymentMethod.CARD,
            )
            cancelled += 1

        if cancelled:
            log.warning(
                f"audit_order_payment_status: cancelled {cancelled} stale pending order(s)"
            )
        else:
            log.info("audit_order_payment_status: no stale orders found")

    except Exception as exc:
        log.exception("audit_order_payment_status failed: {}", exc)
    finally:
        await Tortoise.close_connections()


# ---------------------------------------------------------------------------
# Convenience: export cron definitions for WorkerSettings
# ---------------------------------------------------------------------------

MARKETPLACE_CRONS = [
    cron(expire_abandoned_carts, hour={0}, minute={0}, run_at_startup=False),
    cron(audit_order_payment_status, minute={i for i in range(0, 60, 15)}, run_at_startup=False),
]

MARKETPLACE_FUNCTIONS = [
    send_order_confirmation_email,
    send_bulk_request_notification,
]
