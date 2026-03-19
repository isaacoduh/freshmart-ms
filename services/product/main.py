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
    """Startup: init DB + publisher. Shutdown: dispose engine"""
    settings = get_settings()

    setup_logging("product-serivce")
    logger.info(f"Starting product-service ({settings.environment})")

    # initialize database
    init_db(settings.database_url, echo=settings.database_echo)

    # intialize Pub/Sub publisher
    app.state.publisher = EventPublisher(
        project_id=settings.gcp_project_id,
        source_service="product-service"
    )

    yield

    await shutdown_db()
    logger.info("Product service shutdown")


def create_app()-> FastAPI:
    app = FastAPI(title="FreshMart Product Service", version="1.0.0", lifespan=lifespan)
    app.add_middleware(CorrelationIDMiddleware)
    app.include_router(router)
    return app


app = create_app()