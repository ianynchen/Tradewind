"""Shared set-up of the telemetry tests: a private `TracerProvider` with an
in-memory exporter, a private `MeterProvider` with an in-memory reader, and one
fake backend with a scripted ending.

A global OpenTelemetry provider can be set once for a process, so the fixtures
never set it: they swap `trace.get_tracer` and `metrics.get_meter` for the test
only. Each test gets its own provider, so nothing reaches another test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import ClassVar

import anyio
import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader, Metric
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tradewind.application import turn_metrics
from tradewind.application.config import NativeStoreConfig
from tradewind.application.ports import Backend, TurnContext
from tradewind.domain.errors import Unsupported
from tradewind.domain.events import Event, TurnCompleted, TurnFailed, TurnStarted
from tradewind.domain.models import (
    BackendName,
    Capabilities,
    NormalizedMessage,
    Profile,
    SessionRow,
    TurnResult,
)

MARKER = "MARK-7f3a"


class SpanLog:
    """The finished spans of one test."""

    def __init__(self, exporter: InMemorySpanExporter) -> None:
        self._exporter = exporter

    def finished(self) -> tuple[ReadableSpan, ...]:
        return self._exporter.get_finished_spans()

    def turns(self) -> list[ReadableSpan]:
        return [span for span in self.finished() if span.name == "turn"]


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[SpanLog]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    yield SpanLog(exporter)
    provider.shutdown()


class MetricLog:
    """The measurements of one test."""

    def __init__(self, reader: InMemoryMetricReader) -> None:
        self._reader = reader

    def all(self) -> dict[str, Metric]:
        """Each metric by its name. A read takes the exemplars out of the SDK."""
        data = self._reader.get_metrics_data()
        if data is None:
            return {}
        return {
            metric.name: metric
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }

    def points(self, name: str) -> list[HistogramDataPoint]:
        """The points of the histogram `name`, one for each set of attributes."""
        metric = self.all().get(name)
        return [] if metric is None else list(metric.data.data_points)  # type: ignore[arg-type]


@pytest.fixture
def fresh_instruments() -> Iterator[None]:
    """The test makes its own instruments, and leaves none to the next test."""
    turn_metrics._instruments.cache_clear()
    yield
    turn_metrics._instruments.cache_clear()


@pytest.fixture
def measured(
    fresh_instruments: None,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[MetricLog]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    yield MetricLog(reader)
    provider.shutdown()


def completed(
    text: str = "ok", *, usage: dict[str, int] | None = None, cost: float | None = None
) -> TurnCompleted:
    return TurnCompleted(
        result=TurnResult(
            turn_id="t",
            status="completed",
            end_reason="end_turn",
            final_text=text,
            usage=usage or {},
            cost_usd=cost,
        )
    )


class ScriptedBackend(Backend):
    """Yields `events`; then raises `raises` or waits (`wait_for_stop`: until
    `interrupt()`, else for ever) -- ending with no terminal event."""

    name: ClassVar[BackendName] = "langchain"

    def __init__(
        self,
        profile: Profile,
        events: list[Event],
        *,
        raises: Exception | None = None,
        wait: bool = False,
        wait_for_stop: bool = False,
    ) -> None:
        super().__init__(profile, NativeStoreConfig())
        self._events = events
        self._raises = raises
        self._wait = wait or wait_for_stop
        self._wait_for_stop = wait_for_stop
        self._stopped = anyio.Event()
        self.started = anyio.Event()

    def capabilities(self) -> Capabilities:
        return Capabilities(
            supports_system_prompt=True,
            supports_structured_output=False,
            supports_interactive_permissions=True,
            supports_in_process_tools=True,
            supports_native_resume=False,
            supports_fork=False,
            supports_transcript_read=False,
            supports_tool_round_cap=False,
            supports_turn_retry=False,
            supports_deny_reason=False,
        )

    async def run(self, ctx: TurnContext) -> AsyncIterator[Event]:
        yield TurnStarted(turn_id=ctx.turn_id)
        self.started.set()
        for event in self._events:
            yield event
        if self._raises is not None:
            raise self._raises
        if self._wait:
            await (self._stopped.wait() if self._wait_for_stop else anyio.sleep_forever())

    async def probe_native(self, session: SessionRow) -> bool:  # noqa: ARG002
        return False

    async def read_native_transcript(
        self,
        session: SessionRow,  # noqa: ARG002
        after_native_id: str | None,  # noqa: ARG002
    ) -> list[NormalizedMessage]:
        raise Unsupported("fake backend has no native transcript")

    async def interrupt(self, session_id: str) -> None:  # noqa: ARG002
        self._stopped.set()


def failed(error: str) -> TurnFailed:
    return TurnFailed(turn_id="t", error=error)
