"""The spans for the OTLP address: its exporter and its queue. The exporter reads the standard
variables when it is made."""

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from tradewind.adapters.mcp_spans import is_from_mcp
from tradewind.adapters.span_text import WithoutText


def otlp_queue(*, text: bool) -> BatchSpanProcessor:
    exporter = OTLPSpanExporter()
    return _Queue(exporter if text else WithoutText(exporter))


class _Queue(BatchSpanProcessor):
    """The standard queue, for all spans but those of the `mcp` library."""

    def on_end(self, span: ReadableSpan) -> None:
        if not is_from_mcp(span):
            super().on_end(span)

    def force_flush(self, timeout_millis: int | None = None) -> bool:  # noqa: ARG002
        # `close` empties it with `shutdown`; the flush in `Langfuse.shutdown` would wait here first.
        return True
