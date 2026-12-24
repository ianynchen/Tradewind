"""The turn span (MERIDIAN-246): one `turn` span for each turn, however it ends."""

from __future__ import annotations

import asyncio
import contextvars
import gc
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from cursor_sdk import SDKToolUseMessage
from mcp.client._memory import InMemoryTransport
from mcp.server.mcpserver import MCPServer
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode
from telemetry_support import (  # noqa: F401
    MARKER,
    ScriptedBackend,
    SpanLog,
    completed,
    failed,
    spans,
)

from tradewind import TEXT_ATTRIBUTES
from tradewind.adapters.cursor_backend import sdk_message_items
from tradewind.application.client import Tradewind
from tradewind.application.config import TradewindConfig
from tradewind.application.telemetry import Tokens, TurnEnd, TurnTrace, tokens
from tradewind.application.tool_host import RESULT_TOOL_NAME, ToolHost, ToolOutcome
from tradewind.domain.errors import ConfigError, TurnExecutionFailed, TurnInProgress
from tradewind.domain.events import Event, ItemCompleted, PermissionRequested, TurnStarted
from tradewind.domain.models import (
    ApiKeyAuth,
    BackendName,
    McpServerDef,
    ModelSpec,
    NormalizedMessage,
    Profile,
    SessionOptions,
    Tool,
)
from tradewind.toolproxy import protocol

_ID = "33333333-3333-3333-3333-333333333333"


def _profile(backend: BackendName = "langchain") -> Profile:
    from pydantic import SecretStr

    return Profile(
        backend=backend,
        auth=ApiKeyAuth(api_key=SecretStr("sk-test")),
        models={"standard": ModelSpec(model="model-standard")},
    )


async def _session(
    tmp_path: Path,
    backend: ScriptedBackend | None = None,
    *,
    options: SessionOptions | None = None,
    trace_text: bool = False,
):  # type: ignore[no-untyped-def]
    profile = _profile()
    config = TradewindConfig(
        profiles={"default": profile},
        default_profile="default",
        store=tmp_path / "s.db",
        trace_text=trace_text,
    )
    tw = Tradewind(config)
    if backend is not None:
        tw._backends["default"] = backend
    return await tw.create(_ID, options or SessionOptions())


async def _ended_turns(spans: SpanLog) -> list[ReadableSpan]:  # noqa: F811
    """The ended `turn` spans, once there is one (polls at most 2 s)."""
    for _ in range(100):
        if spans.turns():
            break
        await asyncio.sleep(0.02)
    return spans.turns()


def _attrs(span: ReadableSpan) -> dict[str, object]:
    return dict(span.attributes or {})


# --- tokens: the usage keys of each backend ---


def test_tokens_claude_keys() -> None:
    usage = {
        "input_tokens": 10,
        "output_tokens": 3,
        "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 2,
    }
    assert tokens(usage) == Tokens(10, 3, 5, 2)


def test_tokens_codex_input_includes_its_cached_tokens() -> None:
    usage = {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 5}
    assert tokens(usage) == Tokens(20, 5, 80, 0)


def test_tokens_cursor_keys() -> None:
    usage = {
        "input_tokens": 7,
        "output_tokens": 2,
        "cache_read_tokens": 4,
        "cache_write_tokens": 1,
        "total_tokens": 14,
    }
    assert tokens(usage) == Tokens(7, 2, 4, 1)


def test_tokens_langchain_keys() -> None:
    assert tokens({"input_tokens": 9, "output_tokens": 1, "total_tokens": 10}) == Tokens(9, 1, 0, 0)


def test_tokens_ignores_values_that_are_not_ints() -> None:
    assert tokens({"input_tokens": "x", "output_tokens": True}) == Tokens(0, 0, 0, 0)


# --- one span for each way a turn can end ---

_END = {"status": "completed", "end_reason": "end_turn"}


async def _run_completed(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed()]))
    await session.run("hi")


async def _run_failed_event(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [failed("boom")]))
    async for _ in session.stream("hi"):
        pass


async def _run_failed_via_run(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [failed("boom")]))
    with pytest.raises(TurnExecutionFailed):
        await session.run("hi")


async def _run_backend_raises(tmp_path: Path) -> None:
    backend = ScriptedBackend(_profile(), [], raises=RuntimeError("boom"))
    session = await _session(tmp_path, backend)
    with pytest.raises(RuntimeError):
        await session.run("hi")


async def _run_stopped(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [], wait_for_stop=True))
    async for event in session.stream("hi"):
        if isinstance(event, TurnStarted):
            await session.stop()


async def _run_timeout(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [], wait_for_stop=True))
    await session.run("hi", request_timeout_s=0.2)


async def _run_abandoned(tmp_path: Path) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [], wait=True))
    stream = session.stream("hi")
    async for _ in stream:
        break
    await stream.aclose()


async def _run_task_cancelled(tmp_path: Path) -> None:
    backend = ScriptedBackend(_profile(), [], wait=True)
    session = await _session(tmp_path, backend)
    task = asyncio.create_task(session.run("hi"))
    await backend.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("scenario", "status", "end_reason", "is_error"),
    [
        (_run_completed, "completed", "end_turn", False),
        (_run_failed_event, "failed", "error", True),
        (_run_failed_via_run, "failed", "error", True),
        (_run_backend_raises, "failed", "error", True),
        (_run_stopped, "interrupted", "interrupted", False),
        (_run_timeout, "interrupted", "timeout", False),
        (_run_abandoned, "failed", "error", True),
        (_run_task_cancelled, "failed", "error", True),
    ],
)
async def test_each_way_to_end_makes_one_ended_turn_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    scenario,  # type: ignore[no-untyped-def]
    status: str,
    end_reason: str,
    is_error: bool,
) -> None:
    await scenario(tmp_path)

    # `session.run()` raises on a failed turn before the generator is closed,
    # so the span (like the store write) ends a moment later: poll, bounded.
    [span] = await _ended_turns(spans)
    attrs = _attrs(span)
    assert attrs["tradewind.status"] == status
    assert attrs["tradewind.end_reason"] == end_reason
    assert attrs["gen_ai.operation.name"] == "invoke_agent"
    assert attrs["gen_ai.conversation.id"] == _ID
    assert attrs["gen_ai.request.model"] == "model-standard"
    assert attrs["tradewind.backend"] == "langchain"
    assert attrs["langfuse.observation.type"] == "generation"
    assert span.status.status_code == (StatusCode.ERROR if is_error else StatusCode.UNSET)
    assert span.status.description is None


async def test_a_bare_break_out_of_stream_ends_the_span_once_the_generator_is_closed(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [], wait=True))
    stream = session.stream("hi")
    async for _ in stream:
        break
    del stream  # no aclose(): the event loop closes the generator a moment later
    gc.collect()

    [span] = await _ended_turns(spans)
    assert _attrs(span)["tradewind.status"] == "failed"
    assert span.status.status_code == StatusCode.ERROR


async def test_completed_turn_has_tokens_and_cost(spans: SpanLog, tmp_path: Path) -> None:  # noqa: F811
    usage = {
        "input_tokens": 10,
        "output_tokens": 3,
        "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 2,
    }
    backend = ScriptedBackend(_profile(), [completed(usage=usage, cost=0.25)])
    session = await _session(tmp_path, backend)

    await session.run("hi")

    attrs = _attrs(spans.turns()[0])
    assert attrs["gen_ai.usage.input_tokens"] == 17
    assert attrs["gen_ai.usage.output_tokens"] == 3
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 5
    assert attrs["gen_ai.usage.cache_creation.input_tokens"] == 2
    assert attrs["gen_ai.usage.cost"] == 0.25
    assert attrs["tradewind.cost_currency"] == "USD"
    assert json.loads(str(attrs["langfuse.observation.usage_details"])) == {
        "input": 10,
        "output": 3,
        "cache_read": 5,
        "cache_write": 2,
    }
    assert json.loads(str(attrs["langfuse.observation.cost_details"])) == {"total": 0.25}
    assert "tradewind.effort" not in attrs


async def test_turn_without_usage_or_cost_has_no_such_attribute(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed()]))

    await session.run("hi")

    attrs = _attrs(spans.turns()[0])
    assert not [key for key in attrs if "usage" in key or "cost" in key]


@pytest.mark.parametrize(
    ("backend", "provider"),
    [
        ("claude", "anthropic"),
        ("codex", "openai"),
        ("cursor", "cursor"),
        ("langchain", "langchain"),
    ],
)
def test_provider_name_follows_the_backend(
    spans: SpanLog,  # noqa: F811
    backend: str,
    provider: str,
) -> None:
    model = ModelSpec(model="m", effort="high")
    trace_ = TurnTrace(session_id="s", turn_id="t", backend=backend, model=model)
    trace_.end(TurnEnd(status="completed", end_reason="end_turn", usage={}, cost_usd=None))

    attrs = _attrs(spans.turns()[0])
    assert attrs["gen_ai.provider.name"] == provider
    assert attrs["tradewind.effort"] == "high"


def test_a_second_end_does_nothing(spans: SpanLog) -> None:  # noqa: F811
    trace_ = TurnTrace(session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m"))
    end = TurnEnd(status="completed", end_reason="end_turn", usage={}, cost_usd=None)
    trace_.end(end)
    trace_.end(end)

    assert len(spans.turns()) == 1


# --- the caller's context ---


async def test_turn_is_a_child_of_the_callers_span_and_never_current(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    backend = ScriptedBackend(_profile(), [completed()])
    session = await _session(tmp_path, backend)
    tracer = trace.get_tracer("test")

    with tracer.start_as_current_span("caller") as caller:
        async for _event in session.stream("hi"):
            assert trace.get_current_span() is caller

    [turn] = spans.turns()
    assert turn.parent is not None
    assert turn.parent.span_id == caller.get_span_context().span_id


# --- no span without a turn ---


async def test_a_refused_start_makes_no_span(spans: SpanLog, tmp_path: Path) -> None:  # noqa: F811
    backend = ScriptedBackend(_profile(), [completed()])
    session = await _session(tmp_path, backend)

    with pytest.raises(ConfigError):
        await session.run("hi", max_tool_rounds=-1)
    session._client._turn_runner._busy.add(_ID)
    with pytest.raises(TurnInProgress):
        await session.run("hi")

    assert spans.finished() == ()


# --- an error in the telemetry never changes a turn ---


async def test_a_trace_that_fails_to_start_is_logged_and_the_turn_goes_on(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("tracer down")

    monkeypatch.setattr(trace, "get_tracer", broken)
    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed("fine")]))

    with caplog.at_level(logging.ERROR, logger="tradewind.application.telemetry"):
        result = await session.run("hi")

    assert (result.status, result.final_text) == ("completed", "fine")
    assert "tracer down" in caplog.text
    assert spans.finished() == ()


@pytest.mark.usefixtures("spans")
async def test_a_trace_that_fails_to_end_is_logged_and_the_turn_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from opentelemetry.sdk.trace import Span

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("exporter down")

    monkeypatch.setattr(Span, "end", broken)
    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed("fine")]))

    with caplog.at_level(logging.ERROR, logger="tradewind.application.telemetry"):
        result = await session.run("hi")

    assert (result.status, result.final_text) == ("completed", "fine")
    assert "exporter down" in caplog.text


# --- no text on the span ---


async def test_no_text_is_on_the_span(spans: SpanLog, tmp_path: Path) -> None:  # noqa: F811
    events: list[Event] = [completed(f"answer {MARKER}")]
    options = SessionOptions(system_prompt=f"system {MARKER}")
    session = await _session(tmp_path, ScriptedBackend(_profile(), events), options=options)
    await session.run(f"prompt {MARKER}")

    failing = ScriptedBackend(_profile(), [failed(f"error {MARKER}")])
    session._client._backends["default"] = failing
    session2 = await session._client.create("44444444-4444-4444-4444-444444444444", options)
    async for _ in session2.stream(f"prompt {MARKER}"):
        pass

    assert len(spans.turns()) == 2
    assert all(MARKER not in span.to_json() for span in spans.finished())


async def test_turn_end_text_is_not_put_on_the_span(spans: SpanLog) -> None:  # noqa: F811
    trace_ = TurnTrace(session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m"))
    trace_.end(
        TurnEnd(
            status="failed",
            end_reason=None,
            usage={},
            cost_usd=None,
            error=f"error {MARKER}",
            final_text=f"answer {MARKER}",
            structured_output={"k": MARKER},
        )
    )

    [span] = spans.turns()
    assert MARKER not in span.to_json()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()


# --- tool spans (MERIDIAN-246, task 3) ---

_OTHER_ID = "44444444-4444-4444-4444-444444444444"
_PREFIX = "mcp__tradewind__"


class ScriptBackend(ScriptedBackend):
    """A backend whose turn is `script(ctx)`: it yields events and calls `ctx.tools`."""

    def __init__(self, profile: Profile, script) -> None:  # type: ignore[no-untyped-def]
        super().__init__(profile, [])
        self._script = script

    async def run(self, ctx):  # type: ignore[no-untyped-def]
        yield TurnStarted(turn_id=ctx.turn_id)
        self.started.set()
        async for event in self._script(ctx):
            yield event
        yield completed()


class CodexNamedBackend(ScriptBackend):
    """The runner gives `ToolHost` the policy broker for a backend named `codex`."""

    name: ClassVar[BackendName] = "codex"


class ClaudeNamedBackend(ScriptBackend):
    """On Claude only a name with the prefix `mcp__tradewind__` is a caller's tool."""

    name: ClassVar[BackendName] = "claude"


def _tool(name: str, handler) -> Tool:  # type: ignore[no-untyped-def]
    return Tool(name=name, description=name, input_schema={"type": "object"}, handler=handler)


def _tool_spans(spans: SpanLog) -> list[ReadableSpan]:  # noqa: F811
    return [span for span in spans.finished() if span.name.startswith("tool: ")]


def _item(kind: str, **content: object) -> ItemCompleted:
    role = "tool" if kind == "tool_result" else "assistant"
    return ItemCompleted(message=NormalizedMessage(role=role, kind=kind, content=content))  # type: ignore[arg-type]


def _use(call_id: str, name: str, **arguments: object) -> ItemCompleted:
    return _item("tool_use", id=call_id, name=name, input=arguments)


def _result(call_id: str, *, is_error: bool = False) -> ItemCompleted:
    return _item("tool_result", tool_use_id=call_id, content=f"out {MARKER}", is_error=is_error)


def _child_of(span: ReadableSpan, parent: ReadableSpan) -> bool:
    return span.parent is not None and span.parent.span_id == parent.context.span_id


async def _run_script(  # type: ignore[no-untyped-def]
    tmp_path: Path, script, options=None, *, backend_class=ScriptBackend, trace_text: bool = False
):
    backend = backend_class(_profile(), script)
    session = await _session(tmp_path, backend, options=options, trace_text=trace_text)
    return await session.run("hi")


async def test_a_caller_tool_call_is_one_span_and_current_in_its_handler(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    seen: dict[str, object] = {}

    async def handler(**_: object) -> str:
        seen["current"] = trace.get_current_span()
        with trace.get_tracer("app").start_as_current_span("db"):
            pass
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {})
        return
        yield

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    [db] = [span for span in spans.finished() if span.name == "db"]
    assert tool.name == "tool: probe"
    assert _child_of(tool, turn)
    assert seen["current"].get_span_context().span_id == tool.context.span_id  # type: ignore[attr-defined]
    assert _child_of(db, tool)
    assert _attrs(tool) == {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "probe",
        "langfuse.observation.type": "tool",
        "tradewind.is_error": False,
    }
    assert tool.end_time <= turn.end_time  # type: ignore[operator]


async def test_the_tool_span_is_current_when_the_call_comes_from_a_task_with_no_context(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    seen: list[trace.Span] = []

    async def handler(**_: object) -> str:
        seen.append(trace.get_current_span())
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        # The Claude SDK calls a handler from a task made outside the turn's context.
        call = asyncio.create_task(ctx.tools.call("probe", {}), context=contextvars.Context())
        await call
        return
        yield

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert _child_of(tool, turn)
    assert seen[0].get_span_context().span_id == tool.context.span_id


async def test_a_handler_that_raises_gives_the_same_outcome_and_an_error_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    calls: list[int] = []
    outcomes: list[ToolOutcome] = []

    async def handler(**_: object) -> str:
        calls.append(1)
        raise ValueError(f"bad {MARKER}")

    async def script(ctx):  # type: ignore[no-untyped-def]
        outcomes.append(await ctx.tools.call("probe", {}))
        return
        yield

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))

    [tool] = _tool_spans(spans)
    assert outcomes == [ToolOutcome(content=f"bad {MARKER}", is_error=True)]
    assert calls == [1]
    assert _attrs(tool)["tradewind.is_error"] is True
    assert tool.status.status_code == StatusCode.ERROR
    assert tool.status.description is None
    assert tool.events == ()


async def test_a_cancelled_handler_still_raises_cancelled_error_and_its_span_ends(
    spans: SpanLog,  # noqa: F811
) -> None:
    async def handler(**_: object) -> str:
        raise asyncio.CancelledError

    turn_trace = TurnTrace(
        session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m")
    )
    host = ToolHost([_tool("probe", handler)], [], str, trace=turn_trace)

    with pytest.raises(asyncio.CancelledError):
        await host.call("probe", {})
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))

    [tool] = _tool_spans(spans)
    assert _attrs(tool)["tradewind.is_error"] is True


async def test_a_telemetry_error_in_tool_does_not_stop_or_repeat_the_handler(
    spans: SpanLog,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []

    async def handler(**_: object) -> str:
        calls.append(1)
        return "ok"

    real = trace.get_tracer

    class _Tracer:
        def __init__(self, tracer: trace.Tracer) -> None:
            self._tracer = tracer

        def start_span(self, name: str, *args: object, **kwargs: object) -> trace.Span:
            if name.startswith("tool: "):
                raise RuntimeError("tracer down")
            return self._tracer.start_span(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(trace, "get_tracer", lambda *a, **k: _Tracer(real(*a, **k)))
    turn_trace = TurnTrace(
        session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m")
    )
    host = ToolHost([_tool("probe", handler)], [], str, trace=turn_trace)

    with caplog.at_level(logging.ERROR, logger="tradewind.application.telemetry"):
        outcome = await host.call("probe", {})
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))

    assert outcome == ToolOutcome(content="ok", is_error=False)
    assert calls == [1]
    assert "tracer down" in caplog.text
    assert _tool_spans(spans) == []


class _DenyAll:
    async def decide(self, tool_name: str, arguments: dict[str, object]) -> str:  # noqa: ARG002
        return "deny"


async def test_a_denied_caller_tool_from_the_event_is_one_zero_length_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a denied tool must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("c1", f"{_PREFIX}probe", q=MARKER)
        yield PermissionRequested(tool_name="probe", tool_input={"q": MARKER}, verdict="deny")
        yield _result("c1", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert tool.name == "tool: probe"
    assert _child_of(tool, turn)
    assert _attrs(tool)["tradewind.denied"] is True
    assert _attrs(tool)["tradewind.is_error"] is True
    assert tool.start_time == tool.end_time
    assert tool.status.status_code == StatusCode.ERROR


async def test_a_denial_signalled_by_the_host_broker_and_the_event_is_one_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a denied tool must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]
        # Codex: the shim call reaches `ToolHost` (which denies), then its item arrives.
        outcome = await ctx.tools.call("probe", {})
        assert outcome.is_error
        yield PermissionRequested(tool_name="probe", tool_input={}, verdict="deny")
        yield _use("c1", "probe")
        yield _result("c1", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)], permission_broker=_DenyAll()),
        backend_class=CodexNamedBackend,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)["tradewind.denied"] is True


async def test_one_denied_and_one_allowed_call_of_the_same_tool_at_the_same_time(
    spans: SpanLog,  # noqa: F811
) -> None:
    release = asyncio.Event()

    async def handler(**_: object) -> str:
        await release.wait()
        return "ok"

    class _Broker:
        async def decide(self, tool_name: str, arguments: dict[str, object]) -> str:  # noqa: ARG002
            return "deny" if arguments.get("deny") else "allow"

    turn_trace = TurnTrace(session_id="s", turn_id="t", backend="codex", model=ModelSpec(model="m"))
    host = ToolHost([_tool("probe", handler)], [], str, broker=_Broker(), trace=turn_trace)  # type: ignore[arg-type]
    turn_trace.caller_tools = host.serves

    allowed = asyncio.create_task(host.call("probe", {}))
    await asyncio.sleep(0)
    denied = await host.call("probe", {"deny": True})
    turn_trace.observe(
        PermissionRequested(tool_name="probe", tool_input={"deny": True}, verdict="deny")
    )
    release.set()
    await allowed
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))

    assert denied.is_error
    flags = sorted(bool(_attrs(span).get("tradewind.denied")) for span in _tool_spans(spans))
    assert flags == [False, True]


async def test_an_engine_tool_is_one_span_from_its_tool_use_to_its_tool_result(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read", path=MARKER)
        yield _result("a")
        return

    await _run_script(tmp_path, script)

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert tool.name == "tool: Read"
    assert _child_of(tool, turn)
    assert _attrs(tool)["gen_ai.tool.name"] == "Read"
    assert _attrs(tool)["tradewind.is_error"] is False


async def test_two_open_engine_tools_are_matched_by_id_and_one_without_result_ends_with_the_turn(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Grep")
        yield _use("b", "Grep")
        yield _use("c", "Glob")
        yield _result("b", is_error=True)
        yield _result("a")

    await _run_script(tmp_path, script)

    [turn] = spans.turns()
    by_name = sorted(_tool_spans(spans), key=lambda span: (span.name, span.start_time or 0))
    assert [span.name for span in by_name] == ["tool: Glob", "tool: Grep", "tool: Grep"]
    glob, first_grep, second_grep = by_name
    assert _attrs(first_grep)["tradewind.is_error"] is False  # a
    assert _attrs(second_grep)["tradewind.is_error"] is True  # b
    for span in by_name:
        assert _child_of(span, turn)
        assert span.end_time <= turn.end_time  # type: ignore[operator]
    assert glob.end_time is not None


@pytest.mark.parametrize(
    ("kind", "content", "is_error"),
    [
        (
            "command_execution",
            {
                "command": f"echo {MARKER}",
                "cwd": f"/{MARKER}",
                "status": "completed",
                "exit_code": 0,
                "output": MARKER,
            },
            False,
        ),
        (
            "command_execution",
            {"command": "x", "cwd": "/", "status": "declined", "exit_code": None, "output": ""},
            True,
        ),
        (
            "file_change",
            {
                "status": "completed",
                "changes": [{"path": f"{MARKER}.py", "kind": "add", "diff": MARKER}],
            },
            False,
        ),
        ("file_change", {"status": "failed", "changes": []}, True),
        (
            "web_search",
            {"query": MARKER, "results": None, "action": None, "queries": [MARKER]},
            False,
        ),
    ],
)
async def test_each_codex_kind_is_one_zero_length_span_named_by_the_kind(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    kind: str,
    content: dict[str, object],
    is_error: bool,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _item(kind, **content)

    await _run_script(tmp_path, script)

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert tool.name == f"tool: {kind}"
    assert _attrs(tool)["gen_ai.tool.name"] == kind
    assert _attrs(tool)["tradewind.is_error"] is is_error
    assert _child_of(tool, turn)
    assert tool.start_time == tool.end_time
    assert all(MARKER not in span.to_json() for span in spans.finished())


@pytest.mark.parametrize(
    ("backend_class", "item_name"),
    [(ClaudeNamedBackend, f"{_PREFIX}probe"), (ScriptBackend, "probe")],
)
async def test_the_items_of_a_caller_tool_next_to_its_host_call_are_one_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    backend_class: type[ScriptBackend],
    item_name: str,
) -> None:
    async def handler(**_: object) -> str:
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        yield _use("c1", item_name, q=MARKER)
        await ctx.tools.call("probe", {"q": MARKER})
        yield _result("c1")

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=backend_class,
    )

    assert [span.name for span in _tool_spans(spans)] == ["tool: probe"]


@pytest.mark.parametrize("order", ["refused_first", "good_first", "good_still_running"])
async def test_one_refused_and_one_good_call_of_the_same_tool_are_two_spans(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    order: str,
) -> None:
    release = asyncio.Event()

    async def handler(*, n: int) -> str:
        if order == "good_still_running":
            await release.wait()
        return f"ok {n}"

    async def script(ctx):  # type: ignore[no-untyped-def]
        name = f"{_PREFIX}probe"
        yield _use("r", name, n=1)
        yield _use("g", name, n=2)
        good = asyncio.create_task(ctx.tools.call("probe", {"n": 2}))
        if order != "good_still_running":
            await good
        await asyncio.sleep(0)
        if order == "good_first":
            yield _result("g")
        yield _result("r", is_error=True)
        release.set()
        await good
        if order != "good_first":
            yield _result("g")

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    flags = sorted(_attrs(span)["tradewind.is_error"] for span in _tool_spans(spans))
    assert flags == [False, True]


async def test_a_failed_call_with_nested_arguments_and_numbers_is_one_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise ValueError("boom")

    async def script(ctx):  # type: ignore[no-untyped-def]
        # The item has the numbers as floats (a JSON round trip): equal, so one call.
        yield _use("f", f"{_PREFIX}probe", a={"b": [1, 2.5, {"c": None}]}, n=3.0)
        await ctx.tools.call("probe", {"a": {"b": [1, 2.5, {"c": None}]}, "n": 3})
        yield _result("f", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)["tradewind.is_error"] is True


async def test_a_denied_call_next_to_a_refused_call_with_other_arguments_is_two_spans(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("neither call runs")

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        name = f"{_PREFIX}probe"
        yield _use("d", name, n=1)
        yield _use("r", name, n=2)
        yield PermissionRequested(tool_name="probe", tool_input={"n": 1}, verdict="deny")
        yield _result("d", is_error=True)
        yield _result("r", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    denied = sorted(bool(_attrs(span).get("tradewind.denied")) for span in _tool_spans(spans))
    assert denied == [False, True]


async def test_on_claude_a_bare_name_is_the_engines_own_tool_also_when_the_caller_has_the_same(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("e", "Read")
        yield _result("e")

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("Read", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    [tool] = _tool_spans(spans)
    assert tool.name == "tool: Read"
    assert _attrs(tool)["tradewind.is_error"] is False


async def test_a_call_the_engine_refuses_before_the_handler_is_one_error_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a refused call must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        # Claude: the SDK refuses invalid arguments, or the round cap does.
        yield _use("c1", f"{_PREFIX}probe", q=MARKER)
        yield _result("c1", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)["tradewind.is_error"] is True
    assert "tradewind.denied" not in _attrs(tool)
    assert tool.start_time == tool.end_time
    assert tool.status.status_code == StatusCode.ERROR


@pytest.mark.parametrize("refused_first", [True, False])
async def test_one_refused_one_ok_and_one_failed_call_of_the_same_tool_are_three_spans(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    refused_first: bool,
) -> None:
    async def handler(*, fail: bool = False) -> str:
        if fail:
            raise ValueError("boom")
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        name = f"{_PREFIX}probe"
        for call_id in ("r", "s", "f"):
            yield _use(call_id, name)
        await asyncio.gather(ctx.tools.call("probe", {}), ctx.tools.call("probe", {"fail": True}))
        results = [_result("r", is_error=True), _result("s"), _result("f", is_error=True)]
        for item in results if refused_first else reversed(results):
            yield item

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    flags = sorted(_attrs(span)["tradewind.is_error"] for span in _tool_spans(spans))
    assert flags == [False, True, True]
    assert not any("tradewind.denied" in _attrs(span) for span in _tool_spans(spans))


async def test_the_result_tool_makes_no_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call(RESULT_TOOL_NAME, {"a": 1})  # invalid: an error result
        yield _use("r", RESULT_TOOL_NAME, a=1)
        yield _result("r", is_error=True)
        await ctx.tools.call(RESULT_TOOL_NAME, {"a": "x"})
        yield _use("r2", RESULT_TOOL_NAME, a="x")
        yield _result("r2")

    backend = ScriptBackend(_profile(), script)
    backend.uses_result_tool = True  # type: ignore[misc]
    session = await _session(tmp_path, backend, options=SessionOptions(output_schema=schema))
    await session.run("hi")

    assert _tool_spans(spans) == []


async def test_two_sessions_at_the_same_time_each_have_their_tool_span_under_their_own_turn(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    gate = asyncio.Event()
    inside = 0
    both_inside = asyncio.Event()

    async def handler(**_: object) -> str:
        nonlocal inside
        inside += 1
        if inside == 2:
            both_inside.set()
        await both_inside.wait()
        gate.set()
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {})
        return
        yield

    options = SessionOptions(tools=[_tool("probe", handler)])
    first = await _session(tmp_path, ScriptBackend(_profile(), script), options=options)
    second = await first._client.create(_OTHER_ID, options)
    await asyncio.gather(first.run("hi"), second.run("hi"))

    turns = spans.turns()
    tools = _tool_spans(spans)
    assert len(turns) == len(tools) == 2
    for tool in tools:
        [own] = [turn for turn in turns if _child_of(tool, turn)]
        assert own is not None
    assert {tool.parent.span_id for tool in tools if tool.parent} == {
        turn.context.span_id for turn in turns
    }


async def test_a_caller_tool_still_running_when_the_turn_is_cancelled_ends_with_the_turn(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    release = asyncio.Event()
    started = asyncio.Event()
    orphans: list[asyncio.Task[ToolOutcome]] = []

    async def handler(**_: object) -> str:
        started.set()
        await release.wait()
        return "late"

    async def script(ctx):  # type: ignore[no-untyped-def]
        # The SDK's own task runs the call, so cancelling the turn does not reach it.
        orphans.append(asyncio.create_task(ctx.tools.call("probe", {})))
        await asyncio.sleep(3600)
        return
        yield

    backend = ScriptBackend(_profile(), script)
    session = await _session(
        tmp_path, backend, options=SessionOptions(tools=[_tool("probe", handler)])
    )
    task = asyncio.create_task(session.run("hi"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [turn] = await _ended_turns(spans)
    [tool] = _tool_spans(spans)
    assert _child_of(tool, turn)
    assert tool.end_time <= turn.end_time  # type: ignore[operator]

    release.set()
    await orphans[0]
    assert len(_tool_spans(spans)) == 1  # the late return does not end it again


async def test_no_tool_text_is_on_any_span(spans: SpanLog, tmp_path: Path) -> None:  # noqa: F811
    async def handler(**_: object) -> str:
        return f"result {MARKER}"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": MARKER})
        yield _use("c", f"{_PREFIX}probe", q=MARKER)
        yield _result("c")
        yield _use("e", "Bash", command=f"echo {MARKER}")
        yield _result("e", is_error=True)
        yield PermissionRequested(tool_name="probe", tool_input={"q": MARKER}, verdict="deny")

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
    )

    assert _tool_spans(spans)
    assert all(MARKER not in span.to_json() for span in spans.finished())


async def test_a_tool_of_a_callers_mcp_server_is_one_span_with_its_items(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server: MCPServer = MCPServer("fake-mcp")

    @server.tool()
    async def echo(text: str) -> str:
        return f"echo:{text}"

    monkeypatch.setattr(
        "tradewind.application.tool_host.stdio_client", lambda _params: InMemoryTransport(server)
    )

    async def script(ctx):  # type: ignore[no-untyped-def]
        yield _use("m", f"{_PREFIX}mcp__fake__echo", text=MARKER)
        await ctx.tools.call("mcp__fake__echo", {"text": MARKER})
        yield _result("m")

    mcp_server = McpServerDef(name="fake", transport="stdio", command=["fake-mcp-command"])
    await _run_script(
        tmp_path,
        script,
        SessionOptions(mcp_servers=[mcp_server]),
        backend_class=ClaudeNamedBackend,
    )

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert tool.name == "tool: mcp__fake__echo"
    assert _child_of(tool, turn)


async def test_a_call_over_the_socket_is_one_span_and_current_in_its_shielded_handler(
    spans: SpanLog,  # noqa: F811
) -> None:
    seen: list[trace.Span] = []

    async def handler(**_: object) -> str:
        seen.append(trace.get_current_span())
        return "ok"

    turn_trace = TurnTrace(session_id="s", turn_id="t", backend="codex", model=ModelSpec(model="m"))
    host = ToolHost([_tool("probe", handler)], [], str, trace=turn_trace)
    turn_trace.caller_tools = host.serves
    socket_path = await host.serve_socket()
    try:
        stream = await anyio.connect_unix(socket_path)
        async with stream:
            request = protocol.CallRequest(name="probe", arguments={})
            await stream.send((protocol.encode_request(request) + "\n").encode("utf-8"))
            with anyio.fail_after(5):
                line = await BufferedByteReceiveStream(stream).receive_until(
                    b"\n", protocol.MAX_LINE_BYTES
                )
        assert protocol.decode_response(line.decode()) == protocol.CallResponse(
            content="ok", is_error=False
        )
    finally:
        await host.stop_socket()
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))

    [turn] = spans.turns()
    [tool] = _tool_spans(spans)
    assert _child_of(tool, turn)
    assert seen[0].get_span_context().span_id == tool.context.span_id


async def test_a_cursor_custom_tool_item_and_its_host_call_are_one_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        return "ok"

    message = SDKToolUseMessage(
        type="tool_call",
        agent_id="a",
        run_id="r",
        call_id="k1",
        name="mcp",
        status="completed",
        args={
            "providerIdentifier": "custom-user-tools",
            "toolName": "probe",
            "args": {"q": MARKER},
        },
        result={"content": [{"type": "text", "text": "ok"}]},
    )

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": MARKER})
        for item in sdk_message_items(message):
            yield ItemCompleted(message=item)

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))

    [tool] = _tool_spans(spans)
    assert tool.name == "tool: probe"


# --- the text setting (MERIDIAN-246, task 4) ---

_IN = "langfuse.observation.input"
_OUT = "langfuse.observation.output"
_ERR = "tradewind.error"


def test_text_attributes_are_the_three_names() -> None:
    assert {_IN, _OUT, _ERR} == TEXT_ATTRIBUTES


async def _traced_turn(tmp_path: Path, events: list[Event], **options: object) -> None:
    session = await _session(
        tmp_path,
        ScriptedBackend(_profile(), events),
        options=SessionOptions(**options),  # type: ignore[arg-type]
        trace_text=True,
    )
    async for _ in session.stream("the prompt é"):
        pass


async def test_a_completed_turn_has_its_input_and_the_final_text(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    await _traced_turn(tmp_path, [completed("the answer")], system_prompt="be brief")

    [turn] = spans.turns()
    assert _attrs(turn)[_IN] == '{"system_prompt": "be brief", "prompt": "the prompt é"}'
    assert _attrs(turn)[_OUT] == "the answer"
    assert _ERR not in _attrs(turn)


async def test_a_turn_with_a_schema_has_the_structured_output_as_json(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    done = completed("raw")
    done.result.structured_output = {"k": "é"}
    await _traced_turn(tmp_path, [done])

    [turn] = spans.turns()
    assert _attrs(turn)[_OUT] == '{"k": "é"}'


async def test_a_failed_turn_has_its_error_text(spans: SpanLog, tmp_path: Path) -> None:  # noqa: F811
    await _traced_turn(tmp_path, [failed("it broke")])

    [turn] = spans.turns()
    assert _attrs(turn)[_ERR] == "it broke"
    assert _OUT not in _attrs(turn)


async def test_the_input_is_the_callers_prompt_not_the_folded_one(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    class NoSystemPrompt(ScriptedBackend):
        def capabilities(self):  # type: ignore[no-untyped-def]
            return super().capabilities().model_copy(update={"supports_system_prompt": False})

    session = await _session(
        tmp_path,
        NoSystemPrompt(_profile(), [completed()]),
        options=SessionOptions(system_prompt="rules"),
        trace_text=True,
    )
    await session.run("plain")

    [turn] = spans.turns()
    assert _attrs(turn)[_IN] == '{"system_prompt": "rules", "prompt": "plain"}'


async def test_a_caller_tool_has_its_input_and_result(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        return "result é"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": "é", "p": Path("/x")})
        return
        yield

    await _run_script(
        tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]), trace_text=True
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"q": "é", "p": "/x"}'
    assert _attrs(tool)[_OUT] == "result é"
    assert _ERR not in _attrs(tool)
    assert len(spans.turns()) == 1


async def test_a_failing_handler_has_the_error_result_as_output(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise ValueError("bad")

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {})
        return
        yield

    await _run_script(
        tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]), trace_text=True
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_OUT] == "bad"
    assert _ERR not in _attrs(tool)


async def test_an_engine_tool_has_its_input_and_result(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read", path="/f")
        yield _result("a")

    await _run_script(tmp_path, script, trace_text=True)

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"path": "/f"}'
    assert _attrs(tool)[_OUT] == f"out {MARKER}"


async def test_an_engine_tool_open_at_the_turn_end_has_its_input_and_no_output(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read", path="/f")

    await _run_script(tmp_path, script, trace_text=True)

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"path": "/f"}'
    assert _OUT not in _attrs(tool)


async def test_a_refused_call_has_its_input_and_the_result_as_output(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a refused call must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("c1", f"{_PREFIX}probe", q="x")
        yield _result("c1", is_error=True)

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
        trace_text=True,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"q": "x"}'
    assert _attrs(tool)[_OUT] == f"out {MARKER}"


async def test_a_call_denied_by_the_event_has_its_input_and_the_reason_as_output(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a denied tool must not run")

    async def event_script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("c1", f"{_PREFIX}probe", q="x")
        yield PermissionRequested(
            tool_name="probe", tool_input={"q": "x"}, verdict="deny", reason="no shell"
        )
        yield _result("c1", is_error=True)

    await _run_script(
        tmp_path,
        event_script,
        SessionOptions(tools=[_tool("probe", handler)]),
        backend_class=ClaudeNamedBackend,
        trace_text=True,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"q": "x"}'
    assert _attrs(tool)[_OUT] == "no shell"


async def test_a_call_denied_by_the_host_has_its_input_and_the_default_reason_as_output(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a denied tool must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": "y"})
        return
        yield

    await _run_script(
        tmp_path,
        script,
        SessionOptions(tools=[_tool("probe", handler)], permission_broker=_DenyAll()),
        backend_class=CodexNamedBackend,
        trace_text=True,
    )

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"q": "y"}'
    assert _attrs(tool)[_OUT] == "permission denied"


@pytest.mark.parametrize(
    ("kind", "content", "text_in", "text_out"),
    [
        (
            "command_execution",
            {"command": "echo hi", "status": "completed", "output": "hi\n"},
            "echo hi",
            "hi\n",
        ),
        (
            "file_change",
            {"status": "completed", "changes": [{"path": "é.py", "kind": "add"}]},
            '[{"path": "é.py", "kind": "add"}]',
            None,
        ),
        (
            "web_search",
            {"query": "find é", "results": ["a", "b"], "action": None, "queries": ["find é"]},
            "find é",
            '["a", "b"]',
        ),
        ("web_search", {"query": None, "results": None}, None, None),
    ],
)
async def test_each_codex_kind_has_its_text(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    kind: str,
    content: dict[str, object],
    text_in: str | None,
    text_out: str | None,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _item(kind, **content)

    await _run_script(tmp_path, script, trace_text=True)

    [tool] = _tool_spans(spans)
    assert _attrs(tool).get(_IN) == text_in
    assert _attrs(tool).get(_OUT) == text_out


async def test_the_marker_in_every_text_field_is_only_in_the_text_attributes(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        return f"result {MARKER}"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": MARKER})
        yield _use("a", "Read", path=MARKER)
        yield _result("a", is_error=True)
        yield _item("command_execution", command=MARKER, status="failed", output=MARKER)
        yield _item("file_change", status="completed", changes=[{"path": MARKER}])
        yield _item("web_search", query=MARKER, results=MARKER)

    class MarkedBackend(ScriptBackend):
        async def run(self, ctx):  # type: ignore[no-untyped-def]
            yield TurnStarted(turn_id=ctx.turn_id)
            async for event in self._script(ctx):
                yield event
            yield failed(f"error {MARKER}")

    session = await _session(
        tmp_path,
        MarkedBackend(_profile(), script),
        options=SessionOptions(system_prompt=MARKER, tools=[_tool("probe", handler)]),
        trace_text=True,
    )
    async for _ in session.stream(MARKER):
        pass

    finished = spans.finished()
    assert len(finished) == 6
    assert (
        sum(MARKER in str(_attrs(span).get(key)) for span in finished for key in TEXT_ATTRIBUTES)
        >= 7
    )
    for span in finished:
        for key, value in _attrs(span).items():
            if key not in TEXT_ATTRIBUTES:
                assert MARKER not in str(value)
        assert span.name.count(MARKER) == 0
        assert span.events == ()
        assert span.status.description is None


async def test_with_the_setting_off_no_json_is_built_and_no_text_is_on_a_span(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    def record(value: object, **kw: object) -> str:
        calls.append(value)
        return json.dumps(value, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr("tradewind.application.telemetry.json", SimpleNamespace(dumps=record))

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read", path="/f")
        yield _result("a")

    await _run_script(tmp_path, script)

    assert calls == []
    assert len(spans.finished()) == 2
    assert all(not TEXT_ATTRIBUTES & set(_attrs(span)) for span in spans.finished())


async def test_a_lone_surrogate_does_not_cost_the_attribute(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read", path="x\ud800y")
        yield _item("tool_result", tool_use_id="a", content="a\ud800b", is_error=False)

    await _run_script(tmp_path, script, trace_text=True)

    [tool] = _tool_spans(spans)
    assert _attrs(tool)[_IN] == '{"path": "x?y"}'
    assert _attrs(tool)[_OUT] == "a?b"
    for value in _attrs(tool).values():
        str(value).encode("utf-8")


async def test_an_error_while_the_text_is_made_costs_only_that_text(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runs: list[int] = []

    async def handler(**_: object) -> str:
        runs.append(1)
        return "fine"

    async def script(ctx):  # type: ignore[no-untyped-def]
        circular: dict[str, object] = {}
        circular["self"] = circular
        outcome = await ctx.tools.call("probe", {"q": circular})
        assert outcome.content == "fine"
        return
        yield

    with caplog.at_level(logging.ERROR, logger="tradewind.application.telemetry"):
        result = await _run_script(
            tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]), trace_text=True
        )

    [tool] = _tool_spans(spans)
    assert result.status == "completed"
    assert runs == [1]
    assert _IN not in _attrs(tool)
    assert _attrs(tool)[_OUT] == "fine"
    assert len(spans.turns()) == 1
    assert "text could not be put on a span" in caplog.text


async def test_a_turn_that_fails_before_its_backend_runs_still_has_its_input(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    class BrokenVersion(ScriptedBackend):
        def engine_version(self) -> str:
            raise RuntimeError("no engine")

    session = await _session(
        tmp_path,
        BrokenVersion(_profile(), []),
        options=SessionOptions(system_prompt="rules"),
        trace_text=True,
    )
    with pytest.raises(RuntimeError):
        await session.run("early")

    [turn] = spans.turns()
    assert _attrs(turn)[_IN] == '{"system_prompt": "rules", "prompt": "early"}'


# --- the exporter example of the RUNBOOK ---


def _runbook_exporter() -> dict[str, object]:
    """Run the code block of docs/RUNBOOK.md that defines `DropText`."""
    text = (Path(__file__).parents[2] / "docs" / "RUNBOOK.md").read_text()
    block = next(b for b in text.split("```python\n")[1:] if "class DropText" in b)
    namespace: dict[str, object] = {}
    exec(block.split("```")[0], namespace)
    return namespace


async def test_the_runbook_exporter_example_drops_text_and_keeps_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    clean, full = InMemorySpanExporter(), InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(_runbook_exporter()["DropText"](clean)))  # type: ignore[operator]
    provider.add_span_processor(SimpleSpanProcessor(full))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    session = await _session(
        tmp_path, ScriptedBackend(_profile(), [failed(f"error {MARKER}")]), trace_text=True
    )
    async for _ in session.stream(f"prompt {MARKER}"):
        pass
    foreign = provider.get_tracer("mcp").start_span("mcp call")
    foreign.record_exception(ValueError(MARKER))
    foreign.set_status(StatusCode.ERROR, MARKER)
    foreign.end()

    kept, original = clean.get_finished_spans(), full.get_finished_spans()
    assert len(kept) == len(original) == 2
    assert MARKER in "".join(s.to_json() for s in original)
    assert MARKER not in "".join(s.to_json() for s in kept)
    for copy_, span in zip(kept, original, strict=True):
        assert (copy_.name, copy_.context, copy_.parent) == (span.name, span.context, span.parent)
        assert (copy_.start_time, copy_.end_time) == (span.start_time, span.end_time)
        assert (copy_.resource, copy_.instrumentation_scope) == (
            span.resource,
            span.instrumentation_scope,
        )
        assert copy_.status.status_code == span.status.status_code
        assert copy_.status.description is None
        assert copy_.events == ()
        other = {k: v for k, v in (span.attributes or {}).items() if k not in TEXT_ATTRIBUTES}
        assert dict(copy_.attributes or {}) == other
