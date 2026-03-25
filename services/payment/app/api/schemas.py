from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field

class CreatePaymentRequest(BaseModel):
    order_id: UUID
    amount: Decimal = Field(..., ge=0)
    currency: str = "GBP"


class RefundRequest(BaseModel):
    amount: Decimal | None = Field(None, ge=0)  # None = full refund
    reason: str = ""


class PaymentResponse(BaseModel):
    id: UUID
    order_id: UUID
    provider: str
    provider_payment_id: str | None
    amount: Decimal
    currency: str
    status: str
    failure_reason: str | None
    client_secret: str | None = None  # Only returned on creation
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class RefundResponse(BaseModel):
    id: UUID
    payment_id: UUID
    order_id: UUID
    provider_refund_id: str | None
    amount: Decimal
    reason: str | None
    created_at: datetime

    model_config = {"from_attributes": True}