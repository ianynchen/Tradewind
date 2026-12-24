"""The spans for LangFuse: its client, which reads the `LANGFUSE_*` variables when it is made.

The only module that imports `langfuse`."""

import base64
import os

from langfuse import Langfuse
from langfuse.span_filter import is_default_export_span
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanPatch
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter

from tradewind.adapters.mcp_spans import is_from_mcp
from tradewind.adapters.span_text import WithoutText

_OPERATION = "gen_ai.operation.name"


def langfuse_client(provider: TracerProvider, *, text: bool) -> Langfuse:
    """A client that sends the spans of `provider`; without `text` it sends no text of them."""
    exporter: SpanExporter | None = None  # the library makes its own
    if not text:
        # `mask_otel_spans` cannot reach an exception's message, and the upload of media in a
        # text comes before each hook.
        os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
        exporter = WithoutText(_exporter())
    return Langfuse(
        tracer_provider=provider,
        should_export_span=lambda span: is_default_export_span(span) and not is_from_mcp(span),
        mask_otel_spans=_let_turns_show_their_cost,
        span_exporter=exporter,
    )


def _exporter() -> SpanExporter:
    """An exporter to put `WithoutText` around, because the library does not give its own away. It
    has the library's address, sign-in, compression and timeout of 5 s, but fixed:
    `LANGFUSE_TIMEOUT`, `LANGFUSE_OTEL_COMPRESSION`, `LANGFUSE_OTEL_TRACES_EXPORT_PATH` and
    `LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES` have no effect on it."""
    keys = f"{os.environ['LANGFUSE_PUBLIC_KEY']}:{os.environ['LANGFUSE_SECRET_KEY']}"
    return OTLPSpanExporter(
        endpoint=os.environ["LANGFUSE_BASE_URL"].rstrip("/") + "/api/public/otel/v1/traces",
        headers={
            "Authorization": "Basic " + base64.b64encode(keys.encode()).decode(),
            "x-langfuse-ingestion-version": "4",
        },
        timeout=5,
        compression=Compression.Gzip,
    )


def _let_turns_show_their_cost(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
    """LangFuse's server ignores the model, the tokens and the cost of an `invoke_agent` span, so a
    generation goes there without that name."""
    without_name = OtelSpanPatch(delete_attributes=(_OPERATION,))
    return MaskOtelSpansResult(
        span_patches={
            key: without_name
            for key, span in params.spans.items()
            if span.attributes.get(_OPERATION) == "invoke_agent"
            and span.attributes.get("langfuse.observation.type") == "generation"
        }
    )
