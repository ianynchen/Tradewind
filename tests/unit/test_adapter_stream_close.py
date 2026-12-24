"""An abandoned `run()` closes the adapter's inner `_run_turn` stream at once
(its cleanup, such as the engine interrupt, must not wait for the event loop's
late async-generator finalizer)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any

import pytest

from tradewind.adapters.claude_backend import ClaudeBackend
from tradewind.adapters.codex_backend import CodexBackend
from tradewind.adapters.cursor_backend import CursorBackend
from tradewind.application.config import NativeStoreConfig
from tradewind.domain.events import Event, TextDelta, TurnStarted
from tradewind.domain.models import ModelSpec, Profile, SubscriptionAuth


def _profile(backend: str) -> Profile:
    return Profile(
        backend=backend,  # type: ignore[arg-type]
        auth=SubscriptionAuth(),
        models={"standard": ModelSpec(model="m")},
    )


@pytest.mark.parametrize("cls", [ClaudeBackend, CodexBackend, CursorBackend])
async def test_closing_run_closes_run_turn_before_it_returns(
    cls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    async def fake_run_turn(_ctx: object) -> AsyncIterator[Event]:
        try:
            yield TurnStarted(turn_id="t")
            yield TextDelta(text="x")
        finally:
            closed.append(True)

    backend = cls(_profile(cls.name), NativeStoreConfig())
    monkeypatch.setattr(backend, "_run_turn", fake_run_turn)
    ctx = SimpleNamespace(
        session=SimpleNamespace(options_snapshot={}),
        builtin=None,
        output_schema=None,
        max_tool_rounds=None,
    )

    async with aclosing(backend.run(ctx)) as events:  # type: ignore[arg-type]
        async for _event in events:
            break

    assert closed == [True]
