import os
from functools import cache

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import NoOpTracer, Tracer


@cache
def get_acl_tracer() -> Tracer:
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return NoOpTracer()

    provider = TracerProvider(
        resource=Resource.create({"service.name": "paperless-legacy"}),
    )
    exporter = OTLPSpanExporter(
        endpoint=f"{endpoint.rstrip('/')}/v1/traces",
        timeout=2,
    )
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider.get_tracer("paperless_acl_parser")
