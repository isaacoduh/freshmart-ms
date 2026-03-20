import json
import logging
import base64
from datetime import datetime, timezone

from google.cloud import pubsub_v1

logger = logging.getLogger(__name__)

class EventPublisher:
    """
    Wraps Google Cloud Pub/Sub for publishing domain events.

    Usage:
        publisher = EventPublisher(project_id="freshmart-platform-xxx", source_service="order-service")
        publisher.publish("order-events", "order.created", {"order_id": "abc-123"}) 
    """

    def __init__(self, project_id: str, source_service: str):
        self.project_id = project_id
        self.source_service = source_service
        self._client = None
    

    @property
    def client(self):
        if self._client is None:
            self._client = pubsub_v1.PublisherClient()
        return self._client
    
    def publish(self, topic: str, event_type: str, data: dict) -> str:
        topic_path = self.client.topic_path(self.project_id, topic)
        message_data = json.dumps(data, default=str).encode("utf-8")
        future = self.client.publish(
            topic_path,
            data=message_data,
            event_type=event_type,
            source_service=self.source_service,
            published_at=datetime.now(timezone.utc).isoformat(),
        )
        message_id=future.result(timeout=10)
        logger.info(
            f"Published {event_type} to {topic}",
            extra={"event_type": event_type, "topic": topic}
        )
        return message_id
    
    def parse_publish_push(push_body: dict) -> dict:
        """
        Parse a Pub/Sub push message received by a Cloud Run endpoint.

        Cloud Run receives push subscriptions as HTTP POST with this shape:
        {
            "message": {
                "data": "<base64-encoded JSON>",
                "attributes": {"event_type": "order.created", ...},
                "messageId": "123456"
            }
        }
        """
        message = push_body.get("message", {})
        data_b64 = message.get("data", "")
        data = json.loads(base64.b64decode(data_b64).decode("utf-8"))
        attributes = message.get("attributes", {})
        return {
            "message_id": message.get("messageId"),
            "event_type": attributes.get("event_type"),
            "source_service": attributes.get("source_service"),
            "published_at": attributes.get("published_at"),
            "data": data,
        }

def parse_pubsub_push(push_body: dict) -> dict:
    """Parse a Pub/Sub push message received by a Cloud Run endpoint."""
    import json
    import base64
    message = push_body.get("message", {})
    data_b64 = message.get("data", "")
    data = json.loads(base64.b64decode(data_b64).decode("utf-8"))
    attributes = message.get("attributes", {})
    return {
        "message_id": message.get("messageId"),
        "event_type": attributes.get("event_type"),
        "source_service": attributes.get("source_service"),
        "published_at": attributes.get("published_at"),
        "data": data,
    }


def parse_pubsub_push(push_body: dict) -> dict:
    """Parse a Pub/Sub push message received by a Cloud Run endpoint."""
    import json
    import base64
    message = push_body.get("message", {})
    data_b64 = message.get("data", "")
    data = json.loads(base64.b64decode(data_b64).decode("utf-8"))
    attributes = message.get("attributes", {})
    return {
        "message_id": message.get("messageId"),
        "event_type": attributes.get("event_type"),
        "source_service": attributes.get("source_service"),
        "published_at": attributes.get("published_at"),
        "data": data,
    }
