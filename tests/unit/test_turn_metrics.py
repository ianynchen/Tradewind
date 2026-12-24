"""The two metrics of a turn (MERIDIAN-253): its duration and that of each tool call."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics import Histogram
from opentelemetry.sdk.metrics.export import HistogramDataPoint
from telemetry_support import (  # noqa: F401
    MARKER,
    MetricLog,
    ScriptedBackend,
    SpanLog,
    completed,
    failed,
    fresh_instruments,
    measured,
    spans,
)
from test_telemetry import (
    _ID,
    _OTHER_ID,
    _PREFIX,
    ClaudeNamedBackend,
    ScriptBackend,
    _ended_turns,
    _item,
    _profile,
    _result,
    _run_abandoned,
    _run_backend_raises,
    _run_completed,
    _run_failed_event,
    _run_failed_via_run,
    _run_script,
    _run_stopped,
    _run_task_cancelled,
    _run_timeout,
    _session,
    _tool,
    _tool_spans,
    _use,
)

from tradewind.application.telemetry import TurnEnd, TurnTrace
from tradewind.application.tool_host import ToolHost, ToolOutcome
from tradewind.domain.events import PermissionRequested, TurnStarted
from tradewind.domain.models import ModelSpec, SessionOptions

_TURN = "gen_ai.invoke_agent.duration"
_TOOL = "gen_ai.execute_tool.duration"
_TURN_BUCKETS = (
    *(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600),
    *(1800, 3600, 7200, 21600, 43200, 86400),
)
_TOOL_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)


def _by_error(points: list[HistogramDataPoint]) -> dict[object, int]:
    """The count of each `error.type` (None: a point without it)."""
    return {(point.attributes or {}).get("error.type"): point.count for point in points}


async def test_a_good_and_a_failed_turn_are_two_with_one_error(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed()]))
    await session.run("hi")
    session._client._backends["default"] = ScriptedBackend(_profile(), [failed("boom")])
    async for _ in session.stream("hi"):
        pass

    metric = measured.all()[_TURN]
    points = list(metric.data.data_points)
    common = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.provider.name": "langchain",
        "gen_ai.request.model": "model-standard",
    }
    assert metric.unit == "s"
    assert [point.count for point in points] == [1, 1]
    assert [dict(point.attributes or {}) for point in points] == [
        {**common, "tradewind.end_reason": "end_turn"},
        {**common, "tradewind.end_reason": "error", "error.type": "_OTHER"},
    ]
    assert points[0].explicit_bounds == _TURN_BUCKETS


@pytest.mark.parametrize(
    ("scenario", "end_reason", "is_error"),
    [
        (_run_completed, "end_turn", False),
        (_run_failed_event, "error", True),
        (_run_failed_via_run, "error", True),
        (_run_backend_raises, "error", True),
        (_run_stopped, "interrupted", False),
        (_run_timeout, "timeout", False),
        (_run_abandoned, "error", True),
        (_run_task_cancelled, "error", True),
    ],
)
async def test_each_way_to_end_has_its_end_reason(
    spans: SpanLog,  # noqa: F811
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
    scenario,  # type: ignore[no-untyped-def]
    end_reason: str,
    is_error: bool,
) -> None:
    await scenario(tmp_path)
    await _ended_turns(spans)

    [point] = measured.points(_TURN)
    attributes = point.attributes or {}
    assert point.count == 1
    assert attributes["tradewind.end_reason"] == end_reason
    assert attributes.get("error.type") == ("_OTHER" if is_error else None)


async def test_the_duration_is_that_of_the_turn(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read")
        await asyncio.sleep(0.06)
        yield _result("a")

    await _run_script(tmp_path, script)

    found = measured.all()
    for name in (_TURN, _TOOL):
        [point] = found[name].data.data_points
        assert 0.05 <= point.sum < 5  # type: ignore[union-attr]


async def test_a_tool_that_works_fails_is_denied(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(*, fail: bool = False) -> str:
        if fail:
            raise ValueError("boom")
        return "ok"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {})
        await ctx.tools.call("probe", {"fail": True})
        yield PermissionRequested(tool_name="probe", tool_input={"q": 1}, verdict="deny")

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))

    metric = measured.all()[_TOOL]
    points = list(metric.data.data_points)
    assert metric.unit == "s"
    assert [(dict(point.attributes or {}), point.count) for point in points] == [
        ({"gen_ai.tool.name": "probe"}, 1),
        ({"gen_ai.tool.name": "probe", "error.type": "_OTHER"}, 1),
        ({"gen_ai.tool.name": "probe", "error.type": "denied"}, 1),
    ]
    assert points[2].sum == 0
    assert points[0].explicit_bounds == _TOOL_BUCKETS


async def test_a_call_the_engine_refuses_is_an_error_of_zero_seconds(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        raise AssertionError("a refused call must not run")

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("c1", f"{_PREFIX}probe")
        yield _result("c1", is_error=True)

    options = SessionOptions(tools=[_tool("probe", handler)])
    await _run_script(tmp_path, script, options, backend_class=ClaudeNamedBackend)

    [point] = measured.points(_TOOL)
    assert (point.count, point.sum) == (1, 0)
    assert (point.attributes or {})["error.type"] == "_OTHER"


@pytest.mark.parametrize("error", [ValueError, asyncio.CancelledError])
async def test_a_handler_that_raises_or_is_cancelled_counts_once_as_an_error(
    measured: MetricLog,  # noqa: F811
    error: type[BaseException],
) -> None:
    async def handler(**_: object) -> str:
        raise error("boom")

    turn_trace = TurnTrace(
        session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m")
    )
    host = ToolHost([_tool("probe", handler)], [], str, trace=turn_trace)

    if error is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await host.call("probe", {})
    else:
        assert await host.call("probe", {}) == ToolOutcome(content="boom", is_error=True)
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))

    assert _by_error(measured.points(_TOOL)) == {"_OTHER": 1}


async def test_a_tool_open_at_the_turn_end_counts_once(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    release = asyncio.Event()
    started = asyncio.Event()
    calls: list[asyncio.Task[ToolOutcome]] = []

    async def handler(**_: object) -> str:
        started.set()
        await release.wait()
        raise ValueError("late")

    async def script(ctx):  # type: ignore[no-untyped-def]
        # The SDK's own task runs the call, so it outlives the turn.
        calls.append(asyncio.create_task(ctx.tools.call("probe", {})))
        await started.wait()
        await asyncio.sleep(0.06)
        return
        yield

    await _run_script(tmp_path, script, SessionOptions(tools=[_tool("probe", handler)]))
    [point] = measured.points(_TOOL)
    assert dict(point.attributes or {}) == {"gen_ai.tool.name": "probe"}
    assert point.count == 1
    assert 0.05 <= point.sum < 5

    release.set()
    await calls[0]
    assert _by_error(measured.points(_TOOL)) == {None: 1}


async def test_calls_at_the_same_time_all_count_with_no_tracer(
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    # With no tracer provider the API gives one and the same no-op span to every call.
    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read")
        yield _use("b", "Grep")
        yield _result("a")
        yield _result("b", is_error=True)

    await _run_script(tmp_path, script)

    assert [dict(point.attributes or {}) for point in measured.points(_TOOL)] == [
        {"gen_ai.tool.name": "Read"},
        {"gen_ai.tool.name": "Grep", "error.type": "_OTHER"},
    ]


async def test_the_example_trace_is_that_of_its_own_turn(
    spans: SpanLog,  # noqa: F811
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    both = asyncio.Barrier(2)

    async def handler(**_: object) -> str:
        await both.wait()
        return "ok"

    async def session(tool: str, backend_class: type[ScriptBackend]):  # type: ignore[no-untyped-def]
        async def script(ctx):  # type: ignore[no-untyped-def]
            await ctx.tools.call(tool, {})
            return
            yield

        folder = tmp_path / tool
        folder.mkdir()
        options = SessionOptions(tools=[_tool(tool, handler)])
        return await _session(folder, backend_class(_profile(), script), options=options)

    # Another provider and another tool, so that each session has its own points.
    first = await session("tool_a", ScriptBackend)
    second = await session("tool_b", ClaudeNamedBackend)
    await asyncio.gather(first.run("hi"), second.run("hi"))

    found = measured.all()
    for name, key, ended in (
        (_TURN, "gen_ai.provider.name", spans.turns()),
        (_TOOL, "gen_ai.tool.name", _tool_spans(spans)),
    ):
        examples = {
            (point.attributes or {})[key]: [(e.trace_id, e.span_id) for e in point.exemplars]
            for point in found[name].data.data_points
        }
        assert len(examples) == 2
        assert examples == {
            (span.attributes or {})[key]: [(span.context.trace_id, span.context.span_id)]
            for span in ended
        }


async def test_no_id_and_no_text_is_on_a_metric(
    spans: SpanLog,  # noqa: F811
    measured: MetricLog,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def handler(**_: object) -> str:
        return f"result {MARKER}"

    async def script(ctx):  # type: ignore[no-untyped-def]
        await ctx.tools.call("probe", {"q": MARKER})
        yield _use("a", "Read", path=MARKER)
        yield _result("a", is_error=True)
        yield _item("command_execution", command=MARKER, status="failed", output=MARKER)

    class MarkedBackend(ScriptBackend):
        async def run(self, ctx):  # type: ignore[no-untyped-def]
            yield TurnStarted(turn_id=ctx.turn_id)
            async for event in self._script(ctx):
                yield event
            yield (
                completed(f"answer {MARKER}")
                if ctx.session.session_id == _ID
                else failed(f"error {MARKER}")
            )

    options = SessionOptions(system_prompt=MARKER, tools=[_tool("probe", handler)])
    first = await _session(
        tmp_path, MarkedBackend(_profile(), script), options=options, trace_text=True
    )
    second = await first._client.create(_OTHER_ID, options)
    for session in (first, second):
        async for _ in session.stream(MARKER):
            pass

    found = measured.all()
    data = " ".join(metric.to_json() for metric in found.values())
    turn_ids = [str((span.attributes or {})["tradewind.turn_id"]) for span in spans.turns()]
    assert set(found) == {_TURN, _TOOL}
    assert len(turn_ids) == 2
    for value in (MARKER, _ID, _OTHER_ID, *turn_ids):
        assert value not in data


def _turn_with_a_tool() -> None:
    turn_trace = TurnTrace(
        session_id="s", turn_id="t", backend="claude", model=ModelSpec(model="m")
    )
    with turn_trace.tool("probe", {}):
        pass
    turn_trace.end(TurnEnd("completed", "end_turn", {}, None))


@pytest.mark.usefixtures("fresh_instruments")
def test_many_turns_with_no_sdk_make_one_meter(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no provider set, the API keeps each meter it gives for ever.
    made: list[object] = []
    real = metrics.get_meter

    def counting(name: str, version: str = "") -> metrics.Meter:
        made.append(name)
        return real(name, version)

    monkeypatch.setattr(metrics, "get_meter", counting)
    for _ in range(50):
        _turn_with_a_tool()

    assert made == ["tradewind"]


def test_a_provider_set_after_the_first_turn_gets_the_later_turns() -> None:
    # A new process: the global provider can be set once only.
    program = f"""
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from telemetry_support import MetricLog
from test_turn_metrics import _turn_with_a_tool

_turn_with_a_tool()
reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
_turn_with_a_tool()
_turn_with_a_tool()
found = MetricLog(reader).all()
print([found[name].data.data_points[0].count for name in ({_TURN!r}, {_TOOL!r})])
"""
    done = subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout.strip()) == (0, "[2, 2]"), done.stderr


@pytest.mark.usefixtures("measured")
async def test_a_measurement_that_fails_does_not_reach_the_turn(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("record down")

    monkeypatch.setattr(Histogram, "record", broken)

    session = await _session(tmp_path, ScriptedBackend(_profile(), [completed()]))

    with caplog.at_level(logging.ERROR, logger="tradewind"):
        result = await session.run("hi")

    [line] = [record for record in caplog.records if record.name.startswith("tradewind")]
    assert result.status == "completed"
    assert line.levelno == logging.ERROR
    assert "record down" in caplog.text
    assert len(spans.turns()) == 1


@pytest.mark.usefixtures("fresh_instruments")
async def test_an_error_in_the_metrics_does_not_reach_the_turn(
    spans: SpanLog,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("meter down")

    monkeypatch.setattr(metrics, "get_meter", broken)

    async def script(ctx):  # type: ignore[no-untyped-def]  # noqa: ARG001
        yield _use("a", "Read")
        yield _result("a")

    with caplog.at_level(logging.ERROR, logger="tradewind"):
        result = await _run_script(tmp_path, script)

    assert result.status == "completed"
    assert len(spans.finished()) == 2
    [line] = [record for record in caplog.records if record.name.startswith("tradewind")]
    assert "meter down" in caplog.text
    assert line.levelno == logging.ERROR
