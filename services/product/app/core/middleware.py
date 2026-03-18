import uuid
import time
import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

logger = logging.getLogger(__name__)

class CorrelationIDMiddleware(BaseHTTPMiddleware):
    """
    Adds a correlation ID to every request for distributed tracing.

    How it works:
    - if the incoming request has X-Correlation-ID (set by the API gateway or another upstream service), reuse it
    - otherwise generate a new UUID
    - attach it to request.state so handlers can access it
    - include it in the response headers.
    - log it with every request for Cloud Trace correlation.

    In cloud logging, you can search by correlation_id to trace a single request across multiple services.
    """

    async def dispatch(self, request: Request, call_next):
        correlation_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
        request.state.correlation_id = correlation_id

        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)

        response.headers["X-Correlation-ID"] = correlation_id

        logger.info(
            f"{request.method} {request.url.path} -> {response.status_code} ({duration_ms}ms)",
            extra={"correlation_id": correlation_id, "duration_ms": duration_ms}
        )

        return response