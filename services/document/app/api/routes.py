import logging
import uuid as uuid_mod
from datetime import datetime, timezone, date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_token, require_role, TokenPayload
from app.core.database import get_db
from app.core.events import EventPublisher, parse_pubsub_push
from app.models.document import (
    Invoice, InvoiceStatus,
    PurchaseOrder, POStatus,
    GoodsReceivedNote,
    InvoiceAuditLog,
)
from app.api.schemas import (
    InvoiceResponse,
    ManualApproveRequest,
    CreatePORequest,
    POResponse,
    CreateGRNRequest,
    GRNResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["documents"])


def get_publisher(request: Request) -> EventPublisher:
    return request.app.state.publisher


# ---- Health ----


@router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "document-service"}


# =============================================================================
# INVOICE ENDPOINTS
# =============================================================================

@router.post("/invoices/upload", response_model=InvoiceResponse, status_code=201)
async def upload_invoice(
    supplier_id: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
    publisher: EventPublisher = Depends(get_publisher)
):
    """
    Upload an invoice PDF/image. Stores in GCS, creates invoice record,
    triggers OCR processing via GCS Eventarc → Cloud Function.
    """
    from google.cloud import storage
    from app.core.config import get_settings

    settings = get_settings()

    # validate file type
    allowed_types = {"application/pdf", "image/jpeg", "image/png"}
    if file.content_type not in allowed_types:
        raise HTTPException(422, f"File type {file.content_type} not supported. Use PDF, JPEG, or PNG.")

    # upload to GCS
    invoice_id = uuid_mod.uuid4()
    blob_name = f"invoices/incoming/{supplier_id}/{invoice_id}.pdf"

    client = storage.Client()
    bucket = client.bucket(settings.gcs_supplier_documents_bucket)
    blob = bucket.blob(blob_name)

    contents = await file.read()
    blob.upload_from_string(contents, content_type=file.content_type)

    # set meta data so the OCR function link back to this invoice
    blob.metadata = {"invoice_id": str(invoice_id)}
    blob.patch()

    gcs_uri = f"gs://{settings.gcs_supplier_documents_bucket}/{blob_name}"

    # create invoice record
    invoice = Invoice(
        id=invoice_id,
        supplier_id=supplier_id,
        status=InvoiceStatus.RECEIVED,
        raw_document_url=gcs_uri
    )

    db.add(invoice)
    await db.flush()
    await db.refresh(invoice)

    # publish event
    publisher.publish(
        topic="document-events",
        event_type="invoice.received",
        data={
            "invoice_id": str(invoice.id),
            "supplier_id": str(supplier_id),
            "gcs_uri": gcs_uri
        },
    )

    logger.info(f"Invoice uploaded: {invoice.id}", extra={"invoice_id": str(invoice.id)})
    return invoice

@router.get("/invoices/{invoice_id}", response_model=InvoiceResponse)
async def get_invoice(
    invoice_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    invoice = await db.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")
    return invoice


@router.get("/invoices", response_model=list[InvoiceResponse])
async def list_invoices(
    status: str | None = None,
    supplier_id: UUID | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    query = select(Invoice)
    if status:
        query = query.where(Invoice.status == InvoiceStatus(status))
    if supplier_id:
        query = query.where(Invoice.supplier_id == supplier_id)
    query = query.order_by(Invoice.received_at.desc()).offset((page - 1) * size).limit(size)
    result = await db.execute(query)
    return result.scalars().all()


# --- ocr result handler (called by cloud function) ---

@router.post("/internal/invoices/{invoice_id}/ocr-result")
async def receive_ocr_result(invoice_id: UUID, request: Request, db: AsyncSession = Depends(get_db)):
    """Internal endpoint called by the OCR cloud function after Document AI processing.
        Receives extracted entities and triggers validation
    """
    extracted_data = await request.json()

    invoice = await db.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")
    
    # update invoice with extracted data
    invoice.invoice_number = extracted_data.get("invoice_number")
    invoice.po_number = extracted_data.get("po_number")
    invoice.extracted_data = extracted_data
    invoice.line_items = extracted_data.get("line_items", [])
    invoice.ocr_confidence = extracted_data.get("confidence", 0)
    invoice.currency = extracted_data.get("currency", "GBP")

    # parse numeric fields safely
    invoice.subtotal = _safe_decimal(extracted_data.get("subtotal"))
    invoice.vat_total = _safe_decimal(extracted_data.get("vat_total"))
    invoice.grand_total = _safe_decimal(extracted_data.get("grand_total"))

    # parse date fields
    invoice.invoice_date = _safe_date(extracted_data.get("invoice_date"))
    invoice.due_date = _safe_date(extracted_data.get("due_date"))

    invoice.status = InvoiceStatus.OCR_PROCESSING
    await db.flush()

    # validation run
    errors = _validate_invoice(invoice, extracted_data, db)

    if errors:
        invoice.status = InvoiceStatus.EXCEPTION
        invoice.validation_errors = errors
        publisher = request.app.state.publisher
        publisher.publish(
            topic="document-events",
            event_type="invoice.exception",
            data={"invoice_id": str(invoice_id), "errors": errors}
        )
        logger.info(f"Invoice {invoice_id} flagged with {len(errors)} errors")
    
    else:
        invoice.status = InvoiceStatus.VALIDATED
        invoice.validation_errors = []
        publisher = request.app.state.publisher
        publisher.publish(
            topic="document-events",
            event_type="invoice.invalidated",
            data={"invoice_id": str(invoice_id)},
        )
        logger.info(f"Invoice {invoice_id} validated successfully")

    await db.flush()
    return {"status": invoice.status.value, "errors": errors}


# validate logic
def _validate_invoice(invoice: Invoice, extracted_data: dict, db) -> list[str]:
    """
    Run business rule validation on extracted invoice data.
    Return a list of error codes. Empty list = valid.
    """
    errors = []

    # Rule 1: Invoice number must be present
    if not invoice.invoice_number:
        errors.append("MISSING_INVOICE_NUMBER")
    
    # Rule 2: Check for duplicate invoice (same supplier + invoice number)
    # Note: In async context we'd need to await, but this is called inline
    # In production this owuld be an async check - simplified here
    if invoice.invoice_number:
        # Duplicate check happens at the DB level via unique constraints
        pass


    # Rule 3: Line item totals must add up
    if invoice.line_items:
        calculated_subtotal = sum(
            Decimal(str(item.get("line_total", 0))) for item in invoice.line_items
        )
        if invoice.subtotal is not None:
            diff = abs(calculated_subtotal - invoice.subtotal)
            if diff > Decimal("0.05"):
                errors.append(f"SUBTOTAL_MISMATCH: calculated={calculated_subtotal}, declared={invoice.subtotal}")
    
    # Rule 4: VAT Calculation check
    for item in invoice.line_items:
        line_total = Decimal(str(item.get("line_total", 0)))
        declared_vat = Decimal(str(item.get("vat", 0)))
        # Standard UK VAT is 20%
        expected_vat = line_total * Decimal("0.20")
        if declared_vat > 0 and abs(declared_vat - expected_vat) > Decimal("0.05"):
            errors.append(f"VAT_MISMATCH_LINE_{item.get('line_number', '?')}")
        
    # Rule 5: OCR confidence threshold
    if invoice.ocr_confidence < 0.85:
        errors.append(f"LOW_OCR_CONFIDENCE: {invoice.ocr_confidence:.2f}")
    
    # Rule 6: Grand total must be present and positive
    if invoice.grand_total is None or invoice.grand_total <= 0:
        errors.append("INVALID GRAND TOTAL")
    
    return errors


# --- Three way matching ---

@router.post("/invoices/{invoice_id}/match")
async def three_way_match(
    invoice_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
    publisher: EventPublisher = Depends(get_publisher),
):
    """
    Three-way match: PO - Invoice - GRN
    All Three must agree on quantities and prices within tolerance.
    Auto-approves if matched; routes to exception queue if not.
    """
    invoice = await db.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")

    if invoice.status not in [InvoiceStatus.VALIDATED, InvoiceStatus.EXCEPTION]:
        raise HTTPException(422, f"Invoice must be validated first. Current status: {invoice.status.value}")


    # check PO reference exists
    if not invoice.po_number:
        invoice.status = InvoiceStatus.EXCEPTION
        invoice.validation_errors = [*invoice.validation_errors, "NO_PO_REFERENCE"]
        await db.flush()
        return {"status": "exeption", "errors": ["NO_PO_REFERENCE"]}
    
    # find the PO
    result = await db.execute(
        select(PurchaseOrder).where(PurchaseOrder.po_number == invoice.po_number)
    )

    po = result.scalar_one_or_none()
    if not po:
        invoice.status = InvoiceStatus.EXCEPTION
        invoice.validation_errors = [*invoice.validation_errors, f"PO_NOT_FOUND: {invoice.po_number}"]
        await db.flush()
        return {"status": "exception", "errors": [f"PO_NOT_FOUND: {invoice.po_number}"]}
    
    # find the GRN
    result = await db.execute(
        select(GoodsReceivedNote).where(GoodsReceivedNote.po_id == po.id)
    )
    grn = result.scalar_one_or_none()
    if not grn:
        invoice.status = InvoiceStatus.AWAITING_GRN
        await db.flush()
        return {"status": "awaiting_grn", "message": "GRN not yet received"}
    
    # --- peform three-match ---
    match_errors = []

    # Match 1: Invoice line items vs PO Line items
    po_items_by_sku = {item.get("sku"): item for item in po.line_items}

    for inv_line in invoice.line_items:
        sku = inv_line.get("sku", "")
        po_line = po_items_by_sku.get(sku)

        if not po_line:
            match_errors.append(f"SKU {sku} on invoice but not on PO")
            continue

        # Quantity check: invoice qty must not exceed PO qty
        inv_qty = int(inv_line.get("quantity",0))
        po_qty = int(po_line.get("quantity", 0))
        if inv_qty > po_qty:
            match_errors.append(f"SKU {sku}: invoiced qty {inv_qty} > PO qty {po_qty}")
        
        # Price check: within 2% tolerance
        inv_price = Decimal(str(inv_line.get("unit_price", 0)))
        po_price = Decimal(str(po_line.get("unit_price", 0)))
        if po_price > 0:
            price_diff = abs(inv_price - po_price) / po_price
            if price_diff > Decimal("0.02"):
                match_errors.append(
                    f"SKU {sku}: price mismatch (invoice: {inv_price}, PO: {po_price})"
                )
    
    # Match 2: GRN vs PO (quantities actually received)
    for grn_line in grn.line_items:
        qty_ordered = int(grn_line.get("quantity_ordered", 0))
        qty_received = int(grn_line.get("quantity_received", 0))
        if qty_received < qty_ordered:
            match_errors.append(
                f"Short delivery: {grn_line.get('sku', '?')} "
                f"received {qty_received}/{qty_ordered}"
            )
        if grn_line.get("condition") == "damaged":
            match_errors.append(f"Damaged goods: {grn_line.get('sku', '?')}")
    

    # ---- Result ----
    if match_errors:
        invoice.status = InvoiceStatus.EXCEPTION
        invoice.validation_errors = match_errors
        publisher.publish(
            topic="document-events",
            event_type="invoice.exception",
            data={"invoice_id": str(invoice_id), "errors": match_errors},
        )
        await db.flush()
        logger.info(f"Invoice {invoice_id} match failed: {len(match_errors)} issues")
        return {"status": "exception", "errors": match_errors}
    else:
        invoice.status = InvoiceStatus.APPROVED
        invoice.approved_at = datetime.now(timezone.utc)
        invoice.approved_by = None  # auto-approved
        invoice.validation_errors = []
        publisher.publish(
            topic="document-events",
            event_type="invoice.approved",
            data={
                "invoice_id": str(invoice_id),
                "po_number": invoice.po_number,
                "amount": str(invoice.grand_total),
                "supplier_id": str(invoice.supplier_id),
            },
        )
        await db.flush()
        logger.info(f"Invoice {invoice_id} auto-approved via three-way match")
        return {"status": "approved"}



# ---- Exception QUEUE ----
@router.get("/invoices/exceptions", response_model=list[InvoiceResponse])
async def list_exceptions(
    supplier_id: UUID | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "finance_approver")),
):
    """List all invoices in exception state for manual review."""
    query = select(Invoice).where(Invoice.status == InvoiceStatus.EXCEPTION)
    if supplier_id:
        query = query.where(Invoice.supplier_id == supplier_id)
    query = query.order_by(Invoice.received_at.desc()).offset((page - 1) * size).limit(size)
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/invoices/{invoice_id}/approve", response_model=InvoiceResponse)
async def manually_approve(
    invoice_id: UUID,
    payload: ManualApproveRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "finance_approver")),
    publisher: EventPublisher = Depends(get_publisher),
):
    """Manually approve an invoice that failed validation or matching."""
    invoice = await db.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")

    if invoice.status != InvoiceStatus.EXCEPTION:
        raise HTTPException(422, f"Invoice not in exception state. Current: {invoice.status.value}")

    invoice.status = InvoiceStatus.APPROVED
    invoice.approved_at = datetime.now(timezone.utc)
    invoice.approved_by = user.user_id

    # Audit log
    audit = InvoiceAuditLog(
        invoice_id=invoice_id,
        action="manual_approve",
        actor_id=user.user_id,
        notes=payload.notes,
    )
    db.add(audit)
    await db.flush()
    await db.refresh(invoice)

    publisher.publish(
        topic="document-events",
        event_type="invoice.approved",
        data={
            "invoice_id": str(invoice_id),
            "amount": str(invoice.grand_total),
            "supplier_id": str(invoice.supplier_id),
            "approval_type": "manual",
        },
    )

    logger.info(f"Invoice {invoice_id} manually approved by {user.user_id}")
    return invoice



# =============================================================================
# PURCHASE ORDER ENDPOINTS
# =============================================================================


_po_counter = 0

@router.post("/purchase-orders", response_model=POResponse, status_code=201)
async def create_purchase_order(
    payload: CreatePORequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
    publisher: EventPublisher = Depends(get_publisher),
):
    """Create a purchase order"""
    global _po_counter
    _po_counter += 1
    po_number = f"PO-{datetime.now().strftime('%Y')}-{_po_counter:06d}"

    items_data = [
        {k: str(v) if isinstance(v, Decimal) else v for k, v in item.model_dump().items()}
        for item in payload.line_items
    ]

    subtotal = sum(
        Decimal(str(item.unit_price)) * item.quantity for item in payload.line_items
    )
    vat_total = subtotal * Decimal("0.02")
    grand_total = subtotal + vat_total

    po = PurchaseOrder(
        po_number=po_number,
        supplier_id=payload.supplier_id,
        store_id=payload.store_id,
        line_items=items_data,
        subtotal=subtotal,
        vat_total=vat_total,
        grand_total=grand_total,
        expected_delivery_date=payload.expected_delivery_date,
    )
    db.add(po)
    await db.flush()
    await db.refresh(po)

    publisher.publish(
        topic="document-events",
        event_type="po.created",
        data={"po_id": str(po.id), "po_number": po.po_number, "supplier_id": str(po.supplier_id)},
    )

    logger.info(f"PO created: {po.po_number}")
    return po

@router.get("/purchase-orders/{po_number}", response_model=POResponse)
async def get_purchase_order(
    po_number: str,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    result = await db.execute(
        select(PurchaseOrder).where(PurchaseOrder.po_number == po_number)
    )
    po = result.scalar_one_or_none()
    if not po:
        raise HTTPException(404, "Purchase order not found")
    return po


@router.get("/purchase-orders", response_model=list[POResponse])
async def list_purchase_orders(
    status: str | None = None,
    supplier_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(verify_token),
):
    query = select(PurchaseOrder)
    if status:
        query = query.where(PurchaseOrder.status == POStatus(status))
    if supplier_id:
        query = query.where(PurchaseOrder.supplier_id == supplier_id)
    query = query.order_by(PurchaseOrder.created_at.desc())
    result = await db.execute(query)
    return result.scalars().all()


# =============================================================================
# GOODS RECEIVED NOTE ENDPOINTS
# =============================================================================


@router.post("/grn", response_model=GRNResponse, status_code=201)
async def create_grn(
    payload: CreateGRNRequest,
    db: AsyncSession = Depends(get_db),
    user: TokenPayload = Depends(require_role("admin", "store_manager")),
):
    """Record receipt of goods against a purchase order."""
    po = await db.get(PurchaseOrder, payload.po_id)
    if not po:
        raise HTTPException(404, "Purchase order not found")

    grn = GoodsReceivedNote(
        po_id=payload.po_id,
        received_by=user.user_id,
        line_items=[item.model_dump() for item in payload.line_items],
        notes=payload.notes,
    )
    db.add(grn)

    # Update PO status
    po.status = POStatus.FULFILLED
    await db.flush()
    await db.refresh(grn)

    logger.info(f"GRN created for PO {po.po_number}")
    return grn


# =============================================================================
# INTERNAL ENDPOINTS (called by Cloud Scheduler)
# =============================================================================


@router.post("/internal/purchase-orders/auto-send")
async def auto_send_draft_pos(
    db: AsyncSession = Depends(get_db),
):
    """Cloud Scheduler job: auto-send POs that have been in draft for 24+ hours."""
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    result = await db.execute(
        select(PurchaseOrder).where(
            PurchaseOrder.status == POStatus.DRAFT,
            PurchaseOrder.created_at < cutoff,
        )
    )
    pos = result.scalars().all()

    sent_count = 0
    for po in pos:
        po.status = POStatus.SENT
        po.sent_at = datetime.now(timezone.utc)
        sent_count += 1

    await db.flush()
    logger.info(f"Auto-sent {sent_count} draft POs")
    return {"sent_count": sent_count}








# =============================================================================
# HELPERS
# =============================================================================
def _safe_decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        cleaned = str(value).replace("£", "").replace("$", "").replace(",", "").strip()
        return Decimal(cleaned)
    except Exception:
        return None


def _safe_date(value) -> date | None:
    if value is None:
        return None
    
    try:
        if isinstance(value, date):
            return value
        for fmt in ["%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"]:
            try:
                return datetime.strptime(str(value), fmt).date()
            except ValueError:
                continue
        return None
    except:
        return None
