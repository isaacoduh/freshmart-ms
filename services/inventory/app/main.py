import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.database import init_db, shutdown_db
from app.core.events import EventPublisher
from app.core.logging_config import setup_logging
from app.core.middleware import CorrelationIDMiddleware
from app.api.routes import router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging("inventory-service")
    logger.info(f"Starting inventory-service ({settings.environment})")
    init_db(settings.database_url, echo=settings.database_echo)
    app.state.publisher = EventPublisher(
        project_id=settings.gcp_project_id,
        source_service="inventory-service",
    )
    yield
    await shutdown_db()
    logger.info("Inventory service shutdown")


def create_app() -> FastAPI:
    app = FastAPI(title="FreshMart Inventory Service", version="1.0.0", lifespan=lifespan)
    app.add_middleware(CorrelationIDMiddleware)
    app.include_router(router)
    return app


app = create_app()
