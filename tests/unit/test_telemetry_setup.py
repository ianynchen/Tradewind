"""`setup_telemetry`: which spans, headers and texts reach which address, and how it ends."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
from telemetry_setup_support import (
    LANGFUSE_SECRET,
    LOGS_ENV,
    OTLP_KEY,
    Address,
    attributes,
    langfuse_env,
    otlp_env,
    run_program,
    warnings_of,
)

_TRACES = "/v1/traces"
_METRICS = "/v1/metrics"
_LANGFUSE_TRACES = "/api/public/otel/v1/traces"
_ENGINE_ENV = """
import subprocess
print(subprocess.run(["env"], capture_output=True, text=True).stdout)
"""


def test_each_address_gets_its_spans_and_only_its_own_headers(
    otlp: Address, langfuse: Address
) -> None:
    ended = run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app-1")
run_turn(trace_text=telemetry.text)
trace.get_tracer("some.database").start_span("SELECT").end()
trace.get_tracer("mcp-python-sdk").start_span(
    "tools/call", attributes={"gen_ai.operation.name": "execute_tool"}
).end()
telemetry.close()
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url),
    )

    assert set(otlp.spans()) == {"turn", "tool: look", "SELECT"}
    assert set(langfuse.spans()) == {"turn", "tool: look"}
    assert {request.path for request in otlp.requests} == {_TRACES, _METRICS}
    assert {request.path for request in langfuse.requests} == {_LANGFUSE_TRACES}
    assert "app-1" in otlp.text()
    assert "app-1" in langfuse.text()
    for request in otlp.requests:
        assert request.headers["authorization"] == f"Basic {OTLP_KEY}"
        assert request.headers["x-scope-orgid"] == "org-1"
    for request in langfuse.requests:
        assert request.headers["authorization"] == _langfuse_sign_in()
        assert "x-scope-orgid" not in request.headers
    assert warnings_of(ended) == []


def _langfuse_sign_in() -> str:
    return "Basic " + base64.b64encode(f"pk-lf-1:{LANGFUSE_SECRET}".encode()).decode()


def test_the_entries_of_the_caller_are_on_each_span(otlp: Address, langfuse: Address) -> None:
    run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
entries = baggage.set_baggage("another-one", "2", baggage.set_baggage("made.up.name", "1"))
token = context.attach(entries)
run_turn(trace_text=False)
trace.get_tracer("some.database").start_span("SELECT").end()
context.detach(token)
trace.get_tracer("app").start_span("outside", attributes={"gen_ai.operation.name": "chat"}).end()
telemetry.close()
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url),
    )

    entries = {"made.up.name": "1", "another-one": "2"}
    for spans, names in (
        (otlp.spans(), {"turn", "tool: look", "SELECT", "outside"}),
        (langfuse.spans(), {"turn", "tool: look", "outside"}),
    ):
        assert set(spans) == names
        outside = attributes(spans.pop("outside"))
        assert not entries.keys() & outside.keys()
        for span in spans.values():
            assert entries.items() <= attributes(span).items()


def test_the_entries_do_not_leave_the_process(otlp: Address) -> None:
    ended = run_program(
        """
telemetry = setup_telemetry(service_name="app")
context.attach(baggage.set_baggage("made.up.name", "1"))
headers = {}
with trace.get_tracer("app").start_as_current_span("call"):
    propagate.inject(headers)
print(sorted(headers))
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    assert ended.out == ["['traceparent']"]


@pytest.mark.parametrize("otel_text", [False, True])
@pytest.mark.parametrize("langfuse_text", [False, True])
def test_text_goes_only_where_its_switch_is_on(
    otlp: Address, langfuse: Address, otel_text: bool, langfuse_text: bool
) -> None:
    run_program(
        f"""
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(
    service_name="app", otel_text={otel_text}, langfuse_text={langfuse_text}
)
assert telemetry.text is {otel_text or langfuse_text}
run_turn(
    trace_text=telemetry.text,
    prompt="MARK-prompt",
    answer="MARK-answer",
    tool_in="MARK-input",
    tool_out="MARK-result",
)
try:
    with trace.get_tracer("app").start_as_current_span(
        "step", attributes={{"gen_ai.operation.name": "chat", "error.message": "MARK-message"}}
    ):
        raise ValueError("MARK-error")
except ValueError:
    pass
telemetry.close()
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url),
    )

    for at, text in ((otlp, otel_text), (langfuse, langfuse_text)):
        for place in ("prompt", "answer", "input", "result", "error", "message"):
            assert (f"MARK-{place}" in at.text()) is text, place
        assert ("MARK" in at.text()) is text
        spans = at.spans()
        assert set(spans) == {"turn", "tool: look", "step"}
        step = spans["step"]
        assert step.status.code == step.status.STATUS_CODE_ERROR
        [error] = step.events
        assert "ValueError" in {entry.value.string_value for entry in error.attributes}


@pytest.mark.parametrize("langfuse_text", [False, True])
def test_langfuse_shows_the_cost_of_a_turn(
    otlp: Address, langfuse: Address, langfuse_text: bool
) -> None:
    run_program(
        f"""
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app", langfuse_text={langfuse_text})
run_turn(trace_text=telemetry.text)
trace.get_tracer("app").start_span(
    "of the caller", attributes={{"gen_ai.operation.name": "invoke_agent"}}
).end()
telemetry.close()
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url),
    )

    operation = "gen_ai.operation.name"
    spans = langfuse.spans()
    turn = attributes(spans["turn"])
    assert operation not in turn  # LangFuse's server ignores the cost of an `invoke_agent` span
    assert turn["gen_ai.request.model"] == "model-standard"
    assert json.loads(turn["langfuse.observation.usage_details"])["input"] == 7
    assert json.loads(turn["langfuse.observation.cost_details"]) == {"total": 0.25}
    assert attributes(spans["tool: look"])[operation] == "execute_tool"
    assert attributes(spans["of the caller"])[operation] == "invoke_agent"
    assert attributes(otlp.spans()["turn"])[operation] == "invoke_agent"


def test_with_its_text_off_langfuse_gets_no_media_of_a_text(langfuse: Address) -> None:
    # LangFuse's library uploads a data URI that it finds in an attribute, before the exporter.
    run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
run_turn(trace_text=True, prompt="data:image/png;base64,iVBORw0KGgo=")
telemetry.close()
""",
        langfuse_env(langfuse.url),
    )
    assert {request.path for request in langfuse.requests} == {_LANGFUSE_TRACES}


def test_a_text_switch_of_an_address_that_is_not_set_asks_for_no_text(otlp: Address) -> None:
    ended = run_program(
        """
telemetry = setup_telemetry(service_name="app", langfuse_text=True)
print(telemetry.text)
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    assert ended.out == ["False"]


def test_with_no_address_nothing_is_loaded() -> None:
    # `import tradewind` can load the SDK by itself: `langsmith`, which LangChain needs, does it
    # when the SDK is installed. So this counts what the call loads.
    ended = run_program(
        """
import threading
before, threads = set(sys.modules), threading.active_count()
telemetry = setup_telemetry(service_name="app", otel_text=True, langfuse_text=True)
print(telemetry.text, threading.active_count() - threads)
print([name for name in sys.modules if name not in before])
print([name for name in sys.modules if name.startswith(("langfuse", "opentelemetry.exporter"))])
telemetry.close()
""",
        {},
    )
    assert ended.out == ["False 0", "[]", "[]"]


def test_the_base_install_works_without_the_extra() -> None:
    ended = run_program(
        """
telemetry = setup_telemetry(service_name="app")
print(telemetry.text)
telemetry.close()
""",
        {},
        without=["opentelemetry.sdk", "langfuse"],
    )
    assert ended.out == ["False"]


def test_the_process_ends_with_a_dead_address(dead_url: str) -> None:
    ended = run_program(
        """
import time
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
run_turn(trace_text=False)
start = time.time()
telemetry.close(2)
print(time.time() - start, time.time())
""",
        otlp_env(dead_url) | langfuse_env(dead_url),
    )
    took, closed_at = map(float, ended.out[0].split())
    assert took < 3
    assert ended.at - closed_at < 3


@pytest.mark.parametrize("dead", ["otlp", "langfuse"])
@pytest.mark.parametrize("order", [1, -1])  # the order in which the stops start
def test_a_dead_address_does_not_take_the_last_spans_of_the_other(
    dead_url: str, otlp: Address, dead: str, order: int
) -> None:
    alive = otlp
    env = (
        otlp_env(dead_url) | langfuse_env(alive.url)
        if dead == "otlp"
        else otlp_env(alive.url) | langfuse_env(dead_url)
    )
    run_program(
        f"""
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
run_turn(trace_text=False)
logging.getLogger("app").warning("line 1")
telemetry._stops = telemetry._stops[::{order}]
telemetry.close()
""",
        env | LOGS_ENV,
    )
    assert set(alive.spans()) == {"turn", "tool: look"}
    assert len(alive.lines()) == (dead == "langfuse")


@pytest.mark.parametrize("fails", [False, True])
def test_the_keys_are_not_in_the_environment_after_the_setup(
    otlp: Address, langfuse: Address, fails: bool
) -> None:
    # LangFuse's library raises for this rate, after the OTLP exporter was made.
    bad = {"LANGFUSE_SAMPLE_RATE": f"not-a-number-{LANGFUSE_SECRET}"} if fails else {}
    ended = run_program(
        'telemetry = setup_telemetry(service_name="app", otel_text=True)\n'
        "print(telemetry.text)\n"
        "telemetry.close()\n" + _ENGINE_ENV,
        otlp_env(otlp.url) | langfuse_env(langfuse.url) | bad,
    )

    assert ended.out[0] == str(not fails)
    assert not [n for n in ended.out if n.startswith(("OTEL_EXPORTER_OTLP_", "LANGFUSE_"))]
    everything = "\n".join(ended.out) + ended.err
    assert OTLP_KEY not in everything
    assert LANGFUSE_SECRET not in everything
    assert len(warnings_of(ended)) == fails
    if fails:
        assert "ValueError" in warnings_of(ended)[0]


@pytest.mark.parametrize("missing", ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"])
@pytest.mark.parametrize("empty", [False, True])
def test_a_missing_langfuse_key_is_one_warning_that_names_it(
    otlp: Address, langfuse: Address, missing: str, empty: bool
) -> None:
    env = otlp_env(otlp.url) | langfuse_env(langfuse.url)
    del env[missing]
    if empty:
        env[missing] = ""
    ended = run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app", langfuse_text=True)
print(telemetry.text)
run_turn(trace_text=telemetry.text)
telemetry.close()
""",
        env,
    )
    [warning] = warnings_of(ended)
    assert missing in warning
    assert LANGFUSE_SECRET not in ended.err
    assert ended.out == ["False"]
    assert langfuse.requests == []
    assert set(otlp.spans()) == {"turn", "tool: look"}  # the other address still works


def test_the_keys_without_the_langfuse_address_are_one_warning_that_names_it(
    otlp: Address, langfuse: Address
) -> None:
    env = otlp_env(otlp.url) | langfuse_env(langfuse.url)
    del env["LANGFUSE_BASE_URL"]
    ended = run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
run_turn(trace_text=telemetry.text)
telemetry.close()
""",
        env,
    )
    [warning] = warnings_of(ended)
    assert "LANGFUSE_BASE_URL" in warning
    assert LANGFUSE_SECRET not in ended.err
    assert langfuse.requests == []
    assert set(otlp.spans()) == {"turn", "tool: look"}


@pytest.mark.parametrize("langfuse_text", [False, True])
def test_a_slash_at_the_end_of_an_address_does_no_harm(
    otlp: Address, langfuse: Address, langfuse_text: bool
) -> None:
    run_program(
        f"""
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app", langfuse_text={langfuse_text})
run_turn(trace_text=False)
telemetry.close()
""",
        otlp_env(otlp.url + "/") | langfuse_env(langfuse.url + "/"),
    )
    assert {request.path for request in otlp.requests} == {_TRACES, _METRICS}
    assert {request.path for request in langfuse.requests} == {_LANGFUSE_TRACES}
    assert {r.headers["authorization"] for r in langfuse.requests} == {_langfuse_sign_in()}


def test_a_second_call_is_one_error_and_the_first_setup_stays(otlp: Address) -> None:
    ended = run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
try:
    setup_telemetry(service_name="app")
except ConfigError as error:
    print(error)
run_turn(trace_text=False)
telemetry.close()
telemetry.close()
""",
        otlp_env(otlp.url),
    )
    [error] = ended.out
    assert "already set" in error
    assert set(otlp.spans()) == {"turn", "tool: look"}
    assert warnings_of(ended) == []


def test_the_provider_of_the_application_stays(otlp: Address) -> None:
    ended = run_program(
        """
from opentelemetry.sdk.trace import TracerProvider
own = TracerProvider()
trace.set_tracer_provider(own)
try:
    setup_telemetry(service_name="app")
except ConfigError as error:
    print(error)
print(trace.get_tracer_provider() is own)
"""
        + _ENGINE_ENV,
        otlp_env(otlp.url),
    )
    assert "already set" in ended.out[0]
    assert ended.out[1] == "True"
    assert OTLP_KEY not in "\n".join(ended.out)


@pytest.mark.parametrize(
    "package", ["opentelemetry.sdk", "opentelemetry.instrumentation.logging", "langfuse"]
)
def test_without_the_extra_the_error_names_it(
    otlp: Address, langfuse: Address, package: str
) -> None:
    ended = run_program(
        """
try:
    setup_telemetry(service_name="app")
except ConfigError as error:
    print(error)
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url) | LOGS_ENV,
        without=[package],
    )
    [error] = ended.out
    assert "tradewind[telemetry]" in error


@pytest.mark.parametrize(
    ("with_otlp", "with_logs", "with_langfuse", "what"),
    [
        (
            True,
            True,
            True,
            "traces to OTLP, metrics to OTLP, log lines to OTLP, traces to LangFuse",
        ),
        (True, False, False, "traces to OTLP, metrics to OTLP"),
        (False, False, True, "traces to LangFuse"),
        (False, False, False, None),
    ],
)
def test_one_line_says_what_is_on(
    otlp: Address,
    langfuse: Address,
    with_otlp: bool,
    with_logs: bool,
    with_langfuse: bool,
    what: str | None,
) -> None:
    env: dict[str, str] = {}
    env |= otlp_env(otlp.url) if with_otlp else {}
    env |= LOGS_ENV if with_logs else {}
    env |= langfuse_env(langfuse.url) if with_langfuse else {}
    ended = run_program(
        """
logging.getLogger("tradewind").setLevel(logging.INFO)
setup_telemetry(service_name="app").close()
""",
        env,
    )
    name = "tradewind.adapters.telemetry_setup"
    assert ended.err.splitlines() == ([f"{name} INFO telemetry: on: {what}"] if what else [])


# --- the example of the RUNBOOK ---


def _runbook_block(language: str, must_hold: str) -> str:
    text = (Path(__file__).parents[2] / "docs" / "RUNBOOK.md").read_text()
    block = next(
        b for b in text.split("```")[1:] if b.startswith(language + "\n") and must_hold in b
    )
    return block.removeprefix(language + "\n")


def test_the_runbook_example_sends_to_both_addresses(otlp: Address, langfuse: Address) -> None:
    """The variables and the code of the runbook, with the two addresses on local servers."""
    local = {"OTEL_EXPORTER_OTLP_ENDPOINT": otlp.url, "LANGFUSE_BASE_URL": langfuse.url}
    shell = _runbook_block("sh", "OTEL_EXPORTER_OTLP_ENDPOINT")
    env = dict(re.findall(r'^export (\w+)="(.*)"$', shell, re.MULTILINE)) | local
    program = _runbook_block("python", "setup_telemetry(")
    turns = "    ...  # run the turns"
    assert turns in program
    compile(program, "runbook", "exec")
    program = program.replace(
        turns,
        '    logging.getLogger("app").warning("a line of the app")\n'
        '    trace.get_tracer("app").start_span("work", attributes={"gen_ai.request.model": "m"}).end()',
    )

    ended = run_program(program, env, logging_set=False)

    assert set(otlp.spans()) == {"work"}
    assert set(langfuse.spans()) == {"work"}
    start = "telemetry: on: traces to OTLP, metrics to OTLP, log lines to OTLP, traces to LangFuse"
    assert [line.body.string_value for line in otlp.lines()] == [start, "a line of the app"]
    for request in otlp.requests:
        assert request.headers["authorization"] == "Basic MTIzNDU2OmdsY19leGFtcGxl"
    keys = base64.b64encode(b"cm0example0project0id:sk-lf-example").decode()
    for request in langfuse.requests:
        assert request.headers["authorization"] == f"Basic {keys}"
    assert ended.err.splitlines() == [
        f"INFO:tradewind.adapters.telemetry_setup:{start}",
        "WARNING:app:a line of the app",
    ]


# --- environment, release and sampling, as the runbook says ---

_ONE_SPAN = """
telemetry = setup_telemetry(service_name="app")
trace.get_tracer("app").start_span("work", attributes={"gen_ai.request.model": "m"}).end()
telemetry.close()
"""


def test_the_environment_and_the_release_come_from_the_resource_attributes(
    otlp: Address, langfuse: Address
) -> None:
    env = otlp_env(otlp.url) | langfuse_env(langfuse.url)
    ignored = {"LANGFUSE_TRACING_ENVIRONMENT": "ignored", "LANGFUSE_RELEASE": "ignored"}
    run_program(_ONE_SPAN, env | ignored)
    assert "langfuse.environment" not in langfuse.text()
    assert "ignored" not in langfuse.text()

    resource = "langfuse.environment=production,langfuse.release=1.2"
    run_program(_ONE_SPAN, env | {"OTEL_RESOURCE_ATTRIBUTES": resource})
    assert "production" in langfuse.text()
    assert "production" in otlp.text()


def test_the_sampler_of_the_environment_applies_to_both_addresses(
    otlp: Address, langfuse: Address
) -> None:
    env = otlp_env(otlp.url) | langfuse_env(langfuse.url)
    env |= {"LANGFUSE_SAMPLE_RATE": "1", "OTEL_TRACES_SAMPLER": "parentbased_traceidratio"}
    run_program(_ONE_SPAN, env | {"OTEL_TRACES_SAMPLER_ARG": "0"})
    assert otlp.spans() == {}
    assert langfuse.spans() == {}
