import os
from functools import lru_cache

from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    # service identity
    service_name: str = "unknown"
    environment: str = "development"

    # database
    database_url: str = "postgresql+asyncpg://localhost:5432/dev_db"
    database_echo: bool = False

    # GCP
    gcp_project_id: str = ""
    gcp_region: str = "europe-west2"

    # Pub/Sub
    pubsub_emulator_host: str | None = None

    # Cloud Storage
    gcs_product_images_bucket: str = ""
    gcs_supplier_documents_bucket: str = ""

    # Auth
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expiry_minutes: int = 60

    # Stripe
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""

    # Document AI
    docai_processor_id: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

@lru_cache
def get_settings() -> Settings:
    return Settings()