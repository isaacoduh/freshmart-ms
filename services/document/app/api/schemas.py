from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


# --- Invoice ---

class InvoiceResponse(BaseModel):
    id: UUID
    supplier_id: UUID
    invoice_number: str | None
    po_number: str | None
    status: str
    raw_document_url: str | None
    ocr_confidence: float
    line_items: list
    subtotal: Decimal | None
    vat_total: Decimal | None
    grand_total: Decimal | None
    currency: str
    invoice_date: date | None
    due_date: date | None
    validation_errors: list
    approved_at: datetime | None
    approved_by: UUID | None
    received_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ManualApproveRequest(BaseModel):
    notes: str = ""


# --- Purchase Order ---

class POLineItem(BaseModel):
    product_id: str
    sku: str
    description: str = ""
    quantity: int = Field(..., ge=1)
    unit_price: Decimal = Field(..., ge=0)


class CreatePORequest(BaseModel):
    supplier_id: UUID
    store_id: UUID
    line_items: list[POLineItem] = Field(..., min_length=1)
    expected_delivery_date: date | None = None


class POResponse(BaseModel):
    id: UUID
    po_number: str
    supplier_id: UUID
    store_id: UUID
    status: str
    line_items: list
    subtotal: Decimal
    vat_total: Decimal
    grand_total: Decimal
    expected_delivery_date: date | None
    created_at: datetime
    sent_at: datetime | None

    model_config = {"from_attributes": True}


# --- Goods Received Note ---

class GRNLineItem(BaseModel):
    product_id: str
    sku: str
    quantity_ordered: int
    quantity_received: int
    condition: str = "good"  # good | damaged | short


class CreateGRNRequest(BaseModel):
    po_id: UUID
    line_items: list[GRNLineItem] = Field(..., min_length=1)
    notes: str | None = None


class GRNResponse(BaseModel):
    id: UUID
    po_id: UUID
    received_by: UUID
    line_items: list
    received_at: datetime
    notes: str | None

    model_config = {"from_attributes": True}
