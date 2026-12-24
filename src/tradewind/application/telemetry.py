"""Telemetry of a turn: one OpenTelemetry span for each turn, and one for each
tool call of the turn. Where a span ends, `TurnMetrics` gets its duration.

It imports the OpenTelemetry API only (an import-linter contract holds
this, and names the modules of `setup_telemetry` as the other importers): it
never sets up an SDK, an exporter or a log handler. With no SDK set up the API
gives no-op spans.

Text (prompt, answer, tool input and result, error text) is put on a span only
by `TurnTrace._set_text`, only in the attributes of `TEXT_ATTRIBUTES`, and only
with `trace_text` on. An application removes those attributes by name for an
exporter that must not see text. Errors in this module are logged and never
reach the turn.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from typing import cast

from opentelemetry import context, trace
from opentelemetry.trace import StatusCode
from opentelemetry.util.types import AttributeValue

from tradewind.application.turn_metrics import TurnMetrics
from tradewind.domain.events import Event, ItemCompleted, PermissionRequested
from tradewind.domain.models import EndReason, ModelSpec, TurnStatus

_logger = logging.getLogger(__name__)

_INPUT = "langfuse.observation.input"
_OUTPUT = "langfuse.observation.output"
_ERROR = "tradewind.error"
TEXT_ATTRIBUTES = frozenset({_INPUT, _OUTPUT, _ERROR})

_PROVIDERS = {"claude": "anthropic", "codex": "openai"}

# Claude names a caller's tool `mcp__<server>__<name>`; Codex and the others use the bare name.
_CALLER_TOOL_PREFIX = "mcp__tradewind__"
# Codex items that are one tool call each, and the status that means the call failed.
_ONE_ITEM_TOOLS = frozenset({"command_execution", "file_change", "web_search"})
_FAILED_STATUSES = frozenset({"failed", "declined"})


@dataclass(frozen=True)
class TurnEnd:
    """How a turn ended. `end_reason` is None when the turn failed. `usage` is
    the backend's own usage dict ({} when none was reported). `error`,
    `final_text` and `structured_output` are text: put on the span only with `trace_text`."""

    status: TurnStatus
    end_reason: EndReason | None
    usage: Mapping[str, object]
    cost_usd: float | None
    error: str | None = None
    final_text: str | None = None
    structured_output: Mapping[str, object] | None = None

    @property
    def reason(self) -> str:
        """The end reason that is reported: `error` for a failed turn."""
        return self.end_reason or "error"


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


def _json(value: object) -> str:
    """`value` as readable JSON; what JSON cannot hold is written with `str`."""
    return json.dumps(value, default=str, ensure_ascii=False)


def _text(value: object) -> str:
    return value if isinstance(value, str) else _json(value)


class ToolSpan:
    """The outcome of one tool call, told to its span by the tool host. Holds no
    OpenTelemetry object: `TurnTrace.tool` puts it on the span when the call
    ends."""

    def __init__(self) -> None:
        self.is_error: bool | None = None
        self.content: str | None = None

    def result(self, content: str, is_error: bool) -> None:
        """Record that the call returned `content`, with `is_error` its error flag."""
        self.is_error = is_error
        self.content = content


@dataclass(frozen=True, eq=False)
class _OpenTool:
    """A tool call whose span has not ended. Compared by identity: with no SDK
    every call has the same no-op span."""

    span: trace.Span
    name: str
    started: float  # `time.monotonic()`


class _CallLedger:
    """Which tool calls of the caller already have a span, matched by tool name
    and arguments (the host does not know the engine's call id, and calls of one
    tool can run at the same time). Arguments are compared with `==`; each match
    takes one entry, so two calls with equal arguments count as two. A
    `tool_result` item that no span accounts for is a call the engine refused
    before the handler."""

    def __init__(self) -> None:
        # Calls with a span, their result item not yet seen.
        self._spanned: list[tuple[str, object]] = []
        # Of those, denied by the host, their event not yet seen.
        self._host_denials: list[tuple[str, object]] = []
        self._calls: dict[str, tuple[str, object]] = {}  # tool_use id -> name, input

    @staticmethod
    def _keep(arguments: Mapping[str, object]) -> object:
        """A copy, so a handler that changes its arguments cannot change the match."""
        try:
            return copy.deepcopy(dict(arguments))
        except Exception:
            return arguments

    @staticmethod
    def _take(entries: list[tuple[str, object]], entry: tuple[str, object]) -> bool:
        for index, candidate in enumerate(entries):
            if candidate == entry:
                del entries[index]
                return True
        return False

    def spanned(self, name: str, arguments: Mapping[str, object]) -> None:
        """A span was made for a call of `name`."""
        self._spanned.append((name, self._keep(arguments)))

    def host_denied(self, name: str, arguments: Mapping[str, object]) -> None:
        """The host made the span of a denied call of `name`."""
        self.spanned(name, arguments)
        self._host_denials.append((name, self._keep(arguments)))

    def event_denied(self, name: str, arguments: Mapping[str, object]) -> bool:
        """A denial event: True when the host's span does not cover it."""
        if self._take(self._host_denials, (name, arguments)):
            return False
        self.spanned(name, arguments)
        return True

    def tool_use(self, call_id: str, name: str, arguments: Mapping[str, object]) -> None:
        self._calls[call_id] = (name, self._keep(arguments))

    def refused(self, call_id: str, is_error: bool) -> tuple[str, object] | None:
        """The result item of a call: the tool's name and input when no span
        accounts for an error result (the engine refused the call), else None."""
        call = self._calls.pop(call_id, None)
        if call is None or self._take(self._spanned, call):
            return None
        return call if is_error else None


class TurnTrace:
    """The span of one turn, and of each tool call in it. Never raises: each
    method logs its own error, and a trace that failed to start does nothing
    later. The turn span is a child of the caller's current span and is never
    made current, so it cannot leak into the caller's context across a `yield`
    of the turn runner. A tool span is current only inside `tool()`.

    With `trace_text` on, the text of the turn and of its tool calls goes on the
    spans, in the attributes of `TEXT_ATTRIBUTES` only.

    `caller_tools(name)` tells whether the tool host serves `name`: the host
    makes the span of such a call, so `observe` leaves its items alone."""

    def __init__(
        self,
        *,
        session_id: str,
        turn_id: str,
        backend: str,
        model: ModelSpec,
        trace_text: bool = False,
    ) -> None:
        self._trace_text = trace_text
        self.caller_tools: Callable[[str], bool] = lambda _name: False
        # Claude names a caller's tool with a prefix, so a bare name is its own tool.
        self._prefixed_callers = backend == "claude"
        self._span: trace.Span | None = None
        self._tracer: trace.Tracer | None = None
        # Every tool span not yet ended; the turn ends them before its own span.
        self._open_tools: set[_OpenTool] = set()
        self._engine_tools: dict[str, _OpenTool] = {}  # by tool_use id
        self._ledger = _CallLedger()
        provider = _PROVIDERS.get(backend, backend)
        self._metrics = TurnMetrics(provider=provider, model=model.model)
        self._started = time.monotonic()
        try:
            attributes: dict[str, AttributeValue] = {
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.provider.name": provider,
                "gen_ai.request.model": model.model,
                "gen_ai.conversation.id": session_id,
                "tradewind.backend": backend,
                "tradewind.turn_id": turn_id,
                "langfuse.observation.type": "generation",
            }
            if model.effort is not None:
                attributes["tradewind.effort"] = model.effort
            self._tracer = trace.get_tracer("tradewind", version("tradewind"))
            self._span = self._tracer.start_span("turn", attributes=attributes)
        except Exception:
            _logger.exception("telemetry: the turn span could not start")

    def _set_text(self, span: trace.Span, key: str, make: Callable[[], str | None]) -> None:
        """The only code that puts text on a span. With `trace_text` off `make`
        is never called, so no JSON is built."""
        if not self._trace_text:
            return
        try:
            value = make()
            if value is not None:
                # A lone surrogate would make the exporter drop the whole attribute.
                span.set_attribute(key, value.encode("utf-8", "replace").decode())
        except Exception:
            _logger.exception("telemetry: text could not be put on a span")

    def input(self, system_prompt: str | None, prompt: str) -> None:
        """The caller's own system prompt and prompt (not the text folded for an
        engine without a system prompt)."""
        if self._span is not None:
            self._set_text(
                self._span,
                _INPUT,
                lambda: _json({"system_prompt": system_prompt, "prompt": prompt}),
            )

    def end(self, end: TurnEnd) -> None:
        """Put the end state on the span and end it. A second call does nothing."""
        span, self._span = self._span, None
        if span is None:
            return
        self._metrics.turn_ended(
            span,
            time.monotonic() - self._started,
            end_reason=end.reason,
            failed=end.status == "failed",
        )
        try:
            try:
                for tool in list(self._open_tools):
                    self._end_tool(tool, None)
                span.set_attributes(_end_attributes(end))
                self._set_text(span, _ERROR, lambda: end.error)
                if end.structured_output is not None:
                    self._set_text(span, _OUTPUT, lambda: _json(end.structured_output))
                else:
                    self._set_text(span, _OUTPUT, lambda: end.final_text)
                if end.status == "failed":
                    span.set_status(StatusCode.ERROR)  # no description: it could be text
            finally:
                span.end()
        except Exception:
            _logger.exception("telemetry: the turn span could not end")

    @contextmanager
    def tool(self, name: str, arguments: Mapping[str, object]) -> Iterator[ToolSpan]:
        """The span of one call of a caller's tool, current inside the block, a
        child of the turn span. The block's own exception (also a
        `CancelledError`) passes through unchanged and marks the span failed."""
        outcome = ToolSpan()
        self._ledger.spanned(name, arguments)
        tool = self._start_tool(name, text_in=arguments)
        token = self._attach(tool)
        try:
            yield outcome
        except BaseException:
            outcome.is_error = True
            raise
        finally:
            self._detach(token)
            self._end_tool(tool, outcome.is_error, text_out=outcome.content)

    def denied(self, name: str, arguments: Mapping[str, object], reason: str) -> None:
        """The tool host's own broker denied a call of `name`, and the model got
        `reason`: one zero-length span, and the matching `PermissionRequested`
        makes none."""
        try:
            self._ledger.host_denied(name, arguments)
            self._instant_tool(name, is_error=True, denied=True, text_in=arguments, text_out=reason)
        except Exception:
            _logger.exception("telemetry: a denied tool span could not be made")

    def counted(self, name: str, arguments: Mapping[str, object]) -> None:
        """A call of `name` that needs no span (the result tool): its result item makes none."""
        self._ledger.spanned(name, arguments)

    def observe(self, event: Event) -> None:
        """Make the spans that the events of the engine show. A tool of the
        caller is left to `tool()` and `denied()`, except a denial the host did
        not see (it has no broker for most backends)."""
        try:
            if isinstance(event, PermissionRequested):  # type: ignore[misc]  # its input is Any
                self._observe_denial(event)
            elif isinstance(event, ItemCompleted):
                self._observe_item(event)
        except Exception:
            _logger.exception("telemetry: an event could not be observed")

    def _observe_denial(self, event: PermissionRequested) -> None:
        name = event.tool_name.removeprefix(_CALLER_TOOL_PREFIX)
        if event.verdict != "deny" or not self.caller_tools(name):
            return
        arguments = cast("Mapping[str, object]", event.tool_input)
        if self._ledger.event_denied(name, arguments):
            self._instant_tool(
                name,
                is_error=True,
                denied=True,
                text_in=arguments,
                text_out=event.reason or "permission denied",
            )

    def _observe_item(self, event: ItemCompleted) -> None:
        message = event.message
        content = cast("Mapping[str, object]", message.content)
        if message.kind == "tool_use":
            call_id, name = str(content.get("id")), str(content.get("name"))
            caller_name = self._caller_name(name)
            if caller_name is not None:
                arguments = cast("Mapping[str, object]", content.get("input", {}))
                self._ledger.tool_use(call_id, caller_name, arguments)
            else:
                tool = self._start_tool(name, text_in=content.get("input"))
                if tool is not None:
                    self._engine_tools[call_id] = tool
        elif message.kind == "tool_result":
            call_id, is_error = str(content.get("tool_use_id")), bool(content.get("is_error"))
            tool = self._engine_tools.pop(call_id, None)
            text_out = content.get("content")
            if tool is not None:
                self._end_tool(tool, is_error, text_out=text_out)
            else:
                refused = self._ledger.refused(call_id, is_error)
                if refused is not None:
                    self._instant_tool(
                        refused[0], is_error=True, text_in=refused[1], text_out=text_out
                    )
        elif message.kind in _ONE_ITEM_TOOLS:
            failed = content.get("status") in _FAILED_STATUSES
            text_in, text_out = _one_item_text(message.kind, content)
            self._instant_tool(message.kind, is_error=failed, text_in=text_in, text_out=text_out)

    def _caller_name(self, item_name: str) -> str | None:
        """The name of a caller's tool that an item names, or None for the engine's own tool."""
        name = item_name.removeprefix(_CALLER_TOOL_PREFIX)
        if self._prefixed_callers and name == item_name:
            return None
        return name if self.caller_tools(name) else None

    def _start_tool(
        self, name: str, at: int | None = None, *, text_in: object = None
    ) -> _OpenTool | None:
        """Start a tool span (at `at` ns, else now) under the turn span, with
        `text_in` as its input text; None when there is no turn span or on an error."""
        try:
            if self._span is None or self._tracer is None:
                return None
            span = self._tracer.start_span(
                f"tool: {name}",
                context=trace.set_span_in_context(self._span),
                attributes={
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": name,
                    "langfuse.observation.type": "tool",
                },
                start_time=at,
            )
            tool = _OpenTool(span, name, time.monotonic())
            self._open_tools.add(tool)
            if text_in is not None:
                self._set_text(span, _INPUT, lambda: _text(text_in))
            return tool
        except Exception:
            _logger.exception("telemetry: a tool span could not start")
            return None

    def _end_tool(
        self,
        tool: _OpenTool | None,
        is_error: bool | None,
        at: int | None = None,
        *,
        denied: bool = False,
        text_out: object = None,
    ) -> None:
        """End a tool span once (at `at` ns for a zero-length one, else now),
        with `text_out` as its output text; later calls (the turn ended it
        first) do nothing."""
        if tool is None or tool not in self._open_tools:
            return
        self._open_tools.discard(tool)
        span = tool.span
        self._metrics.tool_ended(
            span,
            time.monotonic() - tool.started if at is None else 0.0,
            tool=tool.name,
            error_type="denied" if denied else "_OTHER" if is_error else None,
        )
        try:
            try:
                if text_out is not None:
                    self._set_text(span, _OUTPUT, lambda: _text(text_out))
                if denied:
                    span.set_attribute("tradewind.denied", True)
                if is_error is not None:
                    span.set_attribute("tradewind.is_error", is_error)
                    if is_error:
                        span.set_status(StatusCode.ERROR)  # no description: it could be text
            finally:
                span.end(end_time=at)
        except Exception:
            _logger.exception("telemetry: a tool span could not end")

    def _instant_tool(
        self,
        name: str,
        *,
        is_error: bool,
        denied: bool = False,
        text_in: object = None,
        text_out: object = None,
    ) -> None:
        now = time.time_ns()
        tool = self._start_tool(name, now, text_in=text_in)
        self._end_tool(tool, is_error, now, denied=denied, text_out=text_out)

    @staticmethod
    def _attach(tool: _OpenTool | None) -> object | None:
        if tool is None:
            return None
        try:
            return context.attach(trace.set_span_in_context(tool.span))
        except Exception:
            _logger.exception("telemetry: a tool span could not be made current")
            return None

    @staticmethod
    def _detach(token: object | None) -> None:
        if token is None:
            return
        try:
            context.detach(token)  # type: ignore[arg-type]
        except Exception:
            _logger.exception("telemetry: a tool span could not be released")


def _one_item_text(kind: str, content: Mapping[str, object]) -> tuple[object, object]:
    """The input and the output text of a Codex item that is one call."""
    if kind == "command_execution":
        return content.get("command"), content.get("output")
    if kind == "file_change":
        return content.get("changes"), None
    return content.get("query"), content.get("results")


def _end_attributes(end: TurnEnd) -> dict[str, AttributeValue]:
    attributes: dict[str, AttributeValue] = {
        "tradewind.status": end.status,
        "tradewind.end_reason": end.reason,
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
