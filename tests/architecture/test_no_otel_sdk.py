"""The library uses the OpenTelemetry API only; it never sets up an SDK or an exporter."""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"


def test_no_module_imports_the_opentelemetry_sdk_or_an_exporter() -> None:
    # import-linter sees an external package by its root only, so it cannot state this.
    found: list[str] = []
    for path in _SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            found += [
                f"{path.name}: {name}"
                for name in names
                if name.startswith(("opentelemetry.sdk", "opentelemetry.exporter"))
            ]
    assert found == []
