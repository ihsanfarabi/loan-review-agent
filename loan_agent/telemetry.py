"""Tracing with OpenTelemetry. Spans go nowhere until setup() exports them or capture() keeps them.

Attributes carry ids, document kinds, token counts, costs and timings only: never document text,
applicant names or employers.
"""

import os
import threading
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from langgraph.errors import GraphInterrupt
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

tracer = trace.get_tracer("loan_agent")


_exporting = False
_memory = None
_lock = threading.Lock()  # setup() and capture() may be called from several threads at once


def _provider():
    """The process's SDK tracer provider, installed on first use. Spans only leave it through a processor.

    The caller holds _lock. Returns the provider that is actually installed, so a processor added to it sees spans.
    """
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        # OTEL_SERVICE_NAME, when set, wins over the default name.
        attributes = {} if os.environ.get("OTEL_SERVICE_NAME") else {"service.name": "loan-review-agent"}
        trace.set_tracer_provider(TracerProvider(resource=Resource.create(attributes)))
    return cast(TracerProvider, trace.get_tracer_provider())


def setup() -> bool:
    """Export spans over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set. Returns whether it started exporting.

    Without the variable spans go nowhere. Safe to call more than once.
    """
    global _exporting
    if not (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    with _lock:
        if _exporting:
            return False
        _provider().add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        _exporting = True
    return True


def capture():
    """Keep finished spans in memory, for tests and the evaluation. Returns the one in-memory exporter."""
    global _memory
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    with _lock:
        if _memory is None:
            memory = InMemorySpanExporter()
            _provider().add_span_processor(SimpleSpanProcessor(memory))
            _memory = memory
        return _memory


def record_usage(span: Span, usage: dict | None) -> None:
    """Token counts and cost from a model answer's usage dict."""
    usage = usage or {}
    span.set_attribute("gen_ai.usage.input_tokens", usage.get("input_tokens") or 0)
    span.set_attribute("gen_ai.usage.output_tokens", usage.get("output_tokens") or 0)
    span.set_attribute("loan.cost_usd", float(usage.get("cost_usd") or 0.0))


def traced(node: Callable[[Any], dict]) -> Callable[[Any], dict]:
    """Run a graph node inside a span named after it.

    An interrupt is how a node pauses for a person, not a failure, so it is marked as such and not as an error.
    """

    @wraps(node)
    def run(state: Any) -> dict:
        attributes = {"loan.node": node.__name__, "loan.application_id": state["application_id"]}
        with tracer.start_as_current_span(
            f"node {node.__name__}", attributes=attributes, record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                return node(state)
            except GraphInterrupt:
                span.set_attribute("loan.interrupted", True)
                raise
            except BaseException as error:
                # Only the type: an exception's message can carry document text or names.
                span.set_attribute("error.type", type(error).__name__)
                span.set_status(Status(StatusCode.ERROR, type(error).__name__))
                raise

    return run
