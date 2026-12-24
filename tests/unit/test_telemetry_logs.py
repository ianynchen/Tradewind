"""`setup_telemetry`: which log lines reach the OTLP address, and what stays of the logging setup."""

from __future__ import annotations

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

_LOGS = "/v1/logs"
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
    [warning] = warnings_of(ended)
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
    assert len(warnings_of(ended)) == 3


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
    [warning] = warnings_of(ended)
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


def test_a_bad_log_line_does_not_reach_the_application(otlp: Address) -> None:
    ended = run_program(
        """
telemetry = setup_telemetry(service_name="app")
logging.getLogger("app").warning("n %d", "x")
logging.getLogger("app").warning("line 1")
telemetry.close()
""",
        otlp_env(otlp.url) | LOGS_ENV,
    )
    assert [line.body.string_value for line in otlp.lines()] == ["line 1"]
    # one from the present handler and one from ours
    assert ended.err.count("--- Logging error ---") == 2
