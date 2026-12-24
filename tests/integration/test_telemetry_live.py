"""Live check of the turn telemetry (MERIDIAN-246): two real Claude turns on the
subscription, one with a caller's tool, read through an in-memory exporter.
Same opt-in env variable, marker and cheap model as `test_claude_live.py`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tradewind.application.client import Tradewind
from tradewind.application.config import TradewindConfig
from tradewind.domain.models import ModelSpec, Profile, SessionOptions, SubscriptionAuth, Tool

pytestmark = pytest.mark.integration

if not os.environ.get("TRADEWIND_RUN_CLAUDE_INTEGRATION"):
    pytest.skip(
        "set TRADEWIND_RUN_CLAUDE_INTEGRATION=1 to run this against a real "
        "Claude Code CLI session (billed API calls, requires local auth)",
        allow_module_level=True,
    )

_MODEL = "claude-haiku-4-5"
_SESSION_ID = "55555555-5555-5555-5555-555555555555"


async def test_two_real_turns_make_turn_tool_and_handler_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    # The global provider can be set once for a process: swap the tracer for this test.
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    async def add(a: int, b: int) -> str:
        with provider.get_tracer("live-test").start_as_current_span("handler"):
            return str(a + b)

    tool = Tool(
        name="add",
        description="Add two integers and return the sum.",
        input_schema={
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
        handler=add,
    )
    profile = Profile(
        backend="claude",
        auth=SubscriptionAuth(),
        models={"standard": ModelSpec(model=_MODEL)},
    )
    tw = Tradewind(
        TradewindConfig(
            profiles={"default": profile},
            default_profile="default",
            store=tmp_path / "s.db",
        )
    )
    session = await tw.create(_SESSION_ID, SessionOptions(tools=[tool], cwd=tmp_path))

    await session.run("Call the add tool with a=2 and b=3, then say the sum.")
    await session.run("Reply with exactly one word: pong")

    finished = exporter.get_finished_spans()
    turns = [s for s in finished if s.name == "turn"]
    tools = [s for s in finished if s.name == "tool: add"]
    handlers = [s for s in finished if s.name == "handler"]
    assert len(turns) == 2
    first, second = sorted(turns, key=lambda s: s.start_time or 0)
    [tool_span] = tools
    [handler_span] = handlers
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == first.context.span_id
    assert handler_span.parent is not None
    assert handler_span.parent.span_id == tool_span.context.span_id
    for turn in (first, second):
        attrs = dict(turn.attributes or {})
        assert int(attrs["gen_ai.usage.output_tokens"]) > 0  # type: ignore[arg-type]
        assert int(attrs["gen_ai.usage.input_tokens"]) > 0  # type: ignore[arg-type]
    cost_1 = float(dict(first.attributes or {})["gen_ai.usage.cost"])  # type: ignore[arg-type]
    cost_2 = float(dict(second.attributes or {})["gen_ai.usage.cost"])  # type: ignore[arg-type]
    # Needs the cost fix (FR-10.5): Claude reports a running total of the native session.
    assert cost_2 < cost_1, (cost_1, cost_2)
