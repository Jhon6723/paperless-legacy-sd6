"""Persist legacy OCR events and publish them with RabbitMQ confirms."""

import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time

logger = logging.getLogger(__name__)
EXCHANGE = "ocr.events"
ROUTING_KEY = "ocr.completed.v1"


def build_event(document, marker, permissions):
    reference = f"/api/documents/{document.pk}/download/"
    return {
        "job_id": f"legacy-{document.pk}",
        "external_reference": f"paperless-{document.pk}",
        "artifact_ref": reference,
        "result_ref": reference,
        "options": {},
        "correlation_id": marker["correlation_id"],
        "text": document.content or "",
        "language": "und",
        "page_count": document.page_count or 0,
        "created_at": document.created.isoformat(),
        "source": "paperless-legacy",
        "metadata": {
            "title": document.title,
            "correspondent": getattr(document.correspondent, "name", ""),
            "document_type": getattr(document.document_type, "name", ""),
            "tags": list(document.tags.order_by("pk").values_list("name", flat=True)),
            "permissions": permissions,
        },
    }


def enqueue(directory, body):
    """Atomically expose a complete event to the publisher."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = f'{body["job_id"]}:{body["correlation_id"]}'
    message_id = hashlib.sha256(identity.encode()).hexdigest()
    event = {"message_id": message_id, "timestamp": int(time.time()), "body": body}

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, delete=False,
    ) as pending:
        path = Path(pending.name)
        try:
            json.dump(event, pending, ensure_ascii=False)
            pending.flush()
            os.fsync(pending.fileno())
            os.replace(path, directory / f"{message_id}.json")
        finally:
            path.unlink(missing_ok=True)
    return message_id


def publish(url, event):
    import pika

    params = pika.URLParameters(url)
    params.connection_attempts = 1
    params.socket_timeout = 5
    params.stack_timeout = 10
    params.blocked_connection_timeout = 10
    connection = pika.BlockingConnection(params)
    try:
        channel = connection.channel()
        channel.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
        channel.confirm_delivery()
        body = event["body"]
        channel.basic_publish(
            exchange=EXCHANGE,
            routing_key=ROUTING_KEY,
            body=json.dumps(body, ensure_ascii=False).encode(),
            mandatory=True,
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                type="OcrCompleted",
                headers={"x-schema-version": 1},
                message_id=event["message_id"],
                timestamp=event["timestamp"],
                correlation_id=body["correlation_id"],
            ),
        )
    finally:
        if connection.is_open:
            try:
                connection.close()
            except pika.exceptions.AMQPError:
                logger.warning("Could not close the AMQP connection cleanly")


def drain(directory, url):
    """Only the dedicated publisher drains this outbox."""
    for path in sorted(Path(directory).glob("*.json")):
        with path.open(encoding="utf-8") as pending:
            event = json.load(pending)
        publish(url, event)
        path.unlink()
        logger.info(
            "event=ocr_completed_published message_id=%s",
            event["message_id"],
        )


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    directory = os.environ["PAPERLESS_OCR_EVENT_OUTBOX_DIR"]
    url = os.environ["PAPERLESS_AMQP_URL"]
    delay = 2
    while True:
        try:
            drain(directory, url)
        except Exception as error:
            logger.warning("Outbox retry in %ss (%s)", delay, type(error).__name__)
            time.sleep(delay)
            delay = min(delay * 2, 60)
        else:
            delay = 2
            time.sleep(delay)


if __name__ == "__main__":
    main()
