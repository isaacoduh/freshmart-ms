from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field

class CategoryCreate(BaseModel):
    name: str = Field(..., max_length=200)
    slug: str = Field(..., max_length=200)
    parent_id: UUID | None = None
    sort_order: int = 0


class CategoryResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    parent_id: UUID | None
    sort_order: int

    model_config = {"from_attributes": True}

# --- Product ---
class ProductCreate(BaseModel):
    sku: str = Field(..., max_length=50)
    name: str = Field(..., max_length=300)
    description: str = ""
    category_id: UUID
    supplier_id: UUID
    base_price: Decimal = Field(..., ge=0, decimal_places=2)
    vat_rate: Decimal = Field(default=Decimal("0.20"), ge=0, le=1)
    weight_kg: Decimal | None = None
    barcode: str | None = None


class ProductUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    category_id: UUID | None = None
    base_price: Decimal | None = Field(None, ge=0)
    vat_rate: Decimal | None = Field(None, ge=0, le=1)
    weight_kg: Decimal | None = None
    barcode: str | None = None
    is_active: bool | None = None


class ProductResponse(BaseModel):
    id: UUID
    sku: str
    name: str
    description: str
    category_id: UUID
    supplier_id: UUID
    base_price: Decimal
    vat_rate: Decimal
    weight_kg: Decimal | None
    barcode: str | None
    image_urls: list[str]
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PaginatedProducts(BaseModel):
    items: list[ProductResponse]
    total: int
    page: int
    size: int
    pages: int


# --- Price Override ---


class PriceOverrideCreate(BaseModel):
    store_id: UUID | None = None
    override_price: Decimal = Field(..., ge=0, decimal_places=2)
    starts_at: datetime
    ends_at: datetime | None = None


class EffectivePriceResponse(BaseModel):
    product_id: UUID
    base_price: Decimal
    effective_price: Decimal
    vat_rate: Decimal
    vat_amount: Decimal
    total_inc_vat: Decimal
    override_applied: bool