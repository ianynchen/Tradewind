"""Shared set-up of the `setup_telemetry` tests. The OpenTelemetry provider is global and can be
set once for a process, so each test runs its program in a new process. The two addresses are
servers of the test on 127.0.0.1."""

from __future__ import annotations

import gzip
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord
from opentelemetry.proto.metrics.v1.metrics_pb2 import HistogramDataPoint, Metric, NumberDataPoint
from opentelemetry.proto.trace.v1.trace_pb2 import Span
from telemetry_support import ScriptedBackend, completed

OTLP_KEY = "not-a-real-key"
LANGFUSE_SECRET = "not-a-real-secret"

# What each program starts with.
_PRELUDE = """
import logging, os, sys
from opentelemetry import baggage, context, metrics, propagate, trace
from tradewind import setup_telemetry
from tradewind.domain.errors import ConfigError
"""
_LOGGING = 'logging.basicConfig(format="%(name)s %(levelname)s %(message)s")\n'


@dataclass(frozen=True)
class Request:
    path: str
    headers: dict[str, str]  # the names in lower case
    body: bytes


class Address:
    """A server that keeps what it gets, and answers with `status`."""

    def __init__(self) -> None:
        self.requests: list[Request] = []
        self.status = 200
        address, requests = self, self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                headers = {name.lower(): value for name, value in self.headers.items()}
                if headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                requests.append(Request(self.path, headers, body))
                self.send_response(address.status)
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def spans(self) -> dict[str, Span]:
        """The spans it got, by name; a name that came twice is an error."""
        found: dict[str, Span] = {}
        for request in self.requests:
            if not request.path.endswith("/traces"):
                continue
            for resource in ExportTraceServiceRequest.FromString(request.body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        assert span.name not in found
                        found[span.name] = span
        return found

    def lines(self) -> list[LogRecord]:
        """The log lines it got."""
        return [
            line
            for request in self.requests
            if request.path == "/v1/logs"
            for resource in ExportLogsServiceRequest.FromString(request.body).resource_logs
            for scope in resource.scope_logs
            for line in scope.log_records
        ]

    def metrics(self) -> dict[str, Metric]:
        """The metrics it got, by name; a name that came twice is an error."""
        found: dict[str, Metric] = {}
        for request in self.requests:
            if request.path != "/v1/metrics":
                continue
            for resource in ExportMetricsServiceRequest.FromString(request.body).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        assert metric.name not in found
                        found[metric.name] = metric
        return found

    def text(self) -> str:
        """Everything it got, to search for a text in any field."""
        return "".join(request.body.decode("utf-8", "replace") for request in self.requests)


@contextmanager
def address() -> Iterator[Address]:
    it = Address()
    threading.Thread(target=it.server.serve_forever, daemon=True).start()
    yield it
    it.server.shutdown()
    it.server.server_close()


def otlp_env(url: str) -> dict[str, str]:
    return {
        "OTEL_EXPORTER_OTLP_ENDPOINT": url,
        "OTEL_EXPORTER_OTLP_HEADERS": f"authorization=Basic%20{OTLP_KEY},x-scope-orgid=org-1",
    }


def langfuse_env(url: str) -> dict[str, str]:
    return {
        "LANGFUSE_BASE_URL": url,
        "LANGFUSE_PUBLIC_KEY": "pk-lf-1",
        "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
    }


LOGS_ENV = {"OTEL_LOGS_EXPORTER": "otlp"}


def attributes(
    of: Span | LogRecord | HistogramDataPoint | NumberDataPoint,
) -> dict[str, str]:
    return {entry.key: entry.value.string_value for entry in of.attributes}


@dataclass(frozen=True)
class Ended:
    out: list[str]
    err: str
    at: float  # the time at which the process ended


def warnings_of(ended: Ended) -> list[str]:
    return [line for line in ended.err.splitlines() if " WARNING " in line or " ERROR " in line]


def run_program(
    code: str, env: dict[str, str], *, without: Sequence[str] = (), logging_set: bool = True
) -> Ended:
    """Run `code` in a new process with no other telemetry variable than those of `env`, and as if
    the packages `without` were not installed. With `logging_set` false the program sets up `logging`
    itself."""
    hide = "import sys\n" + "".join(f"sys.modules[{name!r}] = None\n" for name in without)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "LANGFUSE_"))}
    here = Path(__file__).parent
    done = subprocess.run(
        [sys.executable, "-c", hide + _PRELUDE + (_LOGGING if logging_set else "") + code],
        env={**clean, **env, "PYTHONPATH": str(here)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    ended = time.time()
    assert done.returncode == 0, done.stderr
    return Ended(done.stdout.splitlines(), done.stderr, ended)


def run_turn(
    *,
    trace_text: bool,
    prompt: str = "hi",
    answer: str = "ok",
    tool_in: str = "",
    tool_out: str = "",
) -> None:
    """One turn of a real client with one tool call; only the engine is a fake. For a program."""
    import tempfile

    from pydantic import SecretStr

    from tradewind.application.client import Tradewind
    from tradewind.application.config import TradewindConfig
    from tradewind.domain.events import ItemCompleted
    from tradewind.domain.models import (
        ApiKeyAuth,
        ModelSpec,
        NormalizedMessage,
        Profile,
        SessionOptions,
    )

    profile = Profile(
        backend="langchain",
        auth=ApiKeyAuth(api_key=SecretStr("sk-test")),
        models={"standard": ModelSpec(model="model-standard")},
    )
    use = {"id": "c1", "name": "look", "input": {"q": tool_in}}
    result = {"tool_use_id": "c1", "content": tool_out, "is_error": False}
    events = [
        ItemCompleted(message=NormalizedMessage(role="assistant", kind="tool_use", content=use)),
        ItemCompleted(message=NormalizedMessage(role="tool", kind="tool_result", content=result)),
        completed(answer, usage={"input_tokens": 7, "output_tokens": 2}, cost=0.25),
    ]

    async def turn() -> None:
        client = Tradewind(
            TradewindConfig(
                profiles={"default": profile},
                default_profile="default",
                store=Path(folder) / "s.db",
                trace_text=trace_text,
            )
        )
        client._backends["default"] = ScriptedBackend(profile, list(events))
        session = await client.create("33333333-3333-3333-3333-333333333333", SessionOptions())
        await session.run(prompt)

    with tempfile.TemporaryDirectory() as folder:
        anyio.run(turn)
