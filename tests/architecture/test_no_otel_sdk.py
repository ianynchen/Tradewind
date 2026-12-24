"""The library uses the OpenTelemetry API only. The SDK and the exporters are for the modules
of `setup_telemetry`, which only an application calls."""

import ast
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
_FORBIDDEN = ("opentelemetry.sdk", "opentelemetry.exporter")
_SETUP = {
    "telemetry_setup.py",
    "langfuse_spans.py",
    "mcp_spans.py",
    "otlp_logs.py",
    "otlp_metrics.py",
    "otlp_spans.py",
    "span_text.py",
}


def forbidden_imports(source: str) -> list[str]:
    """The imported names of `source` that reach the SDK or an exporter."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            # `from opentelemetry import sdk` imports the module `opentelemetry.sdk`
            names += [f"{node.module}.{alias.name}" for alias in node.names]
    return [name for name in names if name.startswith(_FORBIDDEN)]


@pytest.mark.parametrize(
    "source",
    [
        "import opentelemetry.sdk.trace",
        "from opentelemetry.sdk import trace",
        "from opentelemetry import sdk",
        "from opentelemetry import exporter",
        "from opentelemetry.exporter.otlp.proto.http import trace_exporter",
    ],
)
def test_the_check_finds_every_form_of_an_sdk_import(source: str) -> None:
    assert forbidden_imports(source) != []


def test_the_check_lets_the_api_through() -> None:
    assert (
        forbidden_imports("from opentelemetry import trace\nfrom opentelemetry.trace import Span")
        == []
    )


def test_only_the_setup_imports_the_opentelemetry_sdk_or_an_exporter() -> None:
    # import-linter sees an external package by its root only, so it cannot state this.
    found = {
        path.name: forbidden_imports(path.read_text())
        for path in _SRC.rglob("*.py")
        if forbidden_imports(path.read_text())
    }
    assert found.keys() == _SETUP
