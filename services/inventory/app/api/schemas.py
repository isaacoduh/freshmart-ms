from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class CreateStockRequest(BaseModel):
    product_id: UUID
    store_id: UUID
    quantity_on_hand: int = Field(..., ge=0)
    reorder_threshold: int = Field(default=10, ge=0)
    reorder_quantity: int = Field(default=50, ge=1)


class UpdateStockRequest(BaseModel):
    quantity_on_hand: int | None = Field(None, ge=0)
    reorder_threshold: int | None = Field(None, ge=0)
    reorder_quantity: int | None = Field(None, ge=1)


class StockResponse(BaseModel):
    id: UUID
    product_id: UUID
    store_id: UUID
    quantity_on_hand: int
    quantity_reserved: int
    available: int
    reorder_threshold: int
    reorder_quantity: int
    updated_at: datetime

    model_config = {"from_attributes": True}


class ReserveStockRequest(BaseModel):
    product_id: UUID
    store_id: UUID
    quantity: int = Field(..., ge=1)
    order_id: UUID
