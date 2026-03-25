import logging
from decimal import Decimal
from uuid import UUID

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_token, require_role, TokenPayload
from app.core.config import get_settings
from app.core.database import get_db
from app.core.events import EventPublisher, parse_pubsub_push
from app.models.payment import Payment, PaymentStatus, Refund
from app.api.schemas import (
    CreatePaymentRequest,
    RefundRequest,
    PaymentResponse,
    RefundResponse,
)



logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["payments"])

def get_publisher(request: Request) -> EventPublisher:
    return request.app.state.publisher

def _init_stripe():
    settings = get_settings()
    stripe.api_key = settings.stripe_secret_key


@router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "payment-service"}



# ---- Create Payment (PaymentIntent) ----
@router.post("/payments", status_code=201)
async def create_payment(
    payload: CreatePaymentRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token)
):
    """
    Create a stripe payment intent for an order
    Returns client_secret for frontend to complete payment
    """
    _init_stripe()

    # check for existing payment for this order
    existing = await db.execute(
        select(Payment).where(
            Payment.order_id == payload.order_id,
            Payment.status.in_([PaymentStatus.PENDING, PaymentStatus.CAPTURED]),
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(403, "Payment already exists for this order")
    

    # create stripe payment intent
    try:
        intent = stripe.PaymentIntent.create(
            amount = int(payload.amount * 100),
            currency = payload.currency.lower(),
            metadata = {"order_id": str(payload.order_id)},
            idempotency_key=f"order-{payload.order_id}"
        )
    except stripe.StripeError as e:
        logger.error(f"Stripe error: {e}")
        raise HTTPException(502, f"Payment provider error: {str(e)}")
    
    # save payment record
    payment = Payment(
        order_id = payload.order_id,
        provider="stripe",
        provider_payment_id=intent.id,
        amount=payload.amount,
        currency=payload.currency,
        status=PaymentStatus.PENDING
    )
    db.add(payment)
    await db.flush()
    await db.refresh(payment)

    logger.info(
        f"Payment created: {intent.id} for order {payload.order_id}",
        extra={"order_id": str(payload.order_id)}
    )

    return {
        "id": str(payment.id),
        "order_id": str(payment.order_id),
        "provider_payment_id": intent.id,
        "amount": str(payment.amount),
        "currency": payment.currency,
        "status": payment.status.value,
        "client_secret": intent.client_secret,
        "created_at": payment.created_at.isoformat(),
        "updated_at": payment.updated_at.isoformat(),
    }

# --- get payment ---
@router.get("/payments/{order_id}")
@router.get("/payments/{order_id}")
async def get_payment(
    order_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    result = await db.execute(
        select(Payment).where(Payment.order_id == order_id).order_by(Payment.created_at.desc())
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(404, "Payment not found for this order")
    
    return {
        "id": str(payment.id),
         "order_id": str(payment.order_id),
        "provider_payment_id": payment.provider_payment_id,
        "amount": str(payment.amount),
        "currency": payment.currency,
        "status": payment.status.value,
        "failure_reason": payment.failure_reason,
        "created_at": payment.created_at.isoformat(),
        "updated_at": payment.updated_at.isoformat(),
    }

# --- stripe webhook handler ---

@router.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Receives webhook events from Stripe.
    Handles: Payment_intent.succeeded, payment_intent.payment_failed, charge.refunded
    """
    settings = get_settings()
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, settings.stripe_webhook_secret
        )
    except stripe.SignatureVerificationError:
        logger.warning("Invalid Stripe webhook signature")
        raise HTTPException(400, "Invalid signature")
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        raise HTTPException(400, f"Webhook error: {str(e)}")
    
    event_type = event["type"]
    data_object = event["data"]["object"]
    publisher = request.app.state.publisher

    logger.info(f"Stripe webhook received: {event_type}")

    if event_type == "payment_intent.succeeded":
        pi_id = data_object["id"]
        order_id = data_object.get("metadata", {}).get("order_id")

        result = await db.execute(
            select(Payment).where(Payment.provider_payment_id == pi_id)
        )
        payment = result.scalar_one_or_none()
        if payment:
            payment.status = PaymentStatus.CAPTURED
            await db.flush()

            publisher.publish(
                topic="payment-events",
                event_type="payment.captured",
                data={
                    "order_id": str(payment.order_id),
                    "payment_id": str(payment.id),
                    "amount": str(payment.amount),
                }
            )
            logger.info(f"Payment captured for order {payment.order_id}")
        else:
            logger.warning(f"Payment not found for PI: {pi_id}")
    elif event_type == "payment_intent.payment_failed":
        pi_id = data_object["id"]
        failure_message = (
            data_object.get("last_payment_error", {}).get("message", "Unknown error")
        )

        result = await db.execute(
            select(Payment).where(Payment.provider_payment_id == pi_id)
        )
        payment = result.scalar_one_or_none()

        if payment:
            payment.status = PaymentStatus.FAILED
            payment.failure_reason = failure_message
            await db.flush()

            publisher.publish(
                topic="payment-events",
                event_type="payment.failed",
                data={
                    "order_id": str(payment.order_id),
                    "reason": failure_message,
                },
            )
            logger.info(f"Payment failed for order {payment.order_id}: {failure_message}")
    return {"received": True}


# --- refund ---
@router.post("/payments/{order_id}/refund", response_model=RefundResponse)
async def process_refund(
    order_id: UUID,
    payload: RefundRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "finance_approver")),
    publisher: EventPublisher = Depends(get_publisher),
):
    """Process a full or partial refund."""
    _init_stripe()

    result = await db.execute(
        select(Payment).where(
            Payment.order_id == order_id,
            Payment.status == PaymentStatus.CAPTURED,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(404, "No captured payment found for this order")
    
    refund_amount = payload.amount or payment.amount

    if refund_amount > payment.amount:
        raise HTTPException(422, f"Refund amount {refund_amount} exceeds payment {payment.amount}")
    
    # Create Stripe refund
    try:
        stripe_refund = stripe.Refund.create(
            payment_intent=payment.provider_payment_id,
            amount=int(refund_amount * 100),
            idempotency_key=f"refund-{order_id}-{refund_amount}",
        )
    except stripe.StripeError as e:
        logger.error(f"Stripe refund error: {e}")
        raise HTTPException(502, f"Refund failed: {str(e)}")
    
    # update payment status
    if refund_amount == payment.amount:
        payment.status = PaymentStatus.REFUNDED
    else:
        payment.status = PaymentStatus.PARTIAL_REFUND
    
    refund = Refund(
        payment_id=payment.id,
        order_id=order_id,
        provider_refund_id=stripe_refund.id,
        amount=refund_amount,
        reason=payload.reason
    )
    db.add(refund)
    await db.flush()
    await db.refresh(refund)

    publisher.publish(
        topic="payment-events",
        event_type="payment.refunded",
        data={
            "order_id": str(order_id),
            "refund_amount": str(refund_amount),
            "full_refund": refund_amount == payment.amount,
        },
    )

    logger.info(f"Refund processed: £{refund_amount} for order {order_id}")
    return refund


# ---- Pub/Sub Event Handler: order.created ----
@router.post("/events/order-created")
async def handle_order_created(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Pub/Sub push handler: automatically create a PaymentIntent when an order is placed.
    """

    _init_stripe()
    body = await request.json()
    event = parse_pubsub_push(body)
    order_id = event["data"]["order_id"]
    grand_total = event["data"]["grand_total"]
    currency = event["data"].get("currency", "GCP")

    logger.info(f"Received order.created for order {order_id}")

    # check if payment already exists
    existing = await db.execute(
        select(Payment).where(Payment.order_id == UUID(order_id))
    )

    if existing.scalar_one_or_none():
        logger.info(f"Payment already exists for order {order_id}, skipping")
        return {"status": "skipped", "reason": "payment already exists"}
    
    try:
        intent = stripe.PaymentIntent.create(
            amount=int(Decimal(grand_total) * 100),
            currency=currency.lower(),
            metadata={"order_id": order_id},
            idempotency_key=f"order-{order_id}",
        )
    except stripe.StripeError as e:
        logger.error(f"Stripe error for order {order_id}: {e}")
        return {"status": "error", "reason": str(e)}
    
    payment = Payment(
        order_id=UUID(order_id),
        provider="stripe",
        provider_payment_id=intent.id,
        amount=Decimal(grand_total),
        currency=currency,
        status=PaymentStatus.PENDING,
    )
    db.add(payment)
    await db.flush()

    logger.info(f"PaymentIntent auto-created for order {order_id}: {intent.id}")
    return {"status": "ok", "payment_intent_id": intent.id}
