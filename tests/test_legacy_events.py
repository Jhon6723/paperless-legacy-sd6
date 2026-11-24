from datetime import date
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paperless_acl_parser import events, legacy_marker, parser, signals


def test_receiver_queues_only_marked_documents_after_commit(tmp_path, monkeypatch):
    callbacks = []
    monkeypatch.setitem(sys.modules, "django.db", SimpleNamespace(
        transaction=SimpleNamespace(on_commit=lambda callback, **kwargs: callbacks.append(callback)),
    ))
    monkeypatch.setitem(sys.modules, "django", SimpleNamespace())
    monkeypatch.setattr(parser, "_marker_dir", lambda: tmp_path / "markers")
    monkeypatch.setattr(signals, "read_permissions", lambda doc: {"owner_user_id": 2})
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("PAPERLESS_OCR_EVENT_OUTBOX_DIR", str(outbox))
    original = tmp_path / "document.pdf"
    original.write_bytes(b"original pdf")
    document = SimpleNamespace(
        pk=42, content="Texto de prueba", page_count=1, created=date(2026, 11, 23),
        title="Prueba", correspondent=None, document_type=None, root_document=None,
        tags=Mock(), refresh_from_db=Mock(), _state=SimpleNamespace(db="default"),
    )
    document.tags.order_by.return_value.values_list.return_value = ["prueba"]

    signals.on_document_finished(None, document, original)
    assert callbacks == []

    checksum = legacy_marker.file_md5(original)
    marker = legacy_marker.write_marker(parser._marker_dir(), checksum, {"correlation_id": "test"})
    signals.on_document_finished(None, document, original)
    assert len(callbacks) == 1 and not outbox.exists() and marker.exists()
    callbacks.pop()()

    assert not marker.exists()
    pending, = outbox.glob("*.json")
    body = json.loads(pending.read_text())["body"]
    assert body["job_id"] == "legacy-42"
    assert body["external_reference"] == "paperless-42"
    assert body["result_ref"] == "/api/documents/42/download/"
    assert body["source"] == "paperless-legacy"
    assert body["metadata"]["permissions"] == {"owner_user_id": 2}
    signals.on_document_finished(None, document, original)
    assert callbacks == []


def test_retry_uses_same_message_id_and_waits_for_publish(tmp_path, monkeypatch):
    message_id = events.enqueue(tmp_path, {"job_id": "legacy-42", "correlation_id": "test"})
    publish = Mock(side_effect=[ConnectionError("broker down"), None])
    monkeypatch.setattr(events, "publish", publish)
    with pytest.raises(ConnectionError):
        events.drain(tmp_path, "amqp://broker")
    assert (tmp_path / f"{message_id}.json").exists()
    events.drain(tmp_path, "amqp://broker")
    assert not list(tmp_path.iterdir())
    assert publish.call_args_list[0] == publish.call_args_list[1]


def test_publish_uses_search_consumer_amqp_envelope(monkeypatch):
    import pika

    connection = Mock()
    monkeypatch.setattr(pika, "BlockingConnection", lambda params: connection)
    events.publish("amqp://guest:guest@localhost:5672/", {
        "message_id": "stable", "timestamp": 123, "body": {"correlation_id": "test"},
    })
    channel = connection.channel.return_value
    channel.confirm_delivery.assert_called_once_with()
    call = channel.basic_publish.call_args.kwargs
    assert (call["exchange"], call["routing_key"]) == ("ocr.events", "ocr.completed.v1")
    assert call["mandatory"] is True
    assert call["properties"].type == "OcrCompleted"
    assert call["properties"].message_id == "stable"
    assert call["properties"].headers == {"x-schema-version": 1}
    assert call["properties"].delivery_mode == 2
