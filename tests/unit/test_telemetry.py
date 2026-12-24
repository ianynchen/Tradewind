"""The turn span (MERIDIAN-246): one `turn` span for each turn, however it ends."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from pathlib import Path

import pytest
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

from tradewind.application.client import Tradewind
from tradewind.application.config import TradewindConfig
from tradewind.application.telemetry import Tokens, TurnEnd, TurnTrace, tokens
from tradewind.domain.errors import ConfigError, TurnExecutionFailed, TurnInProgress
from tradewind.domain.events import Event, TurnStarted
from tradewind.domain.models import (
    ApiKeyAuth,
    BackendName,
    ModelSpec,
    Profile,
    SessionOptions,
)

_ID = "33333333-3333-3333-3333-333333333333"


def _profile(backend: BackendName = "langchain") -> Profile:
    from pydantic import SecretStr

    return Profile(
        backend=backend,
        auth=ApiKeyAuth(api_key=SecretStr("sk-test")),
        models={"standard": ModelSpec(model="model-standard")},
    )


async def _session(
    tmp_path: Path, backend: ScriptedBackend | None = None, *, options: SessionOptions | None = None
):  # type: ignore[no-untyped-def]
    profile = _profile()
    config = TradewindConfig(
        profiles={"default": profile}, default_profile="default", store=tmp_path / "s.db"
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
