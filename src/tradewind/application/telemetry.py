"""Telemetry of a turn: one OpenTelemetry span for each turn.

The only module of Tradewind that imports `opentelemetry` (an import-linter
contract holds this). It uses the API only: it never sets up an SDK, an
exporter or a log handler. With no SDK set up the API gives no-op spans.

No text is put on a span here (prompt, answer, error text): a later task adds
it behind a setting. Errors in this module are logged and never reach the turn.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import version

from opentelemetry import trace
from opentelemetry.trace import StatusCode
from opentelemetry.util.types import AttributeValue

from tradewind.domain.models import EndReason, ModelSpec, TurnStatus

_logger = logging.getLogger(__name__)

_PROVIDERS = {"claude": "anthropic", "codex": "openai"}


@dataclass(frozen=True)
class TurnEnd:
    """How a turn ended. `end_reason` is None when the turn failed. `usage` is
    the backend's own usage dict ({} when none was reported). `error`,
    `final_text` and `structured_output` are text: not put on the span."""

    status: TurnStatus
    end_reason: EndReason | None
    usage: Mapping[str, object]
    cost_usd: float | None
    error: str | None = None
    final_text: str | None = None
    structured_output: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Tokens:
    """Token counts of one turn. `input` does not include the cache."""

    input: int
    output: int
    cache_read: int
    cache_write: int


def _count(usage: Mapping[str, object], *keys: str) -> int:
    """The first of `keys` that holds an int (a bool is not a count), else 0."""
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 0


def tokens(usage: Mapping[str, object]) -> Tokens:
    """Read the `Tokens` of a backend's usage dict. Claude and Cursor count the
    input without the cache; Codex counts its `cached_input_tokens` inside
    `input_tokens`, so they are taken out of it. LangChain's `input_tokens`
    includes cached tokens and its adapter drops the cache details, so there
    `input` includes them."""
    cache_read = _count(
        usage, "cache_read_input_tokens", "cache_read_tokens", "cached_input_tokens"
    )
    input_tokens = _count(usage, "input_tokens")
    if "cached_input_tokens" in usage:
        input_tokens = max(input_tokens - cache_read, 0)
    return Tokens(
        input=input_tokens,
        output=_count(usage, "output_tokens"),
        cache_read=cache_read,
        cache_write=_count(usage, "cache_creation_input_tokens", "cache_write_tokens"),
    )


class TurnTrace:
    """The span of one turn. Never raises: each method logs its own error, and a
    trace that failed to start does nothing later. The span is a child of the
    caller's current span and is never made current, so it cannot leak into the
    caller's context across a `yield` of the turn runner."""

    def __init__(self, *, session_id: str, turn_id: str, backend: str, model: ModelSpec) -> None:
        self._span: trace.Span | None = None
        try:
            attributes: dict[str, AttributeValue] = {
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.provider.name": _PROVIDERS.get(backend, backend),
                "gen_ai.request.model": model.model,
                "gen_ai.conversation.id": session_id,
                "tradewind.backend": backend,
                "tradewind.turn_id": turn_id,
                "langfuse.observation.type": "generation",
            }
            if model.effort is not None:
                attributes["tradewind.effort"] = model.effort
            tracer = trace.get_tracer("tradewind", version("tradewind"))
            self._span = tracer.start_span("turn", attributes=attributes)
        except Exception:
            _logger.exception("telemetry: the turn span could not start")

    def end(self, end: TurnEnd) -> None:
        """Put the end state on the span and end it. A second call does nothing."""
        span, self._span = self._span, None
        if span is None:
            return
        try:
            try:
                span.set_attributes(_end_attributes(end))
                if end.status == "failed":
                    span.set_status(StatusCode.ERROR)  # no description: it could be text
            finally:
                span.end()
        except Exception:
            _logger.exception("telemetry: the turn span could not end")


def _end_attributes(end: TurnEnd) -> dict[str, AttributeValue]:
    attributes: dict[str, AttributeValue] = {
        "tradewind.status": end.status,
        "tradewind.end_reason": end.end_reason or "error",
    }
    if end.usage:
        counted = tokens(end.usage)
        attributes["gen_ai.usage.input_tokens"] = (
            counted.input + counted.cache_read + counted.cache_write
        )
        attributes["gen_ai.usage.output_tokens"] = counted.output
        attributes["gen_ai.usage.cache_read.input_tokens"] = counted.cache_read
        attributes["gen_ai.usage.cache_creation.input_tokens"] = counted.cache_write
        details: dict[str, int] = {
            "input": counted.input,
            "output": counted.output,
            "cache_read": counted.cache_read,
            "cache_write": counted.cache_write,
        }
        attributes["langfuse.observation.usage_details"] = json.dumps(details)
    if end.cost_usd is not None:
        attributes["gen_ai.usage.cost"] = end.cost_usd
        attributes["tradewind.cost_currency"] = "USD"
        cost_details: dict[str, float] = {"total": end.cost_usd}
        attributes["langfuse.observation.cost_details"] = json.dumps(cost_details)
    return attributes
