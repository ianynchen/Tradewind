"""The addresses of the `setup_telemetry` tests."""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest
from telemetry_setup_support import Address, address


@pytest.fixture
def otlp() -> Iterator[Address]:
    with address() as it:
        yield it


@pytest.fixture
def langfuse() -> Iterator[Address]:
    with address() as it:
        yield it


@pytest.fixture(params=["refuses", "never answers"])
def dead_url(request: pytest.FixtureRequest) -> Iterator[str]:
    with socket.socket() as it:
        it.bind(("127.0.0.1", 0))
        if request.param == "never answers":
            it.listen()
        yield f"http://127.0.0.1:{it.getsockname()[1]}"
