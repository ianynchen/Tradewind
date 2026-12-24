"""`setup_telemetry`: which spans, headers and texts reach which address, and how it ends."""

from __future__ import annotations

import base64
import json
import socket
from collections.abc import Iterator

import pytest
from telemetry_setup_support import (
    LANGFUSE_SECRET,
    LOGS_ENV,
    OTLP_KEY,
    Address,
    Ended,
    address,
    attributes,
    langfuse_env,
    otlp_env,
    run_program,
)

_TRACES = "/v1/traces"
_LOGS = "/v1/logs"
_LANGFUSE_TRACES = "/api/public/otel/v1/traces"
_ENGINE_ENV = """
import subprocess
print(subprocess.run(["env"], capture_output=True, text=True).stdout)
"""


@pytest.fixture
def otlp() -> Iterator[Address]:
    with address() as it:
        yield it


@pytest.fixture
def langfuse() -> Iterator[Address]:
    with address() as it:
        yield it


def _warnings(ended: Ended) -> list[str]:
    return [line for line in ended.err.splitlines() if " WARNING " in line or " ERROR " in line]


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
    assert {request.path for request in otlp.requests} == {_TRACES}
    assert {request.path for request in langfuse.requests} == {_LANGFUSE_TRACES}
    assert "app-1" in otlp.text()
    assert "app-1" in langfuse.text()
    for request in otlp.requests:
        assert request.headers["authorization"] == f"Basic {OTLP_KEY}"
        assert request.headers["x-scope-orgid"] == "org-1"
    for request in langfuse.requests:
        assert request.headers["authorization"] == _langfuse_sign_in()
        assert "x-scope-orgid" not in request.headers
    assert _warnings(ended) == []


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


@pytest.fixture(params=["refuses", "never answers"])
def dead_url(request: pytest.FixtureRequest) -> Iterator[str]:
    with socket.socket() as it:
        it.bind(("127.0.0.1", 0))
        if request.param == "never answers":
            it.listen()
        yield f"http://127.0.0.1:{it.getsockname()[1]}"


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
    assert len(_warnings(ended)) == fails
    if fails:
        assert "ValueError" in _warnings(ended)[0]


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
    [warning] = _warnings(ended)
    assert missing in warning
    assert LANGFUSE_SECRET not in ended.err
    assert ended.out == ["False"]
    assert langfuse.requests == []
    assert set(otlp.spans()) == {"turn", "tool: look"}  # the other address still works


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
    assert {request.path for request in otlp.requests} == {_TRACES}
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
    assert _warnings(ended) == []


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


_ONE_LINE = """
telemetry = setup_telemetry(service_name="app-1")
with trace.get_tracer("app").start_as_current_span("work"):
    logging.getLogger("app.part").warning("line %d", 1, extra={"made_up": "value-1"})
telemetry.close()
"""


def test_the_log_lines_go_out_only_with_their_setting(otlp: Address, langfuse: Address) -> None:
    ended = run_program(_ONE_LINE, otlp_env(otlp.url) | langfuse_env(langfuse.url) | LOGS_ENV)

    [line] = otlp.lines()
    assert line.body.string_value == "line 1"
    assert line.severity_text == "WARN"
    assert attributes(line) == {"made_up": "value-1"}
    span = otlp.spans()["work"]
    assert (line.trace_id, line.span_id) == (span.trace_id, span.span_id)
    [request] = [request for request in otlp.requests if request.path == _LOGS]
    assert b"app-1" in request.body
    assert request.headers["authorization"] == f"Basic {OTLP_KEY}"
    assert "line 1" not in langfuse.text()
    assert ended.err.splitlines() == ["app.part WARNING line 1"]  # the present handler stays


@pytest.mark.parametrize("setting", [{}, {"OTEL_LOGS_EXPORTER": "none"}])
def test_without_their_setting_no_log_line_goes_out(
    otlp: Address, langfuse: Address, setting: dict[str, str]
) -> None:
    run_program(_ONE_LINE, otlp_env(otlp.url) | langfuse_env(langfuse.url) | setting)
    assert set(otlp.spans()) == {"work"}
    assert "line 1" not in otlp.text() + langfuse.text()


def test_log_lines_without_an_otlp_address_are_one_warning(langfuse: Address) -> None:
    ended = run_program(
        """
from telemetry_setup_support import run_turn
telemetry = setup_telemetry(service_name="app")
print(len(logging.getLogger().handlers))
run_turn(trace_text=False)
telemetry.close()
""",
        langfuse_env(langfuse.url) | LOGS_ENV,
    )
    [warning] = _warnings(ended)
    assert "OTEL_LOGS_EXPORTER" in warning
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in warning
    assert ended.out == ["1"]
    assert set(langfuse.spans()) == {"turn", "tool: look"}


def test_a_dead_address_does_not_make_new_lines_for_itself(otlp: Address) -> None:
    otlp.status = 401
    ended = run_program(
        """
import time
logging.getLogger().setLevel(logging.DEBUG)  # the HTTP library writes a line for each request
logging.getLogger("tradewind").setLevel(logging.WARNING)
telemetry = setup_telemetry(service_name="app")
logging.getLogger("app").warning("line 1")
time.sleep(1)  # some times the delay of the queue
telemetry.close()
""",
        otlp_env(otlp.url) | LOGS_ENV | {"OTEL_BLRP_SCHEDULE_DELAY": "50"},
    )
    assert [line.body.string_value for line in otlp.lines()] == ["line 1"]
    assert "Failed to export logs batch code: 401" in ended.err
    assert "urllib3" in ended.err


def test_the_lines_of_the_telemetry_libraries_stay_here(otlp: Address) -> None:
    ended = run_program(
        """
telemetry = setup_telemetry(service_name="app")
for name in ("opentelemetry.sdk", "langfuse", "opentelemetry_of_the_app"):
    logging.getLogger(name).warning("from %s", name)
telemetry.close()
""",
        otlp_env(otlp.url) | LOGS_ENV,
    )
    assert [line.body.string_value for line in otlp.lines()] == ["from opentelemetry_of_the_app"]
    assert len(_warnings(ended)) == 3


_ROOT = """
def root():
    it = logging.getLogger()
    return it.level, list(it.handlers), list(it.filters)
before = root()
"""


def test_after_close_the_root_logger_is_as_before(otlp: Address) -> None:
    ended = run_program(
        _ROOT
        + """
telemetry = setup_telemetry(service_name="app")
print(root() == before)
telemetry.close()
print(root() == before)
logging.getLogger("app").warning("too late")
""",
        otlp_env(otlp.url) | LOGS_ENV,
    )
    assert ended.out == ["False", "True"]
    assert otlp.lines() == []
    assert ended.err.splitlines() == ["app WARNING too late"]


@pytest.mark.parametrize(
    "bad",
    [
        {"OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "0"},  # the queue of the log lines raises
        {"LANGFUSE_SAMPLE_RATE": "not-a-number"},  # LangFuse raises, after the log part
    ],
)
def test_a_setup_that_fails_leaves_no_log_handler_and_no_thread(
    otlp: Address, langfuse: Address, bad: dict[str, str]
) -> None:
    ended = run_program(
        _ROOT
        + """
import threading
setup_telemetry(service_name="app")
print(root() == before)
print([thread.name for thread in threading.enumerate() if "Otel" in thread.name])
""",
        otlp_env(otlp.url) | langfuse_env(langfuse.url) | LOGS_ENV | bad,
    )
    assert ended.out == ["True", "[]"]
    [warning] = _warnings(ended)
    assert "the setup failed (ValueError)" in warning


def test_the_process_ends_with_a_dead_address_for_the_log_lines(dead_url: str) -> None:
    ended = run_program(
        """
import time
telemetry = setup_telemetry(service_name="app")
logging.getLogger("app").warning("line 1")
start = time.time()
telemetry.close(2)
print(time.time() - start, time.time())
""",
        otlp_env(dead_url) | LOGS_ENV,
    )
    took, closed_at = map(float, ended.out[0].split())
    assert took < 3
    assert ended.at - closed_at < 3
    assert "Traceback" not in ended.err


@pytest.mark.parametrize(
    ("with_otlp", "with_logs", "with_langfuse", "what"),
    [
        (True, True, True, "traces to OTLP, log lines to OTLP, traces to LangFuse"),
        (True, False, False, "traces to OTLP"),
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
