import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Request
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_token, require_role, TokenPayload
from app.core.database import get_db
from app.core.events import EventPublisher
from app.models.product import Product, Category, PriceOverride
from app.api.schemas import (
    ProductCreate,
    ProductUpdate,
    ProductResponse,
    PaginatedProducts,
    CategoryCreate,
    CategoryResponse,
    PriceOverrideCreate,
    EffectivePriceResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["products"])

# --- Dependency to get publisher from app state ---
def get_publisher(request: Request) -> EventPublisher:
    return request.app.state.publisher

# --- Health ----
@router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "product-service"}


# --- categories ---
@router.post("/categories", response_model=CategoryResponse, status_code=201)
async def create_category(
    payload: CategoryCreate, 
    db: AsyncSession = Depends(get_db), 
    user: TokenPayload = Depends(require_role("admin","store_manager")),
):
    """Create a product category. Requires admin or store_manager role."""
    # check slug uniqueness
    existing = await db.execute(
        select(Category).where(Category.slug == payload.slug)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"Category slug '{payload.slug}' already exists")
    
    category = Category(**payload.model_dump())
    db.add(category)
    await db.flush()
    await db.refresh(category)
    logger.info(f"Category created: {category.slug}")
    return category

@router.get("/categories", response_model=list[CategoryResponse])
async def list_categories(db: AsyncSession = Depends(get_db)):
    """List all categories, Public endpoint - no auth required"""
    result = await db.execute(
        select(Category).order_by(Category.sort_order)
    )
    return result.scalars().all()


# --- Products ---
@router.post("/products", response_model=ProductResponse, status_code=201)
async def create_product(
    payload: ProductCreate,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
    publisher: EventPublisher = Depends(get_publisher)
):
    """Create a new product"""
    # check that a category exists
    category = await db.get(Category, payload.category_id)
    if not category:
        raise HTTPException(404, f"Category {payload.category_id} not found")
    
    # check SKU uniqueness
    existing = await db.execute(
        select(Product).where(Product.sku == payload.sku)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"SKU '{payload.sku}' already exists")
    
    product = Product(**payload.model_dump())
    db.add(product)
    await db.flush()
    await db.refresh(product)

    publisher.publish(
        topic="product-events",
        event_type="product.created",
        data={"product_id": str(product.id), "sku": product.sku}
    )

    logger.info(f"Product created: {product.sku}", extra={"product_id": str(product.id)})
    return product

@router.get("/products", response_model=PaginatedProducts)
async def list_products(
    category_slug: str | None = None,
    supplier_id: UUID | None = None,
    is_active: bool = True,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db)
):
    """List products with filtering and pagination. Public endpoint."""
    query = select(Product).where(Product.is_active == is_active)

    if category_slug:
        query = query.join(Category).where(Category.slug == category_slug)
    if supplier_id:
        query = query.where(Product.supplier_id == supplier_id)
    
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.order_by(Product.name).offset((page - 1) * size).limit(size)
    result = await db.execute(query)
    items = result.scalars().all()

    return PaginatedProducts(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=(total + size - 1) // size if total > 0 else 0,
    )

@router.get("/products/{product_id}", response_model=ProductResponse)
async def get_product(
    product_id: UUID,
    db: AsyncSession = Depends(get_db)
):
    """Get a single product by ID"""
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    return product

@router.patch("/products/{product_id}", response_class=ProductResponse)
async def update_product(
    product_id: UUID,
    payload: ProductUpdate,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
    publisher: EventPublisher = Depends(get_publisher),
):
    """Update product fields. Only sends changed fields."""
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    
    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(product, field, value)
    

    await db.flush()
    await db.refresh(product)

    publisher.publish(
        topic="product-events",
        event_type="product.updated",
        data={"product_id": str(product.id), "updated_fields": list(update_data.keys())}    
    )

    return product

@router.delete("/products/{product_id}", status_code=204)
async def delete_product(
    product_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin"))
):
    """Soft delete a product (sets is_active=false)"""
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    product.is_active = False


# --- price override ---
@router.post(
    "/products/{product_id}/price-overrides", status_code=201
)
async def create_price_override(
    product_id: UUID,
    payload: PriceOverrideCreate,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin","store_manager"))
):
    """Create a store-level or time-bound price override (promotions, regional pricing)"""
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    
    override = PriceOverride(product_id=product_id, **payload.model_dump())
    db.add(override)
    await db.flush()
    return {"id": str(override.id), "override_price": str(override.override_price)}


@router.get(
    "/products/{product_id}/effective-price",
    response_model=EffectivePriceResponse
)
async def get_effective_price(product_id: UUID, store_id: UUID | None = None, db: AsyncSession = Depends(get_db)):
    """
    Resolve the current effective price for a product.
    Checks time-bound overrides -> store overrides -> base price.
    """
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    
    now = datetime.now(timezone.utc)

    query = (
        select(PriceOverride).where(
            PriceOverride.product_id == product_id,
            PriceOverride.starts_at <= now
        ).where(
            (PriceOverride.ends_at.is_(None)) | (PriceOverride.ends_at > now)
        ).order_by(PriceOverride.starts_at.desc())
    )

    if store_id:
        query = query.where(PriceOverride.store_id.in_([store_id, None]))
    
    result = await db.execute(query)
    override = result.scalar_one_or_none()

    effective_price = override.override_price if override else product.base_price
    vat_amount = effective_price * product.vat_rate
    total_inc_vat = effective_price + vat_amount

    return EffectivePriceResponse(
        product_id=product_id,
        base_price=product.base_price,
        effective_price=effective_price,
        vat_rate=product.vat_rate,
        vat_amount=vat_amount,
        total_inc_vat=total_inc_vat,
        override_applied=override is not None
    )