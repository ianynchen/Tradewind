"""Turn runner: orchestrates one turn end to end (task-9 brief).

`TurnRunner.execute()` is the one place that: merges option layers into an
effective tier and resolves it to a `ModelSpec` via the session's profile;
mints the turn id and opens it in the store (`begin_turn`, `TurnInProgress`
propagates -- I-5); builds the `ToolHost`/broker/`TurnContext` for this
turn; mirrors every `ItemCompleted` into the store as the backend emits it;
forwards every event to both the caller's stream and the config's
`on_event` tap; and finalizes the turn's terminal status in the store no
matter how the backend's event stream ends (clean completion, `TurnFailed`,
mid-turn interrupt, or the caller abandoning the stream early).

Constructed once per `Tradewind` instance (`client.py`), which supplies the
store, config, and a `resolve_backend` callback so this module never has to
import an adapter itself (GUIDELINES §8 "dependencies flow inward" --
`application` may not import `adapters`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Protocol, cast

import anyio

from tradewind.application.config import TradewindConfig
from tradewind.application.policy_gate import PolicyGate
from tradewind.application.ports import Backend, SessionStorePort, TurnContext
from tradewind.application.process_report import (
    EngineWatch,
    ProcInfo,
    log_report,
    report_event,
)
from tradewind.application.resume import ResumePlanner
from tradewind.application.session_cost import COST_TOTAL_KEY, turn_cost
from tradewind.application.supervisor import WorkSupervisor
from tradewind.application.telemetry import TurnEnd, TurnTrace, tokens
from tradewind.application.tool_host import RESULT_TOOL_NAME, SHIM_MODULE, ToolHost
from tradewind.application.web_fetch import FETCH_TOOL_NAME, fetch_tool
from tradewind.application.workspace_decision import apply_delete, check_backup_dir, resolve
from tradewind.application.workspace_scan import scan_session
from tradewind.domain.errors import (
    ConfigError,
    SessionNotFound,
    TurnInProgress,
    Unsupported,
)
from tradewind.domain.events import Event, ItemCompleted, TurnCompleted, TurnFailed, TurnStarted
from tradewind.domain.models import (
    BuiltinTools,
    CustomizationDecision,
    EndReason,
    HistoryScope,
    ModelSpec,
    NormalizedMessage,
    Profile,
    SessionOptions,
    SessionRow,
    StoredMessage,
    TierName,
    TurnResult,
    TurnStatus,
    Verdict,
    WebAccess,
    builtin_from_snapshot,
    customization_notice,
    timeout_notice,
    web_from_snapshot,
)
from tradewind.domain.policy import Rule, TurnVars, floor_tradewind
from tradewind.domain.supervision import Limits

_logger = logging.getLogger(__name__)


def _turn_ended_extra(
    end: TurnEnd, session_id: str, turn_id: str, backend: str, model: ModelSpec, started: float
) -> dict[str, object]:
    """The fields of the log line of a turn: ids, outcome, time, tokens and cost
    (None when not reported). Never text."""
    counted = tokens(end.usage) if end.usage else None
    return {
        "session_id": session_id,
        "turn_id": turn_id,
        "backend": backend,
        "model": model.model,
        "status": end.status,
        "end_reason": end.reason,
        "duration_s": time.monotonic() - started,
        "tokens_input": counted.input if counted else None,
        "tokens_output": counted.output if counted else None,
        "tokens_cache_read": counted.cache_read if counted else None,
        "tokens_cache_write": counted.cache_write if counted else None,
        "cost_usd": end.cost_usd,
    }


class _CompactHistory(Protocol):
    """The duck-typed manual-compaction seam a mirror-rebuilding backend
    exposes (`LangchainBackend.compact_history`) -- typed here so
    `TurnRunner.compact`'s `getattr` cast spells the real signature (same
    reasoning as the `take_native_session_id` cast in `execute`)."""

    def __call__(
        self,
        model_spec: ModelSpec,
        history: list[StoredMessage],
        *,
        keep_recent_tokens: int,
        instructions: str | None = None,
    ) -> Awaitable[tuple[StoredMessage, dict[str, int]]]: ...


class _AllowAllBroker:
    """Fallback used when neither `SessionOptions.permission_broker` nor
    `TradewindConfig.permission_broker` is set: permits every tool call.

    Controller ruling (task-9 fix round 1): APPROVED as the default -- a
    caller that registers tools without wiring a broker gets those tools
    callable, not silently inert (FR-4.1 requires a broker be *consulted*,
    not that a caller-supplied one always exists). See also
    `TradewindConfig.permission_broker`'s field comment. Test-locked by
    `tests/unit/test_turn_runner.py::test_tool_executes_when_no_broker_is_configured_anywhere`.
    """

    # Duck-typed marker (final review wave, item 3a): lets a backend that
    # needs to know whether the *effective* broker is exactly this no-op
    # fallback -- as opposed to any caller-supplied `PermissionBroker`, of
    # whatever concrete type -- tell the two apart via `getattr(ctx.broker,
    # "is_default_allow_all", False)` rather than an `isinstance` check.
    # `CodexBackend` is the first consumer (a safer `sandbox` default when
    # nothing gates tool calls at all -- see its own module docstring's
    # "Approval/sandbox defaults" section). Duck-typing, not an
    # `isinstance` check against this class, deliberately keeps `adapters`
    # from having to import `application.turn_runner` itself (it may only
    # import `application.config`/`.ports`/`.tool_host` -- GUIDELINES §8) --
    # the same reasoning `TurnRunner.execute`'s own `getattr(backend,
    # "take_native_session_id", None)` uses in the opposite direction.
    is_default_allow_all: ClassVar[bool] = True

    async def decide(self, _tool_name: str, _tool_input: dict[str, object]) -> Verdict:
        return "allow"


def _resolve_profile(config: TradewindConfig, profile_name: str) -> Profile:
    # A small, deliberate duplicate of `client._resolve_profile`'s lookup
    # (not its `None`-defaults-to-`default_profile` branch, which this
    # caller never needs -- `session_row.profile` is always concrete):
    # `turn_runner` cannot import from `client` without creating the import
    # cycle client.py -> turn_runner.py -> client.py.
    profile = config.profiles.get(profile_name)
    if profile is None:
        raise ConfigError(f"unknown profile {profile_name!r}")
    return profile


def _effective_tier(
    profile: Profile,
    snapshot: dict[str, object],
    overrides: dict[str, object],
    defaults_tier: TierName,
) -> TierName:
    """Merge `TurnDefaults.tier < snapshot["tier"] < overrides["tier"]`
    (task-9 ruling) and validate the result against `profile.models`.

    `TurnDefaults.request_timeout_s` is the other field named in this
    layering, but it is UNIMPLEMENTED here -- not merged into anything,
    not read, not enforced. Wiring a wall-clock timeout needs a decision
    this runner doesn't make on its own (what termination status a timeout
    gets; none of `completed`/`failed`/`interrupted` was specified for it):
    flagged for a later task rather than guessed at, same pattern as
    `ctx.output_schema` in the langchain adapter.
    """
    override_tier = overrides.get("tier")
    if override_tier is not None:
        tier = cast(TierName, override_tier)
    else:
        snapshot_tier = snapshot.get("tier")
        tier = cast(TierName, snapshot_tier) if snapshot_tier is not None else defaults_tier
    if tier not in profile.models:
        raise ConfigError(f"unknown tier {tier!r} for profile with models {sorted(profile.models)}")
    return tier


def _effective_system_prompt(session: SessionRow, overrides: dict[str, object]) -> str | None:
    override = overrides.get("system_prompt")
    if override is not None:
        return cast(str, override)
    return session.system_prompt


def _effective_max_tool_rounds(overrides: dict[str, object]) -> int | None:
    """Validate the per-call `max_tool_rounds` override (FR-6.5).

    Per-call only — deliberately not merged from `TurnDefaults`/snapshot
    layers: the cap is a property of one call's budget, not of a session.
    `0` is meaningful (one model response, no tool execution permitted).

    Failure modes:
        ConfigError: the value is not a non-negative int (bool excluded).
    """
    value = overrides.get("max_tool_rounds")
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ConfigError(f"max_tool_rounds must be a non-negative int, got {value!r}")
    return value


def _effective_history_scope(overrides: dict[str, object]) -> HistoryScope | None:
    """Validate the per-call `history_scope` override (FR-9.3). Per-call
    only, like `max_tool_rounds`. Returns None when unset -- the effective
    default is per-backend and resolved in `execute()` once the backend's
    capabilities are known ("flat" on a mirror-rebuilding backend, "none"
    on a native-resume one).

    Failure modes:
        ConfigError: the value is not one of "none"/"flat"/"tree".
    """
    value = overrides.get("history_scope")
    if value is None:
        return None
    if value not in ("none", "flat", "tree"):
        raise ConfigError(f"history_scope must be one of 'none'/'flat'/'tree', got {value!r}")
    # mypy narrows `value` to the literal set via the membership check above.
    return value


def _effective_customizations(overrides: dict[str, object]) -> CustomizationDecision | None:
    """Validate the per-call `customizations` decision (06 §3). Per-call
    only and never stored (D4).

    Failure modes:
        ConfigError: the value is not a `CustomizationDecision`.
    """
    value = overrides.get("customizations")
    if value is None or isinstance(value, CustomizationDecision):
        return value
    raise ConfigError(f"customizations must be a CustomizationDecision, got {value!r}")


def _render_child_block(child_session_id: str, messages: list[StoredMessage]) -> str:
    """One descendant session's transcript as a single plain-text block
    (FR-9.3, scope "tree"): text kinds verbatim, tool activity as
    one-liners, `thinking` dropped (matching `_rebuild_messages`'
    always-drop rule for replayed context). Wrapping -- rather than raw
    interleave -- keeps the parent's role alternation and tool_use/
    tool_result pairing valid for the provider API (user decision,
    2026-09-03)."""
    lines = [f"[subagent {child_session_id} transcript]"]
    for message in messages:
        content = cast("dict[str, object]", message.content)
        if message.kind == "thinking":
            continue
        if message.kind == "text":
            text = content.get("text")
            if text:
                lines.append(f"{message.role}: {text}")
        elif message.kind == "tool_use":
            lines.append(
                f"assistant called tool {content.get('name')!r} "
                f"with {json.dumps(content.get('input', {}))}"
            )
        elif message.kind == "tool_result":
            flag = "error" if content.get("is_error") else "ok"
            lines.append(f"tool result ({flag}): {content.get('content', '')}")
        else:
            lines.append(f"{message.role} {message.kind}: {json.dumps(content)}")
    lines.append(f"[end subagent {child_session_id} transcript]")
    return "\n".join(lines)


def _fold_child_history(
    parent_session_id: str, rows: list[StoredMessage], before_seq: int
) -> list[StoredMessage]:
    """Shape a tree read (`history(include_children=True)`, ordered
    `(session_id, seq)`) into feedable context (FR-9.3): the parent's own
    messages in order (excluding this turn's prompt, `seq >= before_seq`),
    with each descendant session folded into ONE wrapped `kind="text"`
    block positioned after the last parent message at or before the
    descendant's first message timestamp -- i.e. after the parent turn
    during which it was spawned (user decision, 2026-09-03: coarse
    timestamp positioning now; exact spawn-point interleave waits on the
    `spawned_by_message_id` deferral). Timestamps are the store's own
    microsecond-ISO `created_at` strings, lexicographically ordered."""
    parent = [m for m in rows if m.session_id == parent_session_id and m.seq < before_seq]
    children: dict[str, list[StoredMessage]] = {}
    for message in rows:
        if message.session_id != parent_session_id:
            children.setdefault(message.session_id, []).append(message)
    blocks = [
        StoredMessage(
            role="user",
            kind="text",
            content={"text": _render_child_block(child_id, messages)},
            session_id=child_id,
            created_at=messages[0].created_at,
        )
        for child_id, messages in children.items()
    ]
    blocks.sort(key=lambda block: block.created_at)
    merged: list[StoredMessage] = []
    next_block = 0
    for message in parent:
        while next_block < len(blocks) and blocks[next_block].created_at < message.created_at:
            merged.append(blocks[next_block])
            next_block += 1
        merged.append(message)
    merged.extend(blocks[next_block:])
    return merged


def _effective_request_timeout(overrides: dict[str, object], default: float | None) -> float | None:
    """Validate the per-call `request_timeout_s` override (FR-6.6);
    falls back to `TurnDefaults.request_timeout_s`. `None` means the
    backend default (`_effective_limits`).

    Failure modes:
        ConfigError: the value is not a positive number (bool excluded).
    """
    return _effective_seconds(overrides, "request_timeout_s", default)


def _effective_seconds(
    overrides: dict[str, object], key: str, default: float | None
) -> float | None:
    """Validate one per-call limit override in seconds; absent (or None)
    falls back to `default`.

    Failure modes:
        ConfigError: the value is not a positive number (bool excluded).
    """
    value = overrides.get(key)
    if value is None:
        return default
    if type(value) not in (int, float) or cast(float, value) <= 0:
        raise ConfigError(f"{key} must be a positive number, got {value!r}")
    return float(cast(float, value))


# The hard cap of a backend that cannot report work (05 §3.2): today's
# FR-6.6 wall-clock deadline, kept unchanged for it.
_UNSUPERVISED_HARD_CAP_S = 600.0

# How long the turn waits for the interrupt a fired limit sent (05 §3.4:
# the 15 s grace for an engine interrupt). A limit often fires because the
# engine hangs, and its interrupt() can hang too; past the grace the turn
# ends anyway. The same grace decides whether an interrupt of a turn with
# an engine process was answered (`EngineWatch.interrupting`).
# Module-level so tests can shorten it.
_INTERRUPT_GRACE_S = 15.0

# How long the process report waits, at a turn end that kills nothing, for
# the engine's descendants to exit after the engine closed (an MCP server
# ends shortly after its engine); only paid while one is still alive. The
# terminal is held for this wait and for the adapter's engine close, which
# is bounded by the SDK (Claude's disconnect escalates to kill; Codex
# terminates, waits 2 s, then kills).
# Module-level so tests can shorten it.
_REPORT_SETTLE_S = 1.0


def _is_shim(proc: ProcInfo) -> bool:
    """The Tradewind stdio shim, which the process report excludes."""
    return f"-m {SHIM_MODULE}" in proc.command


async def _engine_report(
    watch: EngineWatch,
    ctx: TurnContext,
    *,
    backend: str,
    timed_out: bool,
    interrupted: bool,
) -> ItemCompleted | None:
    """End the engine watch and build the process report (05 §3.4).

    A fired limit, or an interrupt not answered within the grace, kills the
    recorded tree first. The report (one WARNING log entry, and the event
    returned here) is made on a fired limit, on an interrupt, or when a
    recorded process is still alive; otherwise None. A failure to list or
    end processes is logged and gives no report: it never fails the turn.
    """
    try:
        alive = await watch.finish(kill=timed_out, settle_s=_REPORT_SETTLE_S)
    except Exception:
        _logger.exception("process report failed", extra={"turn_id": ctx.turn_id})
        return None
    if not (alive or timed_out or interrupted):
        return None
    work, policy = ctx.work, ctx.policy
    timeout_reason = cast("dict[str, float | str] | None", ctx.timeout_reason)
    open_items = [*work.open_items(), *work.closed_after_done()] if work else []
    last_action = policy.last_action if policy else None
    log_report(
        turn_id=ctx.turn_id,
        session_id=ctx.session.session_id,
        backend=backend,
        timeout_reason=timeout_reason,
        open_items=open_items,
        alive=alive,
        last_action=last_action,
    )
    return report_event(
        turn_id=ctx.turn_id,
        session_id=ctx.session.session_id,
        backend=backend,
        timeout_reason=timeout_reason,
        open_items=open_items,
        alive=alive,
        last_action=last_action,
    )


async def _await_interrupt(interrupt_task: asyncio.Future[None], session_id: str) -> None:
    """Wait up to `_INTERRUPT_GRACE_S` for a fired limit's interrupt.

    Failure modes:
        Whatever `interrupt()` raised, re-raised here. Past the grace the
        task is cancelled, a WARNING is logged and this returns normally.
    """
    done, _ = await asyncio.wait({interrupt_task}, timeout=_INTERRUPT_GRACE_S)
    if not done:
        _logger.warning(
            "interrupt after a fired limit did not finish within the grace; turn ends anyway",
            extra={"session_id": session_id, "grace_s": _INTERRUPT_GRACE_S},
        )
        interrupt_task.cancel()
        return
    interrupt_task.result()


def _effective_limits(
    model_silence_s: float,
    work_silence_s: float,
    request_timeout_s: float | None,
    *,
    supports_work_supervisor: bool,
) -> Limits:
    """The turn's supervisor limits: `request_timeout_s=None` is the
    backend default hard cap -- none with the work supervisor, 600 s
    without it."""
    hard_cap_s = request_timeout_s
    if hard_cap_s is None and not supports_work_supervisor:
        hard_cap_s = _UNSUPERVISED_HARD_CAP_S
    return Limits(
        model_silence_s=model_silence_s, work_silence_s=work_silence_s, hard_cap_s=hard_cap_s
    )


def _effective_output_schema(
    snapshot: dict[str, object], overrides: dict[str, object]
) -> dict[str, object] | None:
    override = overrides.get("output_schema")
    if override is not None:
        return cast("dict[str, object]", override)
    return cast("dict[str, object] | None", snapshot.get("output_schema"))


# --- R-1 system-prompt emulation (ARCHITECTURE §3.1: "performed above the
# port by the Turn Runner / client, driven by the flags") -----------------

# Namespaced, never `AGENTS.md` or any other existing file (R-1) -- the one
# path this emulation is ever allowed to write.
_CURSOR_RULES_RELATIVE_PATH = Path(".cursor", "rules", "tradewind-session.mdc")


def _rules_file_content(system_prompt: str) -> str:
    header = (
        "<!-- tradewind: generated system-prompt emulation (ARCHITECTURE §3.1 R-1). "
        "Safe to delete; rewritten idempotently at the start of every turn on a "
        "backend with no native system prompt. -->\n"
    )
    return header + system_prompt + "\n"


def _write_rules_file(cwd: str, system_prompt: str) -> bool:
    """Best-effort write of `.cursor/rules/tradewind-session.mdc` under
    `cwd` (R-1). Returns whether the write succeeded -- an `OSError`
    (unwritable/missing/non-directory `cwd`, ...) is caught here and treated
    as "not writable", the trigger for `_emulate_system_prompt`'s
    first-message-folding fallback, rather than failing the turn.

    Written idempotently on every turn (overwriting whatever was there) and
    never removed by this function: cleanup on session archive isn't wired
    (controller ruling, task-15) -- a documented follow-up, not a silent gap.
    """
    try:
        rules_path = Path(cwd) / _CURSOR_RULES_RELATIVE_PATH
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text(_rules_file_content(system_prompt), encoding="utf-8")
    except OSError:
        return False
    return True


def _fold_system_prompt(system_prompt: str, prompt: str) -> str:
    return f"[Instructions]\n{system_prompt}\n[Task]\n{prompt}"


def _emulate_system_prompt(
    backend: Backend,
    session_row: SessionRow,
    system_prompt: str | None,
    prompt: str,
    *,
    is_first_turn: bool,
) -> str:
    """R-1: a backend whose `capabilities().supports_system_prompt` is False
    never silently drops a caller's `system_prompt` -- this emulates it
    above the port instead, driven by the flag (any such backend, not just
    Cursor, though Cursor is the only one today).

    Preferred: (re)write the rules file into `session_row.cwd` -- idempotent
    overwrite on EVERY turn, regardless of `is_first_turn` -- and return
    `prompt` unchanged: the backend's own request reads the caller's
    workspace files fresh each turn, so there is nothing to duplicate by
    rewriting it repeatedly.

    Fallback (no `cwd`, or the write failed): fold `system_prompt` into the
    returned prompt text (`[Instructions]\\n...\\n[Task]\\n...`) -- but ONLY
    when `is_first_turn` is True (controller ruling, task-15 fix round 1).
    A backend without a native system prompt can still keep its OWN native
    conversation history across turns (e.g. Cursor's `Agent.resume()`); the
    fold on turn one is what plants the instructions in that native
    history, and they stay there on their own from then on -- folding again
    on every later turn would re-inject them into the backend's own context
    on every single turn, duplicating them turn after turn. (This is
    independent of, and does not fix on its own, `TurnRunner.execute`'s own
    obligation to persist the CALLER's original prompt, not this fold, into
    the mirror -- see its own comment for that half.) A turn after the
    first returns `prompt` unchanged even if the rules-file write is still
    failing: the caller gets no repeated emulation attempt past turn one on
    this path, an accepted limitation of the "first turn only" rule as
    specified.

    A backend that natively supports a system prompt, or a turn with no
    `system_prompt` at all, returns `prompt` verbatim -- nothing to emulate.
    """
    if system_prompt is None or backend.capabilities().supports_system_prompt:
        return prompt
    if session_row.cwd is not None and _write_rules_file(session_row.cwd, system_prompt):
        return prompt
    if not is_first_turn:
        return prompt
    return _fold_system_prompt(system_prompt, prompt)


def _stored_governance(snapshot: dict[str, object]) -> tuple[str | None, list[Rule]]:
    """The session's `permission_mode` and caller `policy_rules`, read from
    its stored options snapshot (`SessionOptions.snapshot()`)."""
    mode = cast("str | None", snapshot.get("permission_mode"))
    rules = cast("list[dict[str, object]]", snapshot.get("policy_rules") or [])
    return mode, [Rule.from_dict(rule) for rule in rules]


def _check_governance_support(
    backend: Backend, permission_mode: str | None, policy_rules: list[Rule]
) -> None:
    """Refuse, before `prepare_turn` and `TurnStarted`, a policy setting the
    backend's flags deny (05 §2.5, §2.7). Adapters keep their own checks as
    defence in depth.

    Failure modes:
        Unsupported: `permission_mode="engine_auto"` without
            `supports_engine_auto`; or `permission_mode` or `policy_rules`
            set without `supports_action_policy`.
    """
    caps = backend.capabilities()
    if not caps.supports_action_policy and (permission_mode is not None or policy_rules):
        raise Unsupported(
            f"policy_rules and permission_mode are not supported on backend {backend.name!r}: "
            "it cannot put tool calls through the policy gate"
        )
    if permission_mode == "engine_auto" and not caps.supports_engine_auto:
        raise Unsupported(
            f'permission_mode="engine_auto" is not supported on backend {backend.name!r}'
        )


def _check_web_support(backend: Backend, web: WebAccess | None) -> None:
    """Refuse, before `prepare_turn` and `TurnStarted`, a web kind the
    backend does not offer, or only observes when the caller has not
    accepted that (07 §2, §3).

    Failure modes:
        Unsupported: a web setting without `supports_action_policy`; a kind
            the setting turns on whose mode is `None`; or one whose mode is
            `"observed"` while `web.observed` is False.
    """
    if web is None:
        return
    caps = backend.capabilities()
    if not caps.supports_action_policy:
        raise Unsupported(
            f"web access is not offered on backend {backend.name!r}: "
            "it cannot put tool calls through the policy gate"
        )
    for on, mode, label in (
        (web.search, caps.web_search, "web search"),
        (web.fetch, caps.fetch_url, "web fetch"),
    ):
        if not on:
            continue
        if mode is None:
            raise Unsupported(f"{label} is not offered on backend {backend.name!r}")
        if mode == "observed" and not web.observed:
            raise Unsupported(
                f"{label} is only observed on backend {backend.name!r}; "
                "set WebAccess(observed=True) to accept it"
            )


def _check_builtin_support(
    backend: Backend,
    builtin: BuiltinTools | None,
    row_cwd: str | None,
    snapshot_cwd: str | None,
) -> None:
    """Refuse, before `prepare_turn` and `TurnStarted`, built-in tools on a
    backend that does not offer them, or without a usable workspace.

    The engine works in the session row's `cwd`, which `resume(options=...)`
    does not rewrite, so the row's `cwd` is checked, and it must equal the
    snapshot's (the gate's workspace).

    Failure modes:
        Unsupported: a setting without `supports_builtin_tools`.
        ConfigError: a setting without a `cwd`, with a relative `cwd` (every
            path check would resolve against the process's), or with a
            snapshot `cwd` that differs from the row's.
    """
    if builtin is None:
        return
    if not backend.capabilities().supports_builtin_tools:
        raise Unsupported(f"built-in tools are not offered on backend {backend.name!r}")
    if row_cwd is None:
        raise ConfigError("built-in tools need a cwd: set SessionOptions.cwd")
    if snapshot_cwd != row_cwd:
        raise ConfigError(
            f"the cwd of a session cannot change: the session has {row_cwd!r}, "
            f"the options have {snapshot_cwd!r}"
        )
    if not os.path.isabs(row_cwd):
        raise ConfigError(f"built-in tools: the session cwd must be absolute, got {row_cwd!r}")


class TurnRunner:
    """Orchestrates one turn per `execute()` call (see module docstring)."""

    def __init__(
        self,
        store: SessionStorePort,
        config: TradewindConfig,
        resolve_backend: Callable[[str, Profile], Backend],
    ) -> None:
        self._store = store
        self._config = config
        self._resolve_backend = resolve_backend
        self._resume_planner = ResumePlanner()
        # session_id -> a stop() call is pending/in-flight for its current
        # turn; consulted only when a turn's event stream ends without a
        # terminal event, to tell an expected interrupt apart from an
        # unexpected early end (see `execute()`).
        self._interrupt_requested: set[str] = set()
        # Session ids with an in-flight turn OR manual compaction in THIS
        # process (FR-5.8 B3 single-flight): the store's `begin_turn`
        # covers turn-vs-turn; this set additionally keeps a manual
        # `compact()` and a turn from interleaving mirror writes. Same
        # single-process assumption as the store's own seq serialization.
        self._busy: set[str] = set()
        # session_id -> its in-flight turn's engine watch (05 §3.4), so
        # `request_stop` records the engine's tree before it interrupts.
        self._watches: dict[str, EngineWatch] = {}

    async def request_stop(self, session_id: str, backend: Backend) -> None:
        """`Session.stop()`'s implementation: record that this session's
        in-flight turn (if any) is being interrupted on purpose, then ask
        the backend to cancel it. A no-op at the backend level when no turn
        is in flight (`Backend.interrupt` contract)."""
        self._interrupt_requested.add(session_id)
        watch = self._watches.get(session_id)
        if watch is not None:
            # 05 §3.4: the tree before the interrupt, and the grace after it.
            await watch.interrupting(_INTERRUPT_GRACE_S)
        await backend.interrupt(session_id)

    def _tap(self, event: Event, turn_id: str, turn_trace: TurnTrace) -> None:
        turn_trace.observe(event)
        on_event = self._config.on_event
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception:
            # The tap is observability only and must never break the turn
            # (task-9 ruling: "swallowed -- log-and-continue").
            _logger.exception("on_event tap raised", extra={"turn_id": turn_id})

    async def execute(
        self,
        session_id: str,
        options: SessionOptions,
        prompt: str,
        overrides: dict[str, object],
    ) -> AsyncIterator[Event]:
        """Run one turn on `session_id` and yield its normalized events.

        `options` carries the live objects a snapshot cannot (tools,
        `mcp_servers`, `permission_broker` -- I-2); everything else
        (profile, tier, system_prompt, output_schema) is read back from the
        persisted session row/snapshot so this works identically whether
        `options` came from a fresh `create()`/`resume(options=...)` or is
        the empty default of a bare `resume(session_id)`.

        Failure modes:
            SessionNotFound: `session_id` does not exist.
            ConfigError: the session's profile is no longer registered, the
                effective tier is not one of its models, or a
                `max_tool_rounds` override is not a non-negative int.
                It is also raised, with no turn opened, when workspace
                customizations are found and the `customizations` decision
                is missing, stale or `stop` (06 §3); and, with the turn
                failed before `run()`, when a `delete` cannot complete.
            TurnInProgress: `session_id` already has an in-flight turn
                (raised by `store.begin_turn`, propagates untouched -- I-5).
        """
        session_row = await anyio.to_thread.run_sync(self._store.get_session, session_id)
        if session_row is None:
            raise SessionNotFound(session_id)

        profile = _resolve_profile(self._config, session_row.profile)
        snapshot = cast("dict[str, object]", session_row.options_snapshot)
        tier = _effective_tier(profile, snapshot, overrides, self._config.defaults.tier)
        model_spec = profile.models[tier]
        # Validated here, with tier -- before `begin_turn` opens a turn a
        # bad value would only fail.
        max_tool_rounds = _effective_max_tool_rounds(overrides)
        history_scope_override = _effective_history_scope(overrides)
        request_timeout_s = _effective_request_timeout(
            overrides, self._config.defaults.request_timeout_s
        )
        model_silence_s = cast(
            float,
            _effective_seconds(
                overrides, "model_silence_timeout_s", self._config.defaults.model_silence_timeout_s
            ),
        )
        work_silence_s = cast(
            float,
            _effective_seconds(
                overrides, "work_silence_timeout_s", self._config.defaults.work_silence_timeout_s
            ),
        )
        customizations = _effective_customizations(overrides)
        backend = self._resolve_backend(session_row.profile, profile)
        # 06 §3: the workspace check runs once, here -- before `begin_turn`,
        # the native reconcile and anything that spawns an engine -- so a
        # refusal raises with no turn row and no mirrored prompt. The scan
        # is kept: a `delete` removes exactly these files before `run()`.
        customization_scan = await anyio.to_thread.run_sync(scan_session, session_row, backend)
        customization_outcome = resolve(customization_scan, customizations)
        if customization_outcome.delete:
            # A missing or misplaced backup folder is a static config error:
            # refused here, with no turn row (`apply_delete` checks again).
            check_backup_dir(customization_scan, self._config.customization_backup_dir)

        turn_id = str(uuid.uuid4())
        self._interrupt_requested.discard(session_id)
        if session_id in self._busy:
            # A manual compaction (or an in-process turn the store hasn't
            # rejected yet) holds the session (FR-5.8 B3 / I-5).
            raise TurnInProgress(f"session {session_id!r} is busy (turn or compaction in flight)")
        effective_system_prompt = _effective_system_prompt(session_row, overrides)
        await anyio.to_thread.run_sync(self._store.begin_turn, session_id, turn_id, None)
        self._busy.add(session_id)
        started = time.monotonic()
        turn_trace = TurnTrace(
            session_id=session_id,
            turn_id=turn_id,
            backend=backend.name,
            model=model_spec,
            trace_text=self._config.trace_text,
        )
        # At the start, so a turn that fails early has its input too.
        turn_trace.input(effective_system_prompt, prompt)

        terminal_status: TurnStatus | None = None
        end_reason: EndReason | None = None
        final_text: str | None = None
        structured_output: dict[str, object] | None = None
        supervisor_task: asyncio.Task[None] | None = None
        # The interrupt a fired limit sent: kept so the turn awaits it (and
        # its error surfaces here) even when the supervisor was cancelled
        # while the interrupt was still running.
        interrupt_task: asyncio.Future[None] | None = None
        # One gate per turn; events it emits (and the supervisor's timeout
        # notice) are buffered here and drained into the store and stream
        # by the event loop below.
        gate_events: list[Event] = []
        # 05 §3.4: the engine process of a backend that reports one
        # (`ctx.engine_started`); untracked otherwise, and then nothing
        # below changes the turn's events.
        watch = EngineWatch(exclude=_is_shim)
        report_ctx: TurnContext | None = None
        # A terminal held back until the engine is closed and its process
        # report is out (the report precedes the terminal).
        held_terminal: Event | None = None
        # 06 §3: the `delete`/`proceed` notice, emitted right after the
        # backend's first `TurnStarted` (or before the terminal if none).
        pending_notice: ItemCompleted | None = None

        async def drain_gate_events() -> list[Event]:
            """Persist and tap the buffered gate and timeout notices; the
            caller yields them."""
            drained, gate_events[:] = list(gate_events), []
            for gate_event in drained:
                if isinstance(gate_event, ItemCompleted):
                    await anyio.to_thread.run_sync(
                        self._store.append_message, session_id, turn_id, gate_event.message
                    )
                self._tap(gate_event, turn_id, turn_trace)
            return drained

        timed_out = [False]
        usage: dict[str, object] | None = None
        cost_usd: float | None = None
        # The running total of a backend that reports one (Claude): saved in
        # `native_meta` after the turn, so the next turn can take the difference.
        cost_total: float | None = None
        # `take_native_session_id` pops, so it runs once for a turn. The meta
        # the total is merged into is set once the row holds the native id
        # of this turn (after the re-home, when there is one).
        native_id_taken = False
        meta_base: dict[str, object] | None = None
        error: str | None = None

        # Everything from here on runs with an open turn in the store, so
        # it is all inside try/finally: any failure, not just the turn
        # itself, still finalizes the turn as `failed` rather than leaving
        # it `in_progress` until the next `sweep_stale_turns` (session
        # open). The backend is resolved above, for the workspace check.
        try:
            # 06 §5: read on each turn (no cache) and logged at turn start,
            # so a failed turn has it too; set on the turn's `TurnResult`.
            engine_version = backend.engine_version()
            if engine_version is not None:
                _logger.info(
                    "engine version",
                    extra={
                        "turn_id": turn_id,
                        "session_id": session_id,
                        "backend": backend.name,
                        "engine_version": engine_version,
                    },
                )
            # 05 §2: the stored snapshot is the source of truth for the
            # session's policy, mode and the gate's workspace (`cwd`) (a
            # bare `resume()` passes empty live options;
            # `resume(options=...)` rewrites the snapshot), as it is for
            # the adapters that read it.
            permission_mode, policy_rules = _stored_governance(snapshot)
            _check_governance_support(backend, permission_mode, policy_rules)
            web = web_from_snapshot(snapshot)
            _check_web_support(backend, web)
            builtin = builtin_from_snapshot(snapshot)
            _check_builtin_support(
                backend, builtin, session_row.cwd, cast("str | None", snapshot.get("cwd"))
            )
            if (
                web is not None
                and web.fetch
                and any(t.name == FETCH_TOOL_NAME for t in options.tools)
            ):
                raise ConfigError(
                    f"a caller tool is named {FETCH_TOOL_NAME!r}, which web fetch serves; "
                    "rename the tool or turn web fetch off"
                )
            # FR-6.1 resume routing (Phase 4, closes P-7): probe only where
            # it is real and cheap (claude's local-jsonl existence check;
            # other backends return truthy-id probes), then let the planner
            # route. "replay" with a recorded native id means that id is
            # UNUSABLE (cross-backend continuation, or the probe found the
            # native store gone): suppress it on the row this turn sees, so
            # reconcile skips and the adapter starts fresh -- injecting the
            # rendered mirror preamble on native backends.
            probe_ok: bool | None = None
            if (
                session_row.native_session_id is not None
                and session_row.backend == backend.name
                and backend.capabilities().supports_native_resume
            ):
                probe_ok = await backend.probe_native(session_row)
            resume_plan = self._resume_planner.plan(
                session_row, backend_name=backend.name, probe_ok=probe_ok
            )
            forced_replay = resume_plan == "replay" and session_row.native_session_id is not None
            if forced_replay:
                session_row = replace(session_row, native_session_id=None)
            # FR-9.3 scope resolution. A native-resume backend's engine
            # replays its own history -- tradewind feeds it no mirror
            # context -- so the honest default there is "none", while a
            # mirror-rebuilding backend (langchain) defaults to "flat". An
            # EXPLICIT "flat"/"tree" on a native-resume backend cannot
            # reach the model and raises rather than silently dropping
            # (FR-1.2); an explicit "none" is accepted anywhere -- on a
            # native-resume backend it merely states what already happens.
            feeds_mirror_context = not backend.capabilities().supports_native_resume
            if (
                history_scope_override is not None
                and history_scope_override != "none"
                and not feeds_mirror_context
            ):
                raise Unsupported(
                    f"history_scope={history_scope_override!r} cannot be honored on backend "
                    f"{backend.name!r}: it resumes natively and tradewind feeds it no mirror "
                    "context"
                )
            history_scope: HistoryScope = (
                history_scope_override
                if history_scope_override is not None
                else ("flat" if feeds_mirror_context else "none")
            )
            # FR-5.8 trigger upgrade: provider-reported usage for the
            # compaction trigger -- fetched ONLY for mirror-rebuilding
            # backends, so native-resume turns still cost zero extra reads.
            last_turn_usage: dict[str, int] | None = None
            last_turn_id: str | None = None
            if feeds_mirror_context:
                turn_rows = await anyio.to_thread.run_sync(self._store.turn_usages, session_id)
                # THIS turn's own row is already open (begin_turn ran above)
                # with empty usage -- only finished turns carry reported
                # numbers, so in-progress rows are skipped.
                finished = [row for row in turn_rows if row.status != "in_progress"]
                if finished:
                    last_turn_usage = finished[-1].usage
                    last_turn_id = finished[-1].turn_id
            if (
                session_row.native_session_id is not None
                and backend.capabilities().supports_transcript_read
            ):
                # Reconcile before this turn's history is loaded (below) so
                # a human's out-of-band native activity (vendor CLI, DR-3)
                # is already part of the mirror this turn's context rebuilds
                # from (ARCHITECTURE §5.2).
                await self._resume_planner.reconcile(session_row, backend, self._store)
            broker = (
                options.permission_broker or self._config.permission_broker or _AllowAllBroker()
            )
            # `socket_dir` (task-12 brief, deferred wiring -- task-14 makes it
            # live): `ToolHostConfig.socket_dir` threads through to
            # `ToolHost.serve_socket()`'s socket location.
            #
            # `broker` is passed to `ToolHost` itself only for backends whose
            # tools are reachable *without* going through this backend's own
            # broker-consulting code first (currently: `codex`, whose tools
            # are called by an out-of-process engine over
            # `serve_socket()`'s unix socket -- see `ToolHost.__init__`'s
            # docstring). Claude/Langchain already gate every call before it
            # ever reaches `ToolHost.call()`, so passing the same broker in
            # for them too would consult it twice per tool call -- harmless
            # for a stateless allow/deny broker, but wrong for "ask"
            # semantics (blocks on a human; must not be asked twice).
            output_schema = _effective_output_schema(snapshot, overrides)
            # 05 §6: engines with no output-schema support get the result
            # tool instead; `$turn.result_tool` names it on such a turn.
            uses_result_tool = backend.uses_result_tool and output_schema is not None
            gate = PolicyGate(
                broker=broker,
                floor=[*floor_tradewind(web), *backend.floor_rules()],
                caller=policy_rules,
                defaults=backend.default_rules(),
                turn=TurnVars(
                    mode="engine_auto" if permission_mode == "engine_auto" else "broker",
                    engine_mode=None,
                    shim_server=None,
                    workspace=cast("str | None", snapshot.get("cwd")),
                    result_tool=RESULT_TOOL_NAME if uses_result_tool else None,
                ),
                has_broker=not getattr(broker, "is_default_allow_all", False),
                emit=gate_events.append,
                backend=backend.name,
            )
            supervisor = WorkSupervisor(
                _effective_limits(
                    model_silence_s,
                    work_silence_s,
                    request_timeout_s,
                    supports_work_supervisor=backend.capabilities().supports_work_supervisor,
                ),
                reports_work=backend.capabilities().supports_work_supervisor,
            )
            # Broker questions pause every limit (05 §3.2).
            gate.on_approval_change = supervisor.approvals_changed
            tool_host_broker = gate.as_broker() if backend.name == "codex" else None
            async with ToolHost(
                [*options.tools, fetch_tool()] if web is not None and web.fetch else options.tools,
                options.mcp_servers,
                self._resolve_ref,
                socket_dir=self._config.tool_host.socket_dir,
                broker=tool_host_broker,
                result_schema=output_schema if uses_result_tool else None,
                trace=turn_trace,
            ) as tool_host:
                turn_trace.caller_tools = tool_host.serves
                # The prompt is this turn's own input, not something a
                # backend "completes" as an `ItemCompleted` event, so
                # nothing else mirrors it -- the runner writes it directly,
                # FIRST: its assigned `seq` anchors everything that used to
                # need an eager history read (the read this replaced was
                # paid on EVERY turn of EVERY backend, though only a
                # mirror-rebuilding backend ever consumed it -- FR-9.3
                # laziness). Always the CALLER's original `prompt`, never
                # `backend_prompt` (below): the mirror records what the
                # caller actually said, not tradewind's own request-shaping.
                prompt_content: dict[str, object] = {"text": prompt}
                prompt_seq = await anyio.to_thread.run_sync(
                    self._store.append_message,
                    session_id,
                    turn_id,
                    NormalizedMessage(role="user", kind="text", content=prompt_content),
                )
                # R-1 emulation (ARCHITECTURE §3.1). (1) The fold-fallback
                # path needs to know whether this is genuinely the
                # session's first turn (controller ruling in `_emulate_
                # system_prompt`'s own docstring) -- `seq` is the session-
                # wide message counter, so the prompt landing at seq 1 IS
                # that fact, with no history read. (2) `backend_prompt`
                # (the possibly-emulated text) is deliberately kept
                # SEPARATE from `prompt` (the caller's own, untouched
                # text): `backend_prompt` is what reaches `ctx`/the
                # backend, `prompt` is what was persisted above. Folding
                # `prompt` itself (the earlier, buggy shape -- fix round 1)
                # both re-applied the fold on every turn AND wrote the
                # `[Instructions]\n...\n[Task]\n...` wrapper into the
                # mirror as if the caller had typed it.
                backend_prompt = _emulate_system_prompt(
                    backend,
                    session_row,
                    effective_system_prompt,
                    prompt,
                    is_first_turn=prompt_seq == 1,
                )

                # Lazy by design (FR-9.3): the store is not read until a
                # backend actually awaits this -- native-resume backends
                # never do, so their turns cost no history query. The
                # `seq < prompt_seq` bound excludes this turn's own prompt
                # (the backend appends `ctx.prompt` itself when building
                # its request), replacing the old read-before-append
                # ordering guarantee.
                async def load_history() -> list[StoredMessage]:
                    if history_scope == "none":
                        return []
                    if history_scope == "flat":
                        rows = await anyio.to_thread.run_sync(
                            lambda: self._store.history(
                                session_id, include_children=False, include_raw=False
                            )
                        )
                        return [m for m in rows if m.seq < prompt_seq]
                    tree_rows = await anyio.to_thread.run_sync(
                        lambda: self._store.history(
                            session_id, include_children=True, include_raw=False
                        )
                    )
                    return _fold_child_history(session_id, tree_rows, prompt_seq)

                async def load_replay_history() -> list[StoredMessage]:
                    rows = await anyio.to_thread.run_sync(
                        lambda: self._store.history(
                            session_id, include_children=False, include_raw=False
                        )
                    )
                    return [m for m in rows if m.seq < prompt_seq]

                ctx = TurnContext(
                    session=session_row,
                    turn_id=turn_id,
                    prompt=backend_prompt,
                    model_spec=model_spec,
                    system_prompt=effective_system_prompt,
                    output_schema=output_schema,
                    tools=tool_host,
                    broker=broker,
                    on_preflight=options.on_preflight,
                    load_history=load_history,
                    load_replay_history=load_replay_history,
                    force_replay=forced_replay,
                    compaction=self._config.defaults.compaction,
                    retry=self._config.defaults.retry,
                    last_turn_usage=last_turn_usage,
                    last_turn_id=last_turn_id,
                    max_tool_rounds=max_tool_rounds,
                    policy=gate,
                    work=supervisor,
                    engine_started=watch.started,
                    engine_closing=watch.snapshot,
                    web=web,
                    builtin=builtin,
                )
                self._watches[session_id] = watch
                report_ctx = ctx

                # 05 §4: `prepare_turn` runs before the supervisor starts
                # (its time is not counted by any limit) and before `run()`.
                # A stop requested before or during it ends the turn without
                # `run()`: the synthesized terminal below records it as
                # interrupted, with no `TurnStarted`. A `ConfigError` from it
                # (a preflight `Stop`) fails the turn and propagates.
                stopped_before_run = session_id in self._interrupt_requested
                if not stopped_before_run:
                    await backend.prepare_turn(ctx)
                    stopped_before_run = session_id in self._interrupt_requested
                if not stopped_before_run:
                    # 06 §3: a `delete` happens just before `run()`; a
                    # failure fails the turn, like a `prepare_turn`
                    # `ConfigError`, and nothing reaches the engine. The
                    # notice is stored at once, so the mirror has it even
                    # when no `TurnStarted` follows (a backend that fails
                    # first, a consumer that stops reading); it is yielded
                    # after `TurnStarted`, or before the terminal when no
                    # `TurnStarted` comes. A stop during the delete still
                    # ends the turn without `run()`.
                    if customization_outcome.delete:
                        backup, deleted = await anyio.to_thread.run_sync(
                            lambda: apply_delete(
                                customization_scan,
                                backup_dir=self._config.customization_backup_dir,
                                turn_id=turn_id,
                                now=datetime.now(UTC),
                            )
                        )
                        deleted_text = ", ".join(str(p) for p in deleted) or "none"
                        notice_text: str | None = (
                            f"workspace customizations deleted: {deleted_text}; backup at {backup}"
                        )
                    else:
                        notice_text = customization_outcome.notice
                    if notice_text is not None:
                        _logger.warning(
                            "%s",
                            notice_text,
                            extra={"turn_id": turn_id, "session_id": session_id},
                        )
                        pending_notice = ItemCompleted(
                            message=customization_notice(text=notice_text)
                        )
                        await anyio.to_thread.run_sync(
                            self._store.append_message,
                            session_id,
                            turn_id,
                            pending_notice.message,
                        )
                    stopped_before_run = session_id in self._interrupt_requested
                if not stopped_before_run:
                    # FR-6.6 work supervisor (05 §3): a TASK (deliberately not
                    # a cancel scope across this generator's yields -- the
                    # 0.5.0 pitfall class) that, when a limit fires, records
                    # why, queues one timeout notice (drained before the next
                    # event, so before any terminal) and interrupts the
                    # backend; if the stream then ends without a terminal
                    # event, the synthesized terminal below reads `timed_out`.
                    async def on_fire(limit: str, value: float, elapsed: float) -> None:
                        ctx.timeout_reason = {"limit": limit, "value": value, "elapsed": elapsed}
                        timed_out[0] = True
                        gate_events.append(
                            ItemCompleted(
                                message=timeout_notice(limit=limit, value=value, elapsed=elapsed)
                            )
                        )
                        # 05 §3.4: the engine's tree before the interrupt.
                        await watch.interrupting(_INTERRUPT_GRACE_S)
                        # Shielded: the backend may answer with its terminal
                        # while this call is in flight, and the runner then
                        # cancels this task; the interrupt itself must finish,
                        # so `stop_supervisor` awaits it.
                        nonlocal interrupt_task
                        interrupt_task = asyncio.ensure_future(backend.interrupt(session_id))
                        await asyncio.shield(interrupt_task)

                    supervisor_task = asyncio.get_running_loop().create_task(
                        supervisor.run(on_fire)
                    )

                    async def stop_supervisor() -> None:
                        """Cancel the supervisor, then wait for an interrupt it
                        sent; that interrupt's error is raised here."""
                        supervisor_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await supervisor_task
                        if interrupt_task is not None:
                            await _await_interrupt(interrupt_task, session_id)

                    # `aclosing` (not a bare `async for`) so that if THIS
                    # generator (`execute()`) is itself abandoned/aclosed mid-turn
                    # (a consumer `break`s out of `session.stream()` without
                    # calling `stop()`), the backend's own generator is closed
                    # deterministically right here -- rather than left to
                    # whenever the garbage collector happens to finalize it -- so
                    # a backend blocked on e.g. a network call unwinds its
                    # `finally`s (cancel scopes, connections) immediately.
                    # `Backend.run()`'s port signature is the broader
                    # `AsyncIterator[Event]` (ports.py, task-8 brief, not
                    # touched here), but every concrete implementation is an
                    # `async def ... yield ...` generator (an `AsyncGenerator`,
                    # which is what `aclosing` needs -- an `aclose()` method);
                    # the cast reflects that real contract without widening the
                    # port's own.
                    backend_run = cast("AsyncGenerator[Event]", backend.run(ctx))
                    async with aclosing(backend_run) as backend_events:
                        async for event in backend_events:
                            if isinstance(event, TurnCompleted):
                                event = replace(
                                    event,
                                    result=replace(event.result, engine_version=engine_version),
                                )
                                if (
                                    backend.capabilities().reports_running_cost
                                    and event.result.cost_usd is not None
                                ):
                                    cost_total = event.result.cost_usd
                                    # A replay has no earlier total (new native session).
                                    last_meta = None if forced_replay else session_row.native_meta
                                    event = replace(
                                        event,
                                        result=replace(
                                            event.result,
                                            cost_usd=turn_cost(cost_total, last_meta),
                                        ),
                                    )
                            # Gate notices raised since the last event come first.
                            for gate_event in await drain_gate_events():
                                yield gate_event
                            if (
                                isinstance(event, TurnCompleted | TurnFailed)
                                and pending_notice is not None
                            ):
                                # 06 §3: no `TurnStarted` came; the stored
                                # notice still reaches the stream, once,
                                # before the terminal.
                                notice, pending_notice = pending_notice, None
                                self._tap(notice, turn_id, turn_trace)
                                yield notice
                            if isinstance(event, ItemCompleted):
                                await anyio.to_thread.run_sync(
                                    self._store.append_message, session_id, turn_id, event.message
                                )
                            if isinstance(event, TurnCompleted):
                                terminal_status = event.result.status
                                end_reason = event.result.end_reason
                                final_text = event.result.final_text
                                structured_output = event.result.structured_output
                                usage = cast("dict[str, object]", event.result.usage)
                                cost_usd = event.result.cost_usd
                            elif isinstance(event, TurnFailed):
                                terminal_status = "failed"
                                error = event.error
                            if isinstance(event, TurnCompleted | TurnFailed):
                                # The turn is over: no limit may fire while the
                                # terminal is consumed or the backend cleans up.
                                # A notice from a limit that fired just before
                                # still precedes the terminal.
                                await stop_supervisor()
                                for gate_event in await drain_gate_events():
                                    yield gate_event
                                if watch.tracked:
                                    # 05 §3.4: the adapter closes its engine
                                    # after its terminal; the report, which
                                    # comes first, is made once it has. The
                                    # hold relies on the SDK close being
                                    # bounded (Claude's disconnect escalates
                                    # to kill; Codex terminates, waits 2 s,
                                    # then kills).
                                    held_terminal = event
                                    continue
                            self._tap(event, turn_id, turn_trace)
                            yield event
                            if isinstance(event, TurnStarted) and pending_notice is not None:
                                # Stored when it was made (above); tapped
                                # here, in stream order.
                                notice, pending_notice = pending_notice, None
                                self._tap(notice, turn_id, turn_trace)
                                yield notice

                    await stop_supervisor()
                    # A stop from here on finds no watch (05 §3.4: what the
                    # report names as alive is never killed afterwards).
                    if self._watches.get(session_id) is watch:
                        self._watches.pop(session_id, None)
                    if watch.tracked:
                        report = await _engine_report(
                            watch,
                            ctx,
                            backend=backend.name,
                            timed_out=timed_out[0],
                            interrupted=session_id in self._interrupt_requested,
                        )
                        if report is not None:
                            gate_events.append(report)
                        for gate_event in await drain_gate_events():
                            yield gate_event
                    if held_terminal is not None:
                        self._tap(held_terminal, turn_id, turn_trace)
                        yield held_terminal

                if terminal_status is None:
                    # A notice raised after the last backend event must
                    # precede the synthesized terminal, which stays last.
                    for gate_event in await drain_gate_events():
                        yield gate_event
                    if pending_notice is not None:
                        # 06 §3: no `TurnStarted` came (a stop during the
                        # delete, or a backend that ended without one).
                        notice, pending_notice = pending_notice, None
                        self._tap(notice, turn_id, turn_trace)
                        yield notice
                    # The backend's iterator ended with neither TurnCompleted
                    # nor TurnFailed -- per `Backend.run`'s contract, this
                    # happens on a mid-turn interrupt: the caller's stop(),
                    # or a fired FR-6.6 supervisor limit -- or `run()` was
                    # never called (a stop around `prepare_turn`, 05 §4).
                    interrupted = timed_out[0] or session_id in self._interrupt_requested
                    terminal_status = "interrupted" if interrupted else "failed"
                    error = None if interrupted else "turn ended without emitting a terminal event"
                    synthesized: Event = (
                        TurnCompleted(
                            result=TurnResult(
                                turn_id=turn_id,
                                status="interrupted",
                                end_reason="timeout" if timed_out[0] else "interrupted",
                                final_text=None,
                                usage={},
                                cost_usd=None,
                                engine_version=engine_version,
                            )
                        )
                        if interrupted
                        else TurnFailed(turn_id=turn_id, error=cast(str, error))
                    )
                    self._tap(synthesized, turn_id, turn_trace)
                    yield synthesized

                # Native-id rehome (task-11 brief; scoped per-session, fix
                # round 1 post-review): a backend that exposes
                # `take_native_session_id` (claude; not part of the
                # `Backend` ABC -- `getattr` default handles every backend
                # that doesn't) records, per tradewind session_id, the
                # native id its own SDK actually used for this turn as soon
                # as it has one, regardless of how the turn ended
                # (completed/failed/interrupted -- see
                # `ClaudeBackend._drive_client`'s `ResultMessage` handling).
                # `take_native_session_id` POPS that entry -- a backend
                # instance is cached and reused across every session on its
                # profile (`Tradewind._resolve_backend`), so a value must
                # never be read by more than the one turn that produced it
                # (fix round 1: a shared, un-scoped attribute let one
                # session's native id rehome a DIFFERENT session sharing the
                # same profile when that other session's turn ended without
                # ever recording its own). When the popped value differs
                # from what the session row already has (first native turn,
                # or the CLI minted a new native id on this resume),
                # re-home the row so the next turn's `reconcile()`/`resume=`
                # both target the current one.
                take_native_session_id = cast(
                    "Callable[[str], str | None] | None",
                    getattr(backend, "take_native_session_id", None),
                )
                new_native_session_id = (
                    take_native_session_id(session_id)
                    if take_native_session_id is not None
                    else None
                )
                native_id_taken = True
                if new_native_session_id is not None and (
                    new_native_session_id != session_row.native_session_id
                ):
                    await anyio.to_thread.run_sync(
                        self._store.rehome_native,
                        session_id,
                        backend.name,
                        new_native_session_id,
                    )
                    meta_base = {}
                elif forced_replay and new_native_session_id is None:
                    # FR-6.1: the REPLAY landed on a backend that reported
                    # no new native id (langchain, or a degraded turn that
                    # never opened one) -- re-home the row onto the current
                    # backend with no native id so the next turn doesn't
                    # re-attempt the dead one; the superseded pair is
                    # archived in native_history by rehome itself.
                    await anyio.to_thread.run_sync(
                        self._store.rehome_native, session_id, backend.name, None
                    )
                    meta_base = {}
                else:
                    meta_base = dict(cast("dict[str, object]", session_row.native_meta or {}))
        except BaseException as exc:
            # `GeneratorExit` (the caller abandoning `session.stream()` --
            # `break`/early `aclose()` -- rather than draining it to a
            # terminal event) is deliberately excluded from setting
            # `terminal_status` here: its `str()` is always empty, so
            # classifying it as `failed` right here would both produce a
            # junk "turn runner: unhandled exception: " message AND
            # pre-empt the `finally` block's own interrupted-vs-failed
            # check below -- even when `request_stop()` already marked this
            # session's interrupt as pending, an abandonment-with-pending-
            # stop would then wrongly finalize as `failed` instead of
            # `interrupted` (fix round N, minor #5). Leaving
            # `terminal_status` unset here lets the `finally` block's own
            # `_interrupt_requested` check classify it correctly either way;
            # a genuine exception (anything else) still finalizes as
            # `failed` with its own message immediately, unchanged.
            if terminal_status is None and not isinstance(exc, GeneratorExit):
                terminal_status = "failed"
                error = f"turn runner: unhandled exception: {exc}"
            raise
        finally:
            if supervisor_task is not None and not supervisor_task.done():
                supervisor_task.cancel()
                with contextlib.suppress(asyncio.CancelledError), anyio.CancelScope(shield=True):
                    await supervisor_task
            if interrupt_task is not None and not interrupt_task.done():
                # An abnormal end (a raising backend, an abandoned stream, a
                # caller cancel) while a limit's interrupt still runs: let
                # it finish, within the grace, before the turn is
                # finalized. Its error is logged, not raised, so it does
                # not replace the error already in flight.
                with anyio.CancelScope(shield=True):
                    try:
                        await _await_interrupt(interrupt_task, session_id)
                    except Exception:
                        _logger.exception(
                            "interrupt after a fired limit raised", extra={"turn_id": turn_id}
                        )
            if self._watches.get(session_id) is watch:
                self._watches.pop(session_id, None)
            if report_ctx is not None and watch.tracked and not watch.finished:
                # An abnormal end (a raising backend, an abandoned stream):
                # the engine is still ended per 05 §3.4 and its report
                # stored, though no event can be yielded any more.
                with anyio.CancelScope(shield=True):
                    report = await _engine_report(
                        watch,
                        report_ctx,
                        backend=backend.name,
                        timed_out=timed_out[0],
                        interrupted=session_id in self._interrupt_requested,
                    )
                if report is not None:
                    gate_events.append(report)
            if gate_events:
                # Notices raised before an abnormal end (a raising backend,
                # an abandoned stream) still reach the store. A failure here
                # is logged, not raised: it must not replace the error
                # already in flight nor skip the finalize write below.
                with anyio.CancelScope(shield=True):
                    try:
                        await drain_gate_events()
                    except Exception:
                        _logger.exception(
                            "storing gate notices at turn end failed", extra={"turn_id": turn_id}
                        )
            if terminal_status is None:
                # Reached only when the caller abandoned the stream before
                # a terminal event was produced (GeneratorExit from an
                # early `break`/`aclose()`) -- no further `yield` is
                # possible here, only the store write.
                interrupted = timed_out[0] or session_id in self._interrupt_requested
                terminal_status = "interrupted" if interrupted else "failed"
                error = None if interrupted else "turn ended without emitting a terminal event"
            if end_reason is None and terminal_status == "interrupted":
                end_reason = "timeout" if timed_out[0] else "interrupted"
            turn_end = TurnEnd(
                terminal_status,
                end_reason,
                usage or {},
                cost_usd,
                error,
                final_text,
                structured_output,
            )
            turn_trace.end(turn_end)
            try:
                _logger.info(
                    "turn ended: %s",
                    terminal_status,
                    extra=_turn_ended_extra(
                        turn_end, session_id, turn_id, backend.name, model_spec, started
                    ),
                )
            except Exception:
                _logger.exception("turn end log failed", extra={"turn_id": turn_id})
            # Shielded: this write must land even if the surrounding task is
            # itself being cancelled (e.g. the caller's own task group is
            # tearing down while this `finally` runs) -- an unfinalized turn
            # would otherwise sit `in_progress` until the next
            # `sweep_stale_turns` (session open) instead of recording what
            # actually happened.
            try:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(
                        lambda: self._store.finalize_turn(
                            turn_id,
                            status=terminal_status,
                            final_text=final_text,
                            structured_output=structured_output,
                            usage=usage,
                            cost_usd=cost_usd,
                            error=error,
                        )
                    )
                    # After the finalize, so a failure here cannot leave the
                    # turn open. Only when the cost of the turn was stored.
                    if cost_usd is not None and cost_total is not None:
                        try:
                            if not native_id_taken:
                                meta_base = self._early_meta_base(
                                    session_id, session_row, backend, forced_replay
                                )
                            if meta_base is not None:
                                meta_base[COST_TOTAL_KEY] = cost_total
                                await anyio.to_thread.run_sync(
                                    self._store.set_native_meta, session_id, meta_base
                                )
                        except Exception:
                            # The next turn's cost is then too high, no more.
                            _logger.exception(
                                "saving the cost total failed", extra={"turn_id": turn_id}
                            )
            finally:
                self._interrupt_requested.discard(session_id)
                self._busy.discard(session_id)

    @staticmethod
    def _early_meta_base(
        session_id: str, session_row: SessionRow, backend: Backend, forced_replay: bool
    ) -> dict[str, object] | None:
        """The meta a cost total may be merged into when the turn ended before
        its native id was handled; None = save nothing. The id is taken here
        (it pops). A NEW id was not re-homed: the row still holds the old id,
        which the next turn may resume with its own total, so nothing is
        written."""
        take = cast(
            "Callable[[str], str | None] | None", getattr(backend, "take_native_session_id", None)
        )
        new_id = take(session_id) if take is not None else None
        if forced_replay or (new_id is not None and new_id != session_row.native_session_id):
            return None
        return dict(cast("dict[str, object]", session_row.native_meta or {}))

    async def compact(self, session_id: str, instructions: str | None = None) -> StoredMessage:
        """Manual mirror compaction (FR-5.8 B3): summarize the session's
        older transcript into a checkpoint NOW, through the same machinery
        the automatic trigger uses, and append the record to the mirror.
        Available regardless of `CompactionSettings.auto` and without
        `ModelMeta` (the caller supplies the "when"). Returns the persisted
        record (with its assigned seq).

        Failure modes:
            SessionNotFound: `session_id` does not exist.
            Unsupported: the session's backend resumes natively (tradewind
                feeds it no mirror context) or exposes no compaction
                machinery.
            TurnInProgress: a turn or another compaction is in flight
                (I-5 single-flight, in-process).
            CompactionFailed: nothing to compact, or the summarizer's
                output was unusable (hard-fail rule).
        """
        session_row = await anyio.to_thread.run_sync(self._store.get_session, session_id)
        if session_row is None:
            raise SessionNotFound(session_id)
        profile = _resolve_profile(self._config, session_row.profile)
        snapshot = cast("dict[str, object]", session_row.options_snapshot)
        tier = _effective_tier(profile, snapshot, {}, self._config.defaults.tier)
        model_spec = profile.models[tier]
        backend = self._resolve_backend(session_row.profile, profile)
        if backend.capabilities().supports_native_resume:
            raise Unsupported(
                f"compact() cannot be honored on backend {backend.name!r}: it resumes "
                "natively and tradewind feeds it no mirror context (same doctrine as "
                "history_scope)"
            )
        compact_history = cast(
            "_CompactHistory | None",
            getattr(backend, "compact_history", None),
        )
        if compact_history is None:
            raise Unsupported(f"backend {backend.name!r} exposes no compaction machinery")
        if session_id in self._busy:
            raise TurnInProgress(f"session {session_id!r} is busy (turn or compaction in flight)")
        self._busy.add(session_id)
        try:
            history = await anyio.to_thread.run_sync(
                lambda: self._store.history(session_id, include_children=False, include_raw=False)
            )
            settings = self._config.defaults.compaction
            record, _usage = await compact_history(
                model_spec,
                history,
                keep_recent_tokens=settings.keep_recent_tokens,
                instructions=instructions,
            )
            record.session_id = session_id
            record.seq = await anyio.to_thread.run_sync(
                self._store.append_message, session_id, None, record
            )
            return record
        finally:
            self._busy.discard(session_id)

    def _resolve_ref(self, ref: str) -> str:
        key = ref.removeprefix("ref:")
        secret = self._config.secret_refs.get(key)
        if secret is None:
            raise ConfigError(
                f"unresolved secret ref {ref!r}: no entry in TradewindConfig.secret_refs"
            )
        return secret.get_secret_value()
