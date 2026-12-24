"""What does not leave the process: the text on a span, and the spans of the `mcp` library.

It loads the OpenTelemetry SDK, so only `telemetry_setup` imports it, and only when an address is
set."""

from collections.abc import Mapping, Sequence

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Link, Status
from opentelemetry.util.types import AnyValue

from tradewind.application.telemetry import TEXT_ATTRIBUTES

_EXCEPTION_TYPE = "exception.type"


class WithoutText(SpanExporter):
    """Gives `exporter` a copy of each span without its text."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([_without_text(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


def _without_text(span: ReadableSpan) -> ReadableSpan:
    """A copy, because all exporters share an ended span. The type of an exception stays. Another
    event, or an attribute of a link, can hold any text, so none stays."""
    return ReadableSpan(
        name=span.name,
        context=span.context,  # type: ignore[misc]  # the SDK gives it no type
        parent=span.parent,
        resource=span.resource,
        attributes=_kept(span.attributes or {}),
        events=[
            Event(event.name, {_EXCEPTION_TYPE: event.attributes[_EXCEPTION_TYPE]}, event.timestamp)
            for event in span.events
            if event.attributes and _EXCEPTION_TYPE in event.attributes
        ],
        links=[Link(link.context) for link in span.links],
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def _kept(attributes: Mapping[str, AnyValue]) -> dict[str, AnyValue]:
    return {key: value for key, value in attributes.items() if key not in TEXT_ATTRIBUTES}


def is_from_mcp(span: ReadableSpan) -> bool:
    """The `mcp` library makes a span for each tool call, which has a span of ours already."""
    scope = span.instrumentation_scope
    return scope is not None and scope.name == "mcp-python-sdk"


class QueueWithoutMcp(BatchSpanProcessor):
    """The standard queue, for all spans but those of the `mcp` library."""

    def on_end(self, span: ReadableSpan) -> None:
        if not is_from_mcp(span):
            super().on_end(span)
