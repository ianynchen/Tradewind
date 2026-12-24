"""The metrics of a turn: how long it and each of its tool calls took, and which
failed. Names, units, attributes and buckets are those of OpenTelemetry's GenAI
conventions.

It imports the OpenTelemetry API only; with no SDK set up it does nothing. No id
and no text is an attribute: each value would be a new series.
"""

from __future__ import annotations

import logging
from functools import cache
from importlib.metadata import version

from opentelemetry import metrics, trace

_logger = logging.getLogger(__name__)

_TURN_BUCKETS = (
    *(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
    *(1800.0, 3600.0, 7200.0, 21600.0, 43200.0, 86400.0),
)
_TOOL_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)


@cache  # type: ignore[misc]  # its type in typeshed has Any
def _instruments() -> tuple[metrics.Histogram, metrics.Histogram]:
    """The histograms of the turns and of the tool calls, made once for the
    process: with no provider set, the API keeps each meter it gives for ever.
    They start to record when a provider is set later."""
    meter = metrics.get_meter("tradewind", version("tradewind"))
    turns = meter.create_histogram(
        "gen_ai.invoke_agent.duration",
        unit="s",
        description="The duration of an agent turn.",
        explicit_bucket_boundaries_advisory=_TURN_BUCKETS,
    )
    tools = meter.create_histogram(
        "gen_ai.execute_tool.duration",
        unit="s",
        description="The duration of a tool call.",
        explicit_bucket_boundaries_advisory=_TOOL_BUCKETS,
    )
    return turns, tools


class TurnMetrics:
    """The two standard metrics of an agent turn and of its tool calls. Never
    raises: an error is logged, and metrics that failed to start do nothing
    later. The span of each measurement gives it its example trace."""

    def __init__(self, *, provider: str, model: str) -> None:
        self._provider = provider
        self._model = model
        self._turns: metrics.Histogram | None = None
        self._tools: metrics.Histogram | None = None
        try:
            self._turns, self._tools = _instruments()
        except Exception:
            _logger.exception("telemetry: the metrics could not start")

    def turn_ended(
        self, span: trace.Span, seconds: float, *, end_reason: str, failed: bool
    ) -> None:
        """Count a turn that took `seconds`."""
        attributes = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.provider.name": self._provider,
            "gen_ai.request.model": self._model,
            "tradewind.end_reason": end_reason,
        }
        self._record(self._turns, span, seconds, attributes, "_OTHER" if failed else None)

    def tool_ended(
        self, span: trace.Span, seconds: float, *, tool: str, error_type: str | None
    ) -> None:
        """Count a call of `tool` that took `seconds`; `error_type` is None when it did not fail."""
        self._record(self._tools, span, seconds, {"gen_ai.tool.name": tool}, error_type)

    @staticmethod
    def _record(
        histogram: metrics.Histogram | None,
        span: trace.Span,
        seconds: float,
        attributes: dict[str, str],
        error_type: str | None,
    ) -> None:
        if histogram is None:
            return
        if error_type is not None:
            attributes["error.type"] = error_type
        try:
            histogram.record(seconds, attributes, context=trace.set_span_in_context(span))
        except Exception:
            _logger.exception("telemetry: a duration could not be recorded")
