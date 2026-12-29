"""Tests for tradewind.domain.models: SessionOptions.snapshot(), Tool, Capabilities.

Snapshot rule under test (controller ruling, binding over the brief's self-
correcting prose): McpServerDef.env/headers values are kept verbatim in the
snapshot ONLY when already "ref:"-prefixed; any other value is replaced with
the literal "ref:missing" and the snapshot is flagged has_unrefed_secrets=True.
This is I-2: secrets never land in the store.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tradewind.domain.models import (
    BuiltinTools,
    Capabilities,
    McpServerDef,
    SessionOptions,
    Tool,
    WebAccess,
    builtin_from_snapshot,
    engine_compaction_record,
    web_from_snapshot,
)


def _capabilities_kwargs(**overrides: bool) -> dict[str, bool]:
    base: dict[str, bool] = {
        "supports_system_prompt": True,
        "supports_structured_output": True,
        "supports_interactive_permissions": True,
        "supports_in_process_tools": True,
        "supports_native_resume": True,
        "supports_fork": True,
        "supports_transcript_read": True,
        "supports_tool_round_cap": True,
        "supports_turn_retry": True,
        "supports_deny_reason": True,
    }
    base.update(overrides)
    return base


async def _handler(**_: Any) -> dict[str, Any]:
    return {"ok": True}


def _tool(name: str = "search") -> Tool:
    return Tool(
        name=name,
        description="search the web",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=_handler,
    )


def _mcp_server(
    env: dict[str, str] | None = None, headers: dict[str, str] | None = None
) -> McpServerDef:
    return McpServerDef(
        name="fs",
        transport="stdio",
        command=["mcp-server-fs"],
        env=env or {},
        headers=headers or {},
    )


class _DummyBroker:
    async def decide(self, _tool_name: str, _tool_input: dict[str, Any]) -> str:
        return "allow"


# --- Capabilities: missing flag fails (Step 1) ---


def test_capabilities_missing_flag_fails_validation() -> None:
    kwargs = _capabilities_kwargs()
    del kwargs["supports_fork"]
    with pytest.raises(ValidationError):
        Capabilities(**kwargs)


def test_capabilities_with_all_flags_constructs() -> None:
    caps = Capabilities(**_capabilities_kwargs())
    assert caps.supports_fork is True


# --- Tool: accepts async handler (Step 1) ---


async def test_tool_accepts_and_invokes_async_handler() -> None:
    tool = _tool()
    result = await tool.handler(query="x")
    assert result == {"ok": True}


# --- SessionOptions.snapshot(): excludes live objects (Step 1) ---


def test_snapshot_excludes_tool_handlers() -> None:
    options = SessionOptions(tools=[_tool()])
    snap = options.snapshot()
    assert "handler" not in snap["tools"][0]


def test_snapshot_excludes_permission_broker() -> None:
    options = SessionOptions(permission_broker=_DummyBroker())
    snap = options.snapshot()
    assert "permission_broker" not in snap


# --- SessionOptions.snapshot(): includes tool names + schemas (Step 1) ---


def test_snapshot_includes_tool_names_and_schemas() -> None:
    tool = _tool(name="search")
    options = SessionOptions(tools=[tool])
    snap = options.snapshot()
    assert snap["tools"] == [
        {
            "name": "search",
            "description": "search the web",
            "input_schema": tool.input_schema,
        }
    ]


# --- SessionOptions.snapshot(): MCP redaction rule (Step 1, controller ruling) ---


def test_snapshot_keeps_ref_prefixed_mcp_env_verbatim() -> None:
    server = _mcp_server(env={"API_KEY": "ref:openai-key"})
    options = SessionOptions(mcp_servers=[server])
    snap = options.snapshot()
    assert snap["mcp_servers"][0]["env"] == {"API_KEY": "ref:openai-key"}
    assert snap["has_unrefed_secrets"] is False


def test_snapshot_keeps_ref_prefixed_mcp_headers_verbatim() -> None:
    server = _mcp_server(headers={"Authorization": "ref:auth-token"})
    options = SessionOptions(mcp_servers=[server])
    snap = options.snapshot()
    assert snap["mcp_servers"][0]["headers"] == {"Authorization": "ref:auth-token"}
    assert snap["has_unrefed_secrets"] is False


def test_snapshot_redacts_non_ref_mcp_env_and_flags_it() -> None:
    server = _mcp_server(env={"API_KEY": "sk-live-secret"})
    options = SessionOptions(mcp_servers=[server])
    snap = options.snapshot()
    assert snap["mcp_servers"][0]["env"] == {"API_KEY": "ref:missing"}
    assert snap["has_unrefed_secrets"] is True


def test_snapshot_redacts_non_ref_mcp_headers_and_flags_it() -> None:
    server = _mcp_server(headers={"Authorization": "Bearer sk-live"})
    options = SessionOptions(mcp_servers=[server])
    snap = options.snapshot()
    assert snap["mcp_servers"][0]["headers"] == {"Authorization": "ref:missing"}
    assert snap["has_unrefed_secrets"] is True


def test_snapshot_has_unrefed_secrets_false_when_no_mcp_servers() -> None:
    options = SessionOptions()
    snap = options.snapshot()
    assert snap["has_unrefed_secrets"] is False


# --- SessionOptions.snapshot(): other declarative parts (sensible coverage) ---


def test_snapshot_includes_declarative_scalar_fields() -> None:
    options = SessionOptions(
        profile="default",
        system_prompt="be helpful",
        tier="fast",
        output_schema={"type": "object"},
        cwd=Path("/tmp/work"),
    )
    snap = options.snapshot()
    assert snap["profile"] == "default"
    assert snap["system_prompt"] == "be helpful"
    assert snap["tier"] == "fast"
    assert snap["output_schema"] == {"type": "object"}
    assert snap["cwd"] == "/tmp/work"


def test_snapshot_cwd_none_stays_none() -> None:
    options = SessionOptions()
    snap = options.snapshot()
    assert snap["cwd"] is None


# --- broker decision normalization (FR-4.4) ---


def test_normalize_decision_accepts_both_forms() -> None:
    from tradewind.domain.models import Denial, normalize_decision

    # Existing string brokers are untouched: strings normalize losslessly.
    assert normalize_decision("allow") == ("allow", None, False)
    assert normalize_decision("deny") == ("deny", None, False)
    # A bare Denial() is exactly equivalent to "deny".
    assert normalize_decision(Denial()) == ("deny", None, False)
    assert normalize_decision(Denial(reason="not in scope")) == ("deny", "not in scope", False)
    assert normalize_decision(Denial(reason="stop", terminate=True)) == ("deny", "stop", True)


# --- engine_compaction_record: only what the caller cannot derive ---


def test_engine_compaction_record_omits_source_and_backend() -> None:
    """Design decision (2026-09-03): no `source`/`backend` field. A caller
    reading `session.stream()` knows the session, and one reading
    `tw.history(session_id)` queried by it -- the profile, and therefore
    the backend, follows either way, so both fields would restate what the
    caller already holds."""
    record = engine_compaction_record(summary="a checkpoint")

    assert record.kind == "compaction"
    assert set(record.content) == {"summary"}
    assert "source" not in record.content
    assert "backend" not in record.content


def test_engine_compaction_record_omits_absent_fields_entirely() -> None:
    # An engine that exposes no summary must not get an empty-string one:
    # absence is honest, a blank checkpoint is a lie of shape.
    record = engine_compaction_record(native_id="native-turn-1")

    assert record.content == {}
    assert record.native_id == "native-turn-1"


def test_engine_compaction_record_carries_claude_trigger_only() -> None:
    record = engine_compaction_record(trigger="manual")

    assert record.content == {"trigger": "manual"}


# --- web access setting (07-web-access §2) ---


def test_web_access_defaults_and_snapshot() -> None:
    assert SessionOptions().web is None
    assert SessionOptions().snapshot()["web"] is None
    snap = SessionOptions(web=WebAccess(search=True, fetch=False)).snapshot()
    assert snap["web"] == {"search": True, "fetch": False, "observed": False}
    assert web_from_snapshot(snap) == WebAccess(search=True, fetch=False)


def test_an_old_snapshot_has_no_web() -> None:
    assert web_from_snapshot({"tools": []}) is None


def test_capabilities_web_modes_default_to_none() -> None:
    required = dict.fromkeys(_capabilities_kwargs(), False)
    caps = Capabilities(**required)
    assert caps.web_search is None and caps.fetch_url is None


def test_web_access_observed_round_trips() -> None:
    web = WebAccess(search=True, fetch=True, observed=True)
    snap = SessionOptions(web=web).snapshot()
    assert snap["web"] == {"search": True, "fetch": True, "observed": True}
    assert web_from_snapshot(snap) == web


# --- built-in tools setting ---


def test_builtin_tools_round_trip_through_the_snapshot() -> None:
    original = BuiltinTools(
        tools=("Read", "Bash"),
        writable=(Path("/work/extra"),),
        sandbox_writable=("/work/cache-*",),
        deny_read=(Path("/work/secret.txt"),),
        allowed_domains=("example.com",),
        env_allow=("PATH", "LC_*"),
        env={"MODE": "ci"},
        allow_local_binding=True,
        allow_certificate_service=True,
        allow_unix_sockets=(Path("/work/service.sock"),),
    )
    snap = SessionOptions(builtin=original).snapshot()

    assert builtin_from_snapshot(json.loads(json.dumps(snap))) == original
    assert builtin_from_snapshot({"tools": []}) is None
    assert SessionOptions().snapshot()["builtin"] is None


def test_a_snapshot_before_the_sandbox_permissions_reads_as_false() -> None:
    builtin = builtin_from_snapshot({"builtin": {"tools": ["Bash"]}})

    assert builtin is not None and builtin.allow_local_binding is False
    assert builtin.allow_certificate_service is False
    assert builtin.sandbox_writable == ()
    assert builtin.allow_unix_sockets == ()


@pytest.mark.parametrize(
    "bad",
    [
        {"tools": ()},
        {"tools": ("Read", "Read")},
        {"tools": ("WebFetch",)},
        {"tools": ("Read",), "writable": (Path("rel/dir"),)},
        {"tools": ("Read",), "deny_read": (Path("rel/file"),)},
        {"tools": ("Bash",), "sandbox_writable": ("rel/*",)},
        {"tools": ("Bash",), "allow_unix_sockets": (Path("rel/service.sock"),)},
    ],
)
def test_builtin_tools_refuse_a_bad_setting(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BuiltinTools(**bad)
