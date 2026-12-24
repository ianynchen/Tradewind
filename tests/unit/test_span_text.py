"""`WithoutText`: the copy of a span that an address without text gets."""

from __future__ import annotations

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags

from tradewind import TEXT_ATTRIBUTES
from tradewind.adapters.span_text import WithoutText

_SECRET = "text-that-must-not-leave"


class _Keep(SpanExporter):
    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def export(self, spans: tuple[ReadableSpan, ...] | list[ReadableSpan]) -> SpanExportResult:
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS


def _context(span_id: int) -> SpanContext:
    return SpanContext(1, span_id, is_remote=False, trace_flags=TraceFlags(1))


def test_the_copy_keeps_the_frame_and_drops_the_text() -> None:
    text = sorted(TEXT_ATTRIBUTES)[0]
    span = ReadableSpan(
        name="turn",
        context=_context(2),
        parent=_context(1),
        resource=Resource({"service.name": "app-1"}),
        attributes={text: _SECRET, "error.message": _SECRET, "tradewind.backend": "fake"},
        events=[
            Event("exception", {"exception.type": "ValueError", "exception.message": _SECRET}, 5),
            Event("note", {"text": _SECRET}, 6),
        ],
        links=[Link(_context(3), {"text": _SECRET})],
        kind=SpanKind.CLIENT,
        instrumentation_scope=InstrumentationScope("app"),
        status=Status(StatusCode.ERROR, _SECRET),
        start_time=10,
        end_time=20,
    )
    kept = _Keep()

    WithoutText(kept).export([span])

    [copy] = kept.spans
    assert (copy.name, copy.context, copy.parent) == ("turn", span.context, span.parent)
    assert (copy.start_time, copy.end_time, copy.kind) == (10, 20, SpanKind.CLIENT)
    assert copy.resource.attributes["service.name"] == "app-1"
    assert copy.instrumentation_scope == InstrumentationScope("app")
    assert copy.status.status_code == StatusCode.ERROR
    assert copy.status.description is None
    assert dict(copy.attributes or {}) == {"tradewind.backend": "fake"}
    assert [(e.name, dict(e.attributes or {})) for e in copy.events] == [
        ("exception", {"exception.type": "ValueError"})
    ]
    assert [(link.context, dict(link.attributes or {})) for link in copy.links] == [
        (_context(3), {})
    ]
    assert _SECRET not in copy.to_json()
