from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class OrderItemInput(BaseModel):
    product_id: UUID
    sku: str
    quantity: int = Field(..., ge=1)
    unit_price: Decimal = Field(..., ge=0)
    vat_rate: Decimal = Field(default=Decimal("0.20"), ge=0, le=1)


class CreateOrderRequest(BaseModel):
    customer_id: UUID
    store_id: UUID
    items: list[OrderItemInput] = Field(..., min_length=1)
    delivery_address: dict = Field(default_factory=dict)
    delivery_slot: datetime | None = None


class StatusTransitionRequest(BaseModel):
    new_status: str
    notes: str | None = None


class OrderResponse(BaseModel):
    id: UUID
    customer_id: UUID
    store_id: UUID
    status: str
    items: list
    subtotal: Decimal
    vat_total: Decimal
    delivery_fee: Decimal
    grand_total: Decimal
    delivery_address: dict
    delivery_slot: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PaginatedOrders(BaseModel):
    items: list[OrderResponse]
    total: int
    page: int
    size: int
