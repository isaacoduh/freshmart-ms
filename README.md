# FreshMart Platform

A production-grade microservices ecommerce platform built on Google Cloud Platform, designed to simulate a grocery retailer's backend systems including product catalog, order management, inventory control, invoice processing with OCR, payment handling, and event-driven service communication.

Built as a hands-on learning project to understand GCP microservices architecture — specifically the patterns used in enterprise retail platforms: Cloud Run, Cloud Functions, Pub/Sub, Document AI, Cloud SQL, and Stripe.

## Architecture

```
                         ┌──────────────────┐
                         │  Cloud Load       │
                         │  Balancer         │
                         └────────┬─────────┘
                                  │
         ┌────────────┬───────────┼───────────┬────────────┐
         ▼            ▼           ▼           ▼            ▼
   ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
   │ Product  │ │  Order   │ │Inventory │ │ Document │ │ Payment  │
   │ Service  │ │ Service  │ │ Service  │ │ Service  │ │ Service  │
   │ :8001    │ │ :8002    │ │ :8003    │ │ :8004    │ │ :8005    │
   └────┬─────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘
        │            │            │            │            │
        └────────────┴────────────┴─────┬──────┴────────────┘
                                        │
                         ┌──────────────┴──────────────┐
                         │   Cloud Pub/Sub Event Bus    │
                         └──────────────┬──────────────┘
                                        │
                    ┌───────────────────┼──────────────┐
                    ▼                   ▼              ▼
             ┌────────────┐   ┌──────────────┐  ┌──────────┐
             │    OCR      │   │   Cloud      │  │  Cloud   │
             │  Processor  │   │  Scheduler   │  │   SQL    │
             │Cloud Func.  │   │  (3 jobs)    │  │ Postgres │
             └──────┬──────┘   └──────────────┘  └──────────┘
                    │
             ┌──────┴──────┐
             │ Document AI │
             │Invoice Parse│
             └─────────────┘
```

## Services

| Service | Port | Tech | Purpose |
|---------|------|------|---------|
| **Product** | 8001 | FastAPI + Cloud Run | Catalog management, categories, pricing, GCS image uploads |
| **Order** | 8002 | FastAPI + Cloud Run | Order lifecycle with state machine (pending → confirmed → picking → dispatched → delivered) |
| **Inventory** | 8003 | FastAPI + Cloud Run | Stock levels per store, reservations with `SELECT FOR UPDATE`, reorder threshold alerts |
| **Document** | 8004 | FastAPI + Cloud Run | Invoice upload, OCR processing, PO management, GRN recording, three-way matching |
| **Payment** | 8005 | FastAPI + Cloud Run | Stripe PaymentIntent creation, webhook handling, refunds |
| **OCR Processor** | — | Cloud Function (gen2) | GCS event trigger → Document AI invoice parser → posts results to Document Service |

## GCP Services Used

| Service | Purpose | Cost |
|---------|---------|------|
| Cloud Run | Stateless HTTP services (autoscaled containers) | Free tier |
| Cloud Functions (gen2) | Event-driven OCR processing | Free tier |
| Cloud Pub/Sub | Async event bus between all services | Free tier |
| Cloud SQL (PostgreSQL 15) | Relational data — one database per service | ~£9/mo |
| Cloud Storage | Invoice PDFs, product images | ~£0.50/mo |
| Document AI | Invoice OCR extraction (invoice parser processor) | Free (1K pages) |
| Cloud Scheduler | Cron jobs (auto-send POs, retry OCR, payment alerts) | Free (3 jobs) |
| Secret Manager | DB credentials, JWT secret, Stripe keys | ~£0.50/mo |
| Artifact Registry | Docker image storage for Cloud Run | ~£1/mo |

## Event-Driven Communication

Services communicate asynchronously through Pub/Sub. Each event has a producer, consumer(s), and a typed schema:

```
order.created     → payment-service       (auto-create PaymentIntent)
order.confirmed   → inventory-service     (decrement stock)
order.cancelled   → inventory-service     (release reservations)

payment.captured  → order-service         (auto-confirm order)
payment.failed    → order-service         (mark order failed)

inventory.restock → document-service      (auto-generate purchase order)

invoice.received  → ocr-processor         (extract entities via Document AI)
invoice.validated → document-service      (trigger three-way matching)
invoice.approved  → payment-service       (schedule supplier payment)
invoice.exception → notification-service  (alert finance team)
```

## Document Processing Pipeline

The core business logic — this is how invoices flow through the system:

```
Supplier uploads PDF
        │
        ▼
  GCS bucket (invoices/incoming/)
        │
        ▼  ← Eventarc trigger
  OCR Cloud Function
        │
        ├──→ Document AI Invoice Parser
        │         │
        │         ▼
        │    Extracted entities (invoice number, PO ref,
        │    line items, totals, dates, confidence score)
        │
        ▼
  Document Service: Validation
        │
        ├── Rule 1: Invoice number present?
        ├── Rule 2: Duplicate check (supplier + invoice number)
        ├── Rule 3: Line item totals match declared subtotal?
        ├── Rule 4: VAT calculations correct?
        ├── Rule 5: OCR confidence ≥ 85%?
        └── Rule 6: Grand total present and positive?
        │
        ▼
  Three-Way Matching
        │
        ├── PO ↔ Invoice (quantities and prices within 2% tolerance)
        ├── Invoice ↔ GRN (quantities actually received)
        └── PO ↔ GRN (expected vs delivered)
        │
        ├── Match ──→ Auto-approve → Queue for payment
        └── Mismatch → Exception queue → Manual review UI
```

## Project Structure

```
freshmart-platform/
├── services/
│   ├── shared/              # Core library (config, db, events, auth, logging)
│   ├── product/             # Product catalog + pricing
│   │   ├── app/
│   │   │   ├── api/         # Routes + Pydantic schemas
│   │   │   ├── models/      # SQLAlchemy models
│   │   │   ├── core/        # Shared core (copied per service)
│   │   │   └── main.py      # FastAPI entrypoint
│   │   ├── alembic/         # DB migrations
│   │   ├── Dockerfile
│   │   └── requirements.txt
│   ├── order/               # Order lifecycle + state machine
│   ├── inventory/           # Stock management + reservations
│   ├── document/            # Invoice, PO, GRN + three-way matching
│   └── payment/             # Stripe integration + webhooks
├── functions/
│   └── ocr_processor/       # GCS trigger → Document AI → Document Service
├── scripts/                 # GCP setup + teardown scripts
└── docs/
```

## Shared Core Library

Every service copies `services/shared/` into its own `app/core/` directory to keep deployments independent:

- **config.py** — Pydantic Settings with env var loading
- **database.py** — Async SQLAlchemy engine + session factory
- **events.py** — Pub/Sub publisher wrapper + push message parser
- **auth.py** — JWT creation/verification + role-based access control
- **logging_config.py** — Structured JSON logging for Cloud Logging
- **middleware.py** — Correlation ID middleware for distributed tracing

## Key Patterns Demonstrated

**Database-per-service** — Each service owns its schema. Cross-service data access goes through API calls (sync for reads) or Pub/Sub events (async for writes).

**Event sourcing via Pub/Sub** — State changes publish events. Consumers are decoupled from producers. Dead letter queues catch failed messages. Message filters route events to the right subscription.

**State machine** — Order status transitions are enforced in code. Only valid transitions are allowed (e.g., `confirmed → picking` is valid, `confirmed → delivered` is not). Every transition is audit-logged.

**Pessimistic locking** — Inventory uses `SELECT FOR UPDATE` to prevent race conditions during stock reservation. Two concurrent orders can't reserve the same stock.

**Three-way matching** — Invoice validation compares three documents (PO, Invoice, GRN) with configurable tolerance thresholds. Mismatches route to an exception queue for manual review.

**Idempotency** — Stripe calls use `idempotency_key` to prevent double charges. Pub/Sub handlers check for existing records before processing.

**Cloud Run + Cloud SQL auth** — Services connect via Unix socket (`/cloudsql/...`) rather than public IP. Each service has its own least-privilege service account.

## Local Development

### Prerequisites

- Python 3.12+
- Docker
- gcloud CLI (authenticated)
- Stripe CLI
- PostgreSQL client (psql)

### Setup

```bash
# Clone and create venv
git clone <repo-url>
cd freshmart-platform
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-base.txt

# Copy .env.example to .env and fill in values
cp .env.example .env
```

### Running a service locally

```bash
cd services/product
export DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/product_db"
export GCP_PROJECT_ID="your-project-id"
PYTHONPATH=. python -m uvicorn app.main:app --reload --port 8001
```

### Running migrations

```bash
cd services/product
export DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/product_db"
python -m alembic revision --autogenerate -m "description"
python -m alembic upgrade head
```

## Deploying to GCP

### Deploy a Cloud Run service

```bash
export PROJECT_ID="your-project-id"

gcloud run deploy product-service \
    --source=./services/product \
    --region=europe-west2 \
    --service-account="product-svc@${PROJECT_ID}.iam.gserviceaccount.com" \
    --add-cloudsql-instances="${PROJECT_ID}:europe-west2:freshmart-db" \
    --set-env-vars="SERVICE_NAME=product-service,GCP_PROJECT_ID=${PROJECT_ID}" \
    --set-secrets="DATABASE_URL=product-database-url:latest,JWT_SECRET=jwt-secret:latest" \
    --min-instances=0 --max-instances=3 --memory=512Mi --cpu=1 \
    --allow-unauthenticated
```

### Deploy the OCR Cloud Function

```bash
gcloud functions deploy ocr-processor \
    --gen2 --runtime=python312 --region=europe-west2 \
    --source=./functions/ocr_processor \
    --entry-point=handle_gcs_event \
    --trigger-event-filters="type=google.cloud.storage.object.v1.finalized" \
    --trigger-event-filters="bucket=${PROJECT_ID}-supplier-documents" \
    --service-account="ocr-func@${PROJECT_ID}.iam.gserviceaccount.com" \
    --memory=512MB --timeout=300s
```

### Wire Pub/Sub push subscriptions

```bash
gcloud pubsub subscriptions modify-push-config payment-on-order-created \
    --push-endpoint="https://payment-service-xxx.europe-west2.run.app/api/v1/events/order-created" \
    --push-auth-service-account="payment-svc@${PROJECT_ID}.iam.gserviceaccount.com"
```

## API Examples

### Create a category
```bash
curl -X POST http://localhost:8001/api/v1/categories \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"name": "Fresh Produce", "slug": "fresh-produce", "sort_order": 1}'
```

### Create a product
```bash
curl -X POST http://localhost:8001/api/v1/products \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"sku": "FM-BANANA-001", "name": "Fairtrade Bananas", "category_id": "...", "supplier_id": "...", "base_price": 0.85, "vat_rate": 0.00}'
```

### Place an order
```bash
curl -X POST http://localhost:8002/api/v1/orders \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"customer_id": "...", "store_id": "...", "items": [{"product_id": "...", "sku": "FM-BANANA-001", "quantity": 3, "unit_price": 0.85, "vat_rate": 0.00}]}'
```

### Upload an invoice
```bash
curl -X POST "http://localhost:8004/api/v1/invoices/upload?supplier_id=..." \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@invoice.pdf;type=application/pdf"
```

### Run three-way matching
```bash
curl -X POST http://localhost:8004/api/v1/invoices/{invoice_id}/match \
  -H "Authorization: Bearer $TOKEN"
```

### Create a Stripe payment
```bash
curl -X POST http://localhost:8005/api/v1/payments \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"order_id": "...", "amount": 7.05, "currency": "GBP"}'
```

## Teardown

```bash
# Delete the entire GCP project (stops all billing immediately)
gcloud projects delete $PROJECT_ID --quiet
```

## Tech Stack

- **Language**: Python 3.12
- **Framework**: FastAPI + Uvicorn
- **ORM**: SQLAlchemy 2.0 (async)
- **Database**: PostgreSQL 15 (Cloud SQL)
- **Migrations**: Alembic
- **Event Bus**: Google Cloud Pub/Sub
- **Containers**: Docker + Cloud Run
- **Serverless**: Cloud Functions (gen2)
- **OCR**: Google Document AI (Invoice Parser)
- **Payments**: Stripe (PaymentIntent API)
- **Storage**: Google Cloud Storage
- **Secrets**: Google Secret Manager
- **Auth**: JWT (PyJWT) with role-based access control
- **Logging**: Structured JSON for Cloud Logging

## License

Private learning project. Not for production use.