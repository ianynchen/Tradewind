"""`setup_telemetry`: which metrics reach the OTLP address, and how they are switched off."""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest
from telemetry_setup_support import (
    LOGS_ENV,
    OTLP_KEY,
    Address,
    attributes,
    langfuse_env,
    otlp_env,
    run_program,
    warnings_of,
)

_METRICS = "/v1/metrics"
_TURN = "gen_ai.invoke_agent.duration"
_TOOL = "gen_ai.execute_tool.duration"
_ONE_TURN = """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app-1")
run_turn(trace_text=telemetry.text)
telemetry.close()
"""


@pytest.fixture
def silent_url() -> Iterator[str]:
    """An address that accepts and never answers."""
    with socket.socket() as it:
        it.bind(("127.0.0.1", 0))
        it.listen()
        yield f"http://127.0.0.1:{it.getsockname()[1]}"


def test_the_metrics_of_a_turn_reach_the_address(otlp: Address, langfuse: Address) -> None:
    ended = run_program(_ONE_TURN, otlp_env(otlp.url) | langfuse_env(langfuse.url))

    metrics = otlp.metrics()
    assert set(metrics) == {_TURN, _TOOL}
    [turn] = metrics[_TURN].histogram.data_points
    [tool] = metrics[_TOOL].histogram.data_points
    assert (turn.count, tool.count) == (1, 1)
    assert attributes(turn)["gen_ai.request.model"] == "model-standard"
    assert attributes(tool) == {"gen_ai.tool.name": "look"}
    # The first and the last bucket of the standard; the SDK's own are 0 and 10000.
    assert (turn.explicit_bounds[0], turn.explicit_bounds[-1]) == (0.1, 86400)
    assert (tool.explicit_bounds[0], tool.explicit_bounds[-1]) == (0.01, 60)
    spans = otlp.spans()
    for point, name in ((turn, "turn"), (tool, "tool: look")):
        [example] = point.exemplars
        span = spans[name]
        assert (example.trace_id, example.span_id) == (span.trace_id, span.span_id)
    [request] = [request for request in otlp.requests if request.path == _METRICS]
    assert b"app-1" in request.body
    assert request.headers["authorization"] == f"Basic {OTLP_KEY}"
    assert request.headers["x-scope-orgid"] == "org-1"
    assert _METRICS not in "".join(request.path for request in langfuse.requests)
    assert warnings_of(ended) == []


def test_a_metric_of_another_library_goes_out_too(otlp: Address) -> None:
    run_program(
        """
counter = metrics.get_meter("some.library").create_counter("made.up")
telemetry = setup_telemetry(service_name="app")
counter.add(3)
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    [point] = otlp.metrics()["made.up"].sum.data_points
    assert point.as_int == 3


def test_the_duration_of_a_database_call_has_the_buckets_of_the_standard(otlp: Address) -> None:
    # OpenTelemetry's database packages make this histogram with no buckets of their own.
    run_program(
        """
telemetry = setup_telemetry(service_name="app")
calls = metrics.get_meter("some.library").create_histogram("db.client.operation.duration", unit="s")
calls.record(0.004, {"db.operation.name": "SELECT"})
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    [point] = otlp.metrics()["db.client.operation.duration"].histogram.data_points
    assert attributes(point) == {"db.operation.name": "SELECT"}
    assert tuple(point.explicit_bounds) == (
        *(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1),
        *(0.25, 0.5, 1, 2.5, 5, 10),
    )
    assert point.bucket_counts[2] == 1


@pytest.mark.parametrize(
    ("setting", "on"), [("none", False), ("prometheus", False), ("", True), ("otlp", True)]
)
def test_none_switches_the_metrics_off(otlp: Address, setting: str, on: bool) -> None:
    ended = run_program(_ONE_TURN, otlp_env(otlp.url) | {"OTEL_METRICS_EXPORTER": setting})
    assert (_METRICS in {request.path for request in otlp.requests}) is on
    assert set(otlp.spans()) == {"turn", "tool: look"}
    assert warnings_of(ended) == []


_PROVIDER = """
print(type(metrics.get_meter_provider()).__module__.startswith("opentelemetry.sdk"))
"""


def test_langfuse_alone_gets_no_metric(langfuse: Address) -> None:
    ended = run_program(_ONE_TURN + _PROVIDER, langfuse_env(langfuse.url))
    assert ended.out == ["False"]
    assert set(langfuse.spans()) == {"turn", "tool: look"}
    assert not [r.path for r in langfuse.requests if "metrics" in r.path]
    assert warnings_of(ended) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"LANGFUSE_SAMPLE_RATE": "not-a-number"},  # LangFuse raises, after the metrics part
        {"OTEL_METRICS_EXEMPLAR_FILTER": "a-typo"},  # the meter provider raises, after its reader
    ],
)
def test_a_setup_that_fails_leaves_no_meter_provider_and_no_thread(
    otlp: Address, langfuse: Address, bad: dict[str, str]
) -> None:
    ended = run_program(
        _ONE_TURN
        + _PROVIDER
        + """
import threading
print([thread.name for thread in threading.enumerate() if "Otel" in thread.name])
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url) | bad,
    )
    assert ended.out == ["False", "[]"]
    assert "the setup failed (ValueError)" in ended.err


def test_a_dead_address_does_not_hold_close(silent_url: str, langfuse: Address) -> None:
    ended = run_program(
        """
import time
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
run_turn(trace_text=False)
logging.getLogger("app").warning("line 1")
start = time.time()
telemetry.close(1)
print(time.time() - start, time.time())
""",
        otlp_env(silent_url) | langfuse_env(langfuse.url) | LOGS_ENV,
    )
    took, closed_at = map(float, ended.out[0].split())
    assert took < 1.5
    assert ended.at - closed_at < 3
    assert set(langfuse.spans()) == {"turn", "tool: look"}
    assert "Traceback" not in ended.err


def test_the_entries_of_the_caller_are_not_on_a_metric(otlp: Address) -> None:
    run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
context.attach(baggage.set_baggage("made.up.name", "value-1"))
run_turn(trace_text=False)
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    assert attributes(otlp.spans()["turn"])["made.up.name"] == "value-1"
    [request] = [request for request in otlp.requests if request.path == _METRICS]
    assert _TURN.encode() in request.body
    assert b"made.up.name" not in request.body
    assert b"value-1" not in request.body
