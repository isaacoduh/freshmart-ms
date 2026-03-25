"""
OCR Processor Cloud Function (Gen2)
Triggered when a file lands in the supplier-documents bucket.
Calls Document AI Invoice Parser, posts results to Document Service.
"""
import json
import logging
import os
from decimal import Decimal, InvalidOperation

import functions_framework
import httpx
from cloudevents.http import CloudEvent
from google.cloud import documentai_v1 as documentai
from google.cloud import storage
from google.auth import default
from google.auth.transport.requests import Request as AuthRequest


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ocr-processor")

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "freshmart-platform-7054")
PROCESSOR_LOCATION = os.environ.get("PROCESSOR_LOCATION", "eu")
DOCAI_PROCESSOR_ID = os.environ.get("DOCAI_PROCESSOR_ID", "")
DOCUMENT_SERVICE_URL = os.environ.get("DOCUMENT_SERVICE_URL", "")

@functions_framework.cloud_event
def handle_gcs_event(cloud_event: CloudEvent):
    """Entry point - triggered by GCS finalize event."""
    data = cloud_event.data
    bucket_name = data["bucket"]
    blob_name = data["name"]
    content_type = data.get("contentType", "application/pdf")

    # only process files in invoices/incoming/
    if not blob_name.startswith("invoices/incoming/"):
        logger.info(f"Skipping non-invoice file: {blob_name}")
        return
    
    # get invoice_id from blob metadata
    storage_client = storage.Client()
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    blob.reload()

    invoice_id = blob.metadata.get("invoice_id") if blob.metadata else None
    if not invoice_id:
        logger.error(f"No invoice_id in metadata for {blob_name}")
        return
    
    logger.info(f"Invoice ID: {invoice_id}")

    # call document ai
    try:
        extracted_data = extract_with_document_ai(bucket_name, blob_name, content_type)
        logger.info(
            f"Extraction complete — confidence: {extracted_data.get('confidence', 0):.2f}, "
            f"line items: {len(extracted_data.get('line_items', []))}"
        )
    except Exception as e:
        logger.error(f"Document AI extraction failed: {e}", exc_info=True)
        extracted_data = {"error": str(e), "confidence": 0, "line_items": []}
    
    # post results to document service
    post_result_to_document_service(invoice_id, extracted_data)
    logger.info(f"Results posted to invoice {invoice_id}")


def extract_with_document_ai(bucket_name: str, blob_name: str, content_type: str) -> dict:
    """Call document AI Invoice parser and return structured data."""
    client = documentai.DocumentProcessorServiceClient()
    processor_name = client.processor_path(PROJECT_ID, PROCESSOR_LOCATION, DOCAI_PROCESSOR_ID)

    # read file from GCS
    storage_client = storage.Client()
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    content = blob.download_as_bytes()


    raw_document = documentai.RawDocument(content=content, mime_type=content_type)
    request = documentai.ProcessRequest(name=processor_name, raw_document=raw_document)
    result = client.process_document(request=request)
    document= result.document

    logger.info(f"Document AI returned {len(document.entities)} entities")

    # parse top-level entities
    entities = {}
    for entity in document.entities:
        entities[entity.type_] = {
            "value": entity.mention_text.strip(),
            "confidence": round(entity.confidence, 4),
            "normalized_value": (
                entity.normalized_value.text
                if entity.normalized_value and entity.normalized_value.text else None
            )
        }
    
    # parse line items
    line_items = []
    line_number = 0
    for entity in document.entities:
        if entity.type_ == "line_item":
            line_number += 1
            item = {}
            for prop in entity.properties:
                prop_type = prop.type_.replace("line_item/", "")
                item[prop_type] = prop.mention_text.strip()
            
            line_items.append({
                "line_number": line_number,
                "description": item.get("description", ""),
                "sku": item.get("product_code", ""),
                "quantity": _safe_number(item.get("quantity", "0")),
                "unit_price": _safe_number(item.get("unit_price", "0")),
                "line_total": _safe_number(item.get("amount","0")),
                "vat": _safe_number(item.get("tax", 0))
            })
    
    # overall confidence
    key_fields = ["invoice_id", "total_amount", "supplier_name"]
    confidences = [entities[f]["confidence"] for f in key_fields if f in entities]
    overall_confidence = min(confidences) if confidences else 0.0

    return {
        "invoice_number": _get_val(entities, "invoice_id"),
        "po_number": _get_val(entities, "purchase_order"),
        "supplier_name": _get_val(entities, "supplier_name"),
        "supplier_address": _get_val(entities, "supplier_address"),
        "invoice_date": _get_val(entities, "invoice_date"),
        "due_date": _get_val(entities, "due_date"),
        "subtotal": _get_val(entities, "net_amount"),
        "vat_total": _get_val(entities, "total_tax_amount"),
        "grand_total": _get_val(entities, "total_amount"),
        "currency": _get_val(entities, "currency") or "GBP",
        "line_items": line_items,
        "confidence": round(overall_confidence, 4),
        "entity_count": len(document.entities),
        "page_count": len(document.pages),
        "raw_entities": entities,
    }


def post_result_to_document_service(invoice_id: str, extracted_data: dict):
    """POST OCR results to document service. Uses ID token for cloud Run auth."""
    if not DOCUMENT_SERVICE_URL:
        logger.warning("Document_SERVICE_URL not set, skipping post")
        return
    
    # get ID token for service-to-service auth
    try:
        from google.oauth2 import id_token
        auth_request = AuthRequest()
        token = id_token.fetch_id_token(auth_request, DOCUMENT_SERVICE_URL)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    except Exception as e:
        logger.warning(f"Could not get ID token: {e}. Trying without auth")
        headers = {"Content-Type": "application/json"}

    url = f"{DOCUMENT_SERVICE_URL}/api/v1/internal/invoices/{invoice_id}/ocr-result"
    response = httpx.post(url, json=extracted_data, headers=headers, timeout=30.0)

    if response.status_code != 200:
        logger.error(f"Document service returned {response.status_code}: {response.text}")
        response.raise_for_status()

def _get_val(entities: dict, key: str) -> str | None:
    entity = entities.get(key)
    return (entity.get("normalized_value") or entity.get("value")) if entity else None

def _safe_number(value: str) -> str:
    if not value:
        return "0"
    cleaned = value.strip()
    for symbol in ["£", "$", "€", "GBP", "USD", "EUR"]:
        cleaned = cleaned.replace(symbol, "")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    cleaned = cleaned.replace(",", "").replace(" ", "").strip()
    try:
        return str(Decimal(cleaned))
    except InvalidOperation:
        logger.warning(f"Could not parse number: '{value}'")
        return "0"