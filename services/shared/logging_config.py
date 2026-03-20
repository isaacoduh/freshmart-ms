import logging
import json
import sys
from datetime import datetime, timezone

class CloudLoggingFormatter(logging.Formatter):
    """
    Formats logs as JSON for Cloud Logging structured log ingestion.
    Cloud Run automatically picks up stdout JSON and indexes the fields,
    making them searchable and filterable in the Cloud Logging console.
    """

    SEVERITY_MAP = {
        logging.DEBUG: "DEBUG",
        logging.INFO: "INFO",
        logging.WARNING: "WARNING",
        logging.ERROR: "ERROR",
        logging.CRITICAL: "CRITICAL",
    }

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": self.SEVERITY_MAP.get(record.levelno, "DEFAULT"),
            "message": record.getMessage(),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        # include extra fields passed via logger.info("msg", extra={...})
        for key in [
            "correlation_id",
            "event_type",
            "topic",
            "order_id",
            "invoice_id",
            "user_id",
            "duration_ms",
            "product_id",
            "supplier_id",
        ]:
            if hasattr(record, key):
                entry[key] = getattr(record, key)
        
        if record.exc_info and record.exc_info[0]:
            entry["exception"] = self.formatException(record.exc_info)
        
        return json.dumps(entry)


def setup_logging(service_name: str, level: int = logging.INFO):
    """Call once at service startup in the lifespan handler."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(CloudLoggingFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # suppress noisy library loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("google.cloud.pubsub_v1").setLevel(logging.WARNING)
    logging.getLogger("grpc").setLevel(logging.WARNING)

    logging.info(f"{service_name} logging initialized")