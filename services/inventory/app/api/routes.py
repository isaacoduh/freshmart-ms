import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_token, require_role, TokenPayload
from app.core.database import get_db
from app.core.events import EventPublisher, parse_pubsub_push
from app.models.inventory import StockRecord, StockReservation
from app.api.schemas import (
    CreateStockRequest,
    UpdateStockRequest,
    StockResponse,
    ReserveStockRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["inventory"])


def get_publisher(request: Request) -> EventPublisher:
    return request.app.state.publisher


# ---- Health ----


@router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "inventory-service"}


# ---- Stock Management ----


@router.post("/stock", response_model=StockResponse, status_code=201)
async def create_stock_record(
    payload: CreateStockRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
):
    """Create a stock record for a product at a store."""
    # Check if record already exists
    existing = await db.execute(
        select(StockRecord).where(
            StockRecord.product_id == payload.product_id,
            StockRecord.store_id == payload.store_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, "Stock record already exists for this product/store")

    record = StockRecord(**payload.model_dump())
    db.add(record)
    await db.flush()
    await db.refresh(record)
    logger.info(f"Stock record created for product {payload.product_id} at store {payload.store_id}")
    return record


@router.get("/stock/{product_id}/{store_id}", response_model=StockResponse)
async def get_stock(
    product_id: UUID,
    store_id: UUID,
    db: AsyncSession = Depends(get_db),
):
    """Check stock level for a product at a store."""
    result = await db.execute(
        select(StockRecord).where(
            StockRecord.product_id == product_id,
            StockRecord.store_id == store_id,
        )
    )
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(404, "Stock record not found")
    return record


@router.patch("/stock/{product_id}/{store_id}", response_model=StockResponse)
async def update_stock(
    product_id: UUID,
    store_id: UUID,
    payload: UpdateStockRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
):
    """Update stock record fields (manual adjustment)."""
    result = await db.execute(
        select(StockRecord).where(
            StockRecord.product_id == product_id,
            StockRecord.store_id == store_id,
        )
    )
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(404, "Stock record not found")

    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(record, field, value)

    await db.flush()
    await db.refresh(record)
    return record


# ---- Reserve Stock (called by order service) ----


@router.post("/stock/reserve", status_code=201)
async def reserve_stock(
    payload: ReserveStockRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    """
    Reserve stock for a pending order.
    Uses SELECT FOR UPDATE to prevent race conditions.
    """
    # Lock the row to prevent concurrent modifications
    result = await db.execute(
        select(StockRecord)
        .where(
            StockRecord.product_id == payload.product_id,
            StockRecord.store_id == payload.store_id,
        )
        .with_for_update()  # SELECT ... FOR UPDATE — row-level lock
    )
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(404, "Stock record not found")

    available = record.quantity_on_hand - record.quantity_reserved
    if available < payload.quantity:
        raise HTTPException(
            409,
            f"Insufficient stock. Available: {available}, requested: {payload.quantity}",
        )

    record.quantity_reserved += payload.quantity

    reservation = StockReservation(
        stock_record_id=record.id,
        order_id=payload.order_id,
        product_id=payload.product_id,
        quantity=payload.quantity,
    )
    db.add(reservation)
    await db.flush()

    logger.info(
        f"Reserved {payload.quantity} units of {payload.product_id} for order {payload.order_id}"
    )
    return {
        "reservation_id": str(reservation.id),
        "product_id": str(payload.product_id),
        "quantity_reserved": payload.quantity,
        "available_after": available - payload.quantity,
    }


# ---- Pub/Sub Event Handlers ----


@router.post("/events/order-confirmed")
async def handle_order_confirmed(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Pub/Sub push handler: order.confirmed event.
    Converts reservations into actual stock decrements.
    Checks reorder thresholds and publishes restock events.
    """
    body = await request.json()
    event = parse_pubsub_push(body)
    order_id = event["data"]["order_id"]
    store_id = event["data"].get("store_id")

    logger.info(f"Processing order.confirmed for order {order_id}")

    # Find all reservations for this order
    result = await db.execute(
        select(StockReservation).where(
            StockReservation.order_id == UUID(order_id),
            StockReservation.fulfilled == False,
        )
    )
    reservations = result.scalars().all()

    if not reservations:
        logger.warning(f"No unfulfilled reservations for order {order_id}")
        return {"status": "skipped", "reason": "no reservations found"}

    publisher = request.app.state.publisher

    for res in reservations:
        # Get the stock record
        stock_result = await db.execute(
            select(StockRecord)
            .where(StockRecord.id == res.stock_record_id)
            .with_for_update()
        )
        record = stock_result.scalar_one_or_none()
        if not record:
            continue

        # Convert reservation to actual decrement
        record.quantity_on_hand -= res.quantity
        record.quantity_reserved -= res.quantity
        res.fulfilled = True

        logger.info(
            f"Decremented {res.quantity} from product {record.product_id}. "
            f"Stock now: {record.quantity_on_hand}"
        )

        # Check reorder threshold
        if record.quantity_on_hand <= record.reorder_threshold:
            publisher.publish(
                topic="inventory-events",
                event_type="inventory.restock_needed",
                data={
                    "product_id": str(record.product_id),
                    "store_id": str(record.store_id),
                    "current_stock": record.quantity_on_hand,
                    "reorder_quantity": record.reorder_quantity,
                },
            )
            logger.info(
                f"Restock needed for product {record.product_id}: "
                f"stock={record.quantity_on_hand}, threshold={record.reorder_threshold}"
            )

    await db.flush()

    logger.info(f"Order {order_id}: {len(reservations)} reservations fulfilled")
    return {"status": "ok", "reservations_fulfilled": len(reservations)}


@router.post("/events/order-cancelled")
async def handle_order_cancelled(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Pub/Sub push handler: order.cancelled event.
    Releases reserved stock back to available.
    """
    body = await request.json()
    event = parse_pubsub_push(body)
    order_id = event["data"]["order_id"]

    logger.info(f"Processing order.cancelled for order {order_id}")

    result = await db.execute(
        select(StockReservation).where(
            StockReservation.order_id == UUID(order_id),
            StockReservation.fulfilled == False,
        )
    )
    reservations = result.scalars().all()

    for res in reservations:
        stock_result = await db.execute(
            select(StockRecord)
            .where(StockRecord.id == res.stock_record_id)
            .with_for_update()
        )
        record = stock_result.scalar_one_or_none()
        if record:
            record.quantity_reserved -= res.quantity
            logger.info(f"Released {res.quantity} units of {record.product_id}")

        # Delete the reservation
        await db.delete(res)

    await db.flush()

    logger.info(f"Order {order_id}: {len(reservations)} reservations released")
    return {"status": "ok", "reservations_released": len(reservations)}
