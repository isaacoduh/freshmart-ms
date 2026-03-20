import logging
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_token, require_role, TokenPayload
from app.core.database import get_db
from app.core.events import EventPublisher, parse_pubsub_push
from app.models.order import Order, OrderStatus, OrderStatusLog, VALID_TRANSITIONS
from app.api.schemas import (
    CreateOrderRequest,
    StatusTransitionRequest,
    OrderResponse,
    PaginatedOrders,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["orders"])


def get_publisher(request: Request) -> EventPublisher:
    return request.app.state.publisher


# ---- Health ----


@router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "order-service"}


# ---- Create Order ----


@router.post("/orders", response_model=OrderResponse, status_code=201)
async def create_order(
    payload: CreateOrderRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
    publisher: EventPublisher = Depends(get_publisher),
):
    """
    Create a new order from a cart.
    Calculates totals from line items and publishes order.created event.
    The inventory service will reserve stock when it receives this event.
    """
    # Calculate totals from items
    subtotal = Decimal("0")
    vat_total = Decimal("0")
    items_data = []

    for item in payload.items:
        line_total = item.unit_price * item.quantity
        line_vat = line_total * item.vat_rate
        subtotal += line_total
        vat_total += line_vat
        items_data.append({
            "product_id": str(item.product_id),
            "sku": item.sku,
            "quantity": item.quantity,
            "unit_price": str(item.unit_price),
            "vat_rate": str(item.vat_rate),
            "line_total": str(line_total),
            "vat_amount": str(line_vat),
        })

    delivery_fee = Decimal("4.50")
    grand_total = subtotal + vat_total + delivery_fee

    order = Order(
        customer_id=payload.customer_id,
        store_id=payload.store_id,
        status=OrderStatus.PENDING,
        items=items_data,
        subtotal=subtotal,
        vat_total=vat_total,
        delivery_fee=delivery_fee,
        grand_total=grand_total,
        delivery_address=payload.delivery_address,
        delivery_slot=payload.delivery_slot,
    )
    db.add(order)
    await db.flush()
    await db.refresh(order)

    # Publish event — payment service and inventory service listen for this
    publisher.publish(
        topic="order-events",
        event_type="order.created",
        data={
            "order_id": str(order.id),
            "customer_id": str(order.customer_id),
            "store_id": str(order.store_id),
            "grand_total": str(order.grand_total),
            "currency": "GBP",
            "items": items_data,
        },
    )

    logger.info(
        f"Order created: {order.id}",
        extra={"order_id": str(order.id)},
    )
    return order


# ---- Get Order ----


@router.get("/orders/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(404, "Order not found")
    return order


# ---- List Orders ----


@router.get("/orders", response_model=PaginatedOrders)
async def list_orders(
    customer_id: UUID | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    query = select(Order)
    if customer_id:
        query = query.where(Order.customer_id == customer_id)
    if status:
        query = query.where(Order.status == OrderStatus(status))

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.order_by(Order.created_at.desc()).offset((page - 1) * size).limit(size)
    result = await db.execute(query)
    items = result.scalars().all()

    return PaginatedOrders(items=items, total=total, page=page, size=size)


# ---- Transition Status (State Machine) ----


@router.patch("/orders/{order_id}/status", response_model=OrderResponse)
async def transition_status(
    order_id: UUID,
    payload: StatusTransitionRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
    publisher: EventPublisher = Depends(get_publisher),
):
    """
    Transition an order's status. Enforces the state machine.
    Only valid transitions are allowed.
    """
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(404, "Order not found")

    try:
        new_status = OrderStatus(payload.new_status)
    except ValueError:
        raise HTTPException(422, f"Invalid status: {payload.new_status}")

    # Enforce state machine
    allowed = VALID_TRANSITIONS.get(order.status, [])
    if new_status not in allowed:
        raise HTTPException(
            422,
            f"Cannot transition from '{order.status.value}' to '{new_status.value}'. "
            f"Allowed: {[s.value for s in allowed]}",
        )

    old_status = order.status.value
    order.status = new_status

    # Audit log
    log_entry = OrderStatusLog(
        order_id=order.id,
        from_status=old_status,
        to_status=new_status.value,
        changed_by=user.user_id,
        notes=payload.notes,
    )
    db.add(log_entry)
    await db.flush()
    await db.refresh(order)

    # Publish state change event
    publisher.publish(
        topic="order-events",
        event_type=f"order.{new_status.value}",
        data={
            "order_id": str(order.id),
            "old_status": old_status,
            "new_status": new_status.value,
            "items": order.items,
            "store_id": str(order.store_id),
        },
    )

    logger.info(
        f"Order {order.id}: {old_status} -> {new_status.value}",
        extra={"order_id": str(order.id)},
    )
    return order


# ---- Pub/Sub Event Handlers ----


@router.post("/events/payment-captured")
async def handle_payment_captured(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Pub/Sub push handler: payment.captured event.
    Auto-transitions order from PENDING to CONFIRMED.
    """
    body = await request.json()
    event = parse_pubsub_push(body)
    order_id = event["data"]["order_id"]

    logger.info(f"Received payment.captured for order {order_id}")

    order = await db.get(Order, UUID(order_id))
    if not order:
        logger.warning(f"Order {order_id} not found for payment.captured")
        return {"status": "skipped", "reason": "order not found"}

    if order.status != OrderStatus.PENDING:
        logger.warning(f"Order {order_id} not in PENDING state, skipping")
        return {"status": "skipped", "reason": f"order in {order.status.value} state"}

    order.status = OrderStatus.CONFIRMED

    log_entry = OrderStatusLog(
        order_id=order.id,
        from_status=OrderStatus.PENDING.value,
        to_status=OrderStatus.CONFIRMED.value,
        changed_by=UUID("00000000-0000-0000-0000-000000000000"),  # system
        notes="Auto-confirmed by payment.captured event",
    )
    db.add(log_entry)
    await db.flush()

    # Publish order.confirmed — inventory service listens for this
    publisher = request.app.state.publisher
    publisher.publish(
        topic="order-events",
        event_type="order.confirmed",
        data={
            "order_id": str(order.id),
            "items": order.items,
            "store_id": str(order.store_id),
        },
    )

    logger.info(f"Order {order_id} confirmed via payment event")
    return {"status": "ok"}
