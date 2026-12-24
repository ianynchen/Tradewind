# Turn Telemetry Implementation Plan (MERIDIAN-246)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each turn and each tool call makes an OpenTelemetry span, each turn writes one log line, and `TurnResult.cost_usd` is the cost of that turn on every backend.

**Architecture:** One new component, `application/telemetry.py`, holds all span code: `TurnTrace` gets the events of one turn from `TurnRunner` and the caller-tool calls from `ToolHost`. Tradewind uses only the OTEL API, which does nothing until an application sets up an SDK. The cost fix is separate: the runner subtracts the running total that the session row already keeps in `native_meta`.

**Tech Stack:** Python 3.12, `opentelemetry-api` (runtime), `opentelemetry-sdk` (dev group, its in-memory exporter), pytest, mypy strict, import-linter.

**Spec:** Meridian repository, `docs/superpowers/specs/2026-12-23-observability-design.md`, sections "Tradewind", "Errors and edge cases" and "Tests".

## Global Constraints

- Tradewind imports `opentelemetry` (API) in `tradewind.application.telemetry` only. No module of `src/` imports `opentelemetry.sdk` or an exporter. The domain imports neither. An import-linter contract states this.
- Tradewind never sets up an SDK, an exporter or a log handler.
- `opentelemetry-api>=1.44,<2` is a direct dependency; `opentelemetry-sdk>=1.44,<2` is in the `dev` group. The owner approved both with the design. No other new package.
- The text setting is off by default. Text is: the system prompt, the prompt, the answer, a tool's input and result, and error text. With the setting off, none of it is on a span. It is never in the new log line.
- Text is only ever in the attributes of `TEXT_ATTRIBUTES`: never in a span name, a status description, an event or another attribute.
- An error in the telemetry code never breaks or changes a turn: it is logged and the turn goes on. A tool handler runs exactly once.
- No span is the "current" span across a `yield` of `TurnRunner.execute()`.
- A native-resume turn still makes no extra store read (`test_native_resume_backend_turn_issues_no_history_query` stays green).
- Follow `GUIDELINES.md`. No database migration. The backends change only where a task says so.

## Review Focus

1. The caller has no SDK set up: every existing test passes unchanged, and no thread or network call is made. (Task 2)
2. A turn is abandoned (`break` out of `stream()`) or cancelled while a tool runs: every span ends, once. (Tasks 2 and 3)
3. Two turns of two sessions at the same time: a tool span lies under its own turn. (Task 3)
4. A tool of the caller is denied: one span that says so, not none and not two. (Task 3)
5. A session whose native session was lost and starts again: the next cost is not negative and not reduced by the old total. (Task 1)

---

### Task 1: The cost of one turn

**Its own PR, merged first** (owner, 2026-12-24): branch `fix/turn-cost` from main, with its own `CHANGELOG.md`, `docs/REQUIREMENTS.md` (FR-10.5) and `docs/ARCHITECTURE.md` lines. Tasks 2 to 5 are a second PR from main; main is merged into it after the cost PR is merged.

Checked on 2026-12-23 with CLI and SDK of the lock file: Claude's `total_cost_usd` is the running total of the native session, also in a new process and with other sessions between the turns. Three turns that cost 0.01004, 0.00052 and 0.00051 gave 0.01004, 0.01056 and 0.01107. Tradewind stores each total as the cost of a turn, so `Tradewind.usage()` counts money twice.

**Files:**
- Create: `src/tradewind/application/session_cost.py`
- Modify: `src/tradewind/domain/models.py` (`Capabilities`), `src/tradewind/application/ports.py` (`SessionStorePort`), `src/tradewind/adapters/sqlite_store.py`, `src/tradewind/adapters/claude_backend.py` (`capabilities()` only), `src/tradewind/application/turn_runner.py`
- Test: `tests/unit/test_session_cost.py`, `tests/unit/test_store_sessions.py`, `tests/unit/test_turn_runner.py`

**Interfaces:**
- Produces: `Capabilities.reports_running_cost: bool = False`, with the comment "the backend's `cost_usd` is the running total of the native session (Claude), not of the turn". `ClaudeBackend` sets it True.
- Produces: `SessionStorePort.set_native_meta(self, session_id: str, meta: dict[str, object] | None) -> None`; raises `SessionNotFound`. `rehome_native` sets `native_meta` to NULL when the native session id changes: the meta belongs to the native session.
- Produces, in `session_cost.py`: `COST_TOTAL_KEY = "cost_total_usd"` and `turn_cost(total: float, meta: Mapping[str, object] | None) -> float`.

- [ ] **Step 1: Write the failing tests of `turn_cost`**

```python
def test_the_first_turn_costs_the_total() -> None:
    assert turn_cost(0.010, None) == pytest.approx(0.010)

def test_a_later_turn_costs_the_difference() -> None:
    assert turn_cost(0.01056, {COST_TOTAL_KEY: 0.01004}) == pytest.approx(0.00052)

def test_a_total_below_the_last_one_is_a_new_total() -> None:
    assert turn_cost(0.002, {COST_TOTAL_KEY: 0.010}) == pytest.approx(0.002)
```

- [ ] **Step 2: Run** `uv run pytest tests/unit/test_session_cost.py` — expected: import error.
- [ ] **Step 3: Implement `turn_cost`**, then run again — expected: pass.
- [ ] **Step 4: Write the failing store tests**: `set_native_meta` writes and reads back through `get_session`, and raises `SessionNotFound` for an unknown id; `rehome_native` to another id leaves `native_meta` None.
- [ ] **Step 5: Write the failing runner tests** with a fake backend whose capabilities have `reports_running_cost=True` and whose turns give the totals 0.010, 0.0105, 0.011:
  - each `TurnResult.cost_usd`, as returned by `session.run` **and** as seen by `on_event`, is 0.010, 0.0005, 0.0005;
  - `(await tw.usage(id)).cost_usd == pytest.approx(0.011)`;
  - the same after a new `Tradewind` on the same store file resumes the session before turn 3;
  - a turn that fails between two turns (no total) leaves the total as it was, so the next cost includes it;
  - when the fake returns a new id from `take_native_session_id` on turn 3 with the total 0.004, turn 3 costs 0.004 and turn 4 with the total 0.005 costs 0.001;
  - a backend without the flag keeps its `cost_usd` unchanged and `set_native_meta` is not called.
- [ ] **Step 6: Implement.** Read `session_row.native_meta` (already loaded, so no new read); on a replay (`forced_replay`) there is no earlier total. Replace `cost_usd` on the event before it is tapped, stored or yielded. Write the new total after the rehome step, merged into the other keys of `native_meta`. Update each fake store of the tests that implements the port.
- [ ] **Step 7: Run** `./scripts/check.sh` — expected: "All checks passed".
- [ ] **Step 8: Commit** `fix: cost_usd is the cost of the turn, not the running total of the session`

---

### Task 2: The turn span

**Files:**
- Create: `src/tradewind/application/telemetry.py`
- Modify: `src/tradewind/application/turn_runner.py`, `pyproject.toml`, `uv.lock`
- Test: `tests/unit/test_telemetry.py`, `tests/unit/telemetry_support.py` (a fixture with a `TracerProvider` and an `InMemorySpanExporter`)

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class TurnEnd:
    status: TurnStatus
    end_reason: EndReason | None      # None: the turn failed
    usage: Mapping[str, object]
    cost_usd: float | None
    error: str | None = None
    final_text: str | None = None
    structured_output: Mapping[str, object] | None = None

@dataclass(frozen=True)
class Tokens:
    input: int          # not from the cache
    output: int
    cache_read: int
    cache_write: int

def tokens(usage: Mapping[str, object]) -> Tokens: ...

class TurnTrace:
    def __init__(self, *, session_id: str, turn_id: str, backend: str, model: ModelSpec) -> None: ...
    def end(self, end: TurnEnd) -> None: ...      # a second call does nothing
```

- The tracer is `trace.get_tracer("tradewind", <installed version>)`, read when the turn starts, so an SDK set up after the import works.
- The parent is the caller's current span at the start of the turn. The span is made with `start_span`, never `start_as_current_span`.

Span `turn`, attributes:

| Attribute | Value |
|---|---|
| `gen_ai.operation.name` | `invoke_agent` |
| `gen_ai.provider.name` | `anthropic` for claude, `openai` for codex, else the backend's name |
| `gen_ai.request.model`, `gen_ai.conversation.id` | the model, the session id |
| `tradewind.backend`, `tradewind.turn_id`, `tradewind.effort` | the effort only when set |
| `tradewind.status`, `tradewind.end_reason` | a failed turn has the end reason `error` |
| `gen_ai.usage.input_tokens` | input + cache read + cache write (the OTEL convention counts all) |
| `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens` | |
| `gen_ai.usage.cost` | the cost in USD, only when known |
| `tradewind.cost_currency` | `USD`, only with a cost |
| `langfuse.observation.type` | `generation` |
| `langfuse.observation.usage_details` | JSON `{"input", "output", "cache_read", "cache_write"}` of `Tokens` |
| `langfuse.observation.cost_details` | JSON `{"total": cost}`, only when known |

A turn with no reported usage has no usage attribute, rather than zeros. A failed turn has the span status ERROR with no description. The usage keys of the backends: claude `input_tokens` (without cache), `cache_read_input_tokens`, `cache_creation_input_tokens`; codex `input_tokens` (**with** its `cached_input_tokens`); cursor `input_tokens`, `cache_read_tokens`, `cache_write_tokens`; langchain `input_tokens`, `output_tokens`.

- [ ] **Step 1: Add the dependencies** (`uv add`, `uv add --dev`) and the import-linter contract: `tradewind` does not import `opentelemetry.sdk` or `opentelemetry.exporter`, and only `tradewind.application.telemetry` imports `opentelemetry`.
- [ ] **Step 2: Write the failing tests of `tokens`**, one for each backend's keys above. Codex: `{"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 5}` gives `Tokens(20, 5, 80, 0)`.
- [ ] **Step 3: Write the failing tests through `session.run` and `session.stream`** with the fake backends of `test_turn_runner.py`. One span `turn` each, with the attributes above, for: completed; failed (`TurnFailed`); a backend that raises; interrupted by `stop()`; ended by a limit (`timeout`); abandoned by `break`; the caller's task cancelled. In each the span has ended, once. Further:
  - under a caller's current span the turn is its child; after each event of `stream()`, `trace.get_current_span()` in the caller is still the caller's span;
  - a refused start (`TurnInProgress`, a bad `max_tool_rounds`) makes no span;
  - `TurnTrace.__init__` or `end` that raises (monkeypatched tracer) leaves the `TurnResult` as it is, and is logged;
  - the marker `MARK-7f3a` in the prompt, system prompt, answer and error text is nowhere in `span.to_json()`.
- [ ] **Step 4: Run** `uv run pytest tests/unit/test_telemetry.py` — expected: fail.
- [ ] **Step 5: Implement** `telemetry.py`, and in `execute()`: make the `TurnTrace` right after `begin_turn`, and call `end` in the outer `finally`, where the status is settled, before the store write, so a failing write does not lose the span.
- [ ] **Step 6: Run** `./scripts/check.sh` — expected: "All checks passed", with the existing tests unchanged.
- [ ] **Step 7: Commit** `feat: an OpenTelemetry span for each turn`

---

### Task 3: The tool spans

**Files:**
- Modify: `src/tradewind/application/telemetry.py`, `src/tradewind/application/tool_host.py`, `src/tradewind/application/turn_runner.py`
- Test: `tests/unit/test_telemetry.py`, `tests/unit/test_tool_host.py`

**Interfaces:**
- Consumes: `TurnTrace` of Task 2.
- Produces:

```python
class ToolSpan:
    def result(self, content: str, is_error: bool) -> None: ...

class TurnTrace:
    def observe(self, event: Event) -> None: ...
    def tool(self, name: str, arguments: Mapping[str, object]) -> AbstractContextManager[ToolSpan]: ...
```

- `ToolHost.__init__` gets `trace: TurnTrace | None = None`; None makes no span. `TurnTrace` gets `caller_tools: Callable[[str], bool]`, from a new `ToolHost.serves(name: str) -> bool`.

**One span for each call:**

| Call | Who makes the span | Time |
|---|---|---|
| A tool of the caller, or of its MCP servers | `ToolHost._call`, around the dispatch, after the broker allowed it | real |
| The same, denied | `observe(PermissionRequested)`, or `ToolHost._call` when its own broker denies | zero length, `tradewind.denied` true |
| An engine's own tool | `observe`: from the `tool_use` item to its `tool_result` | real on Claude |
| Codex `command_execution`, `file_change`, `web_search` | `observe`, from the one item | zero length |
| `RESULT_TOOL_NAME`, and the engine's own structured-output tool | none | |

`observe` compares names without the prefix `mcp__tradewind__`, and skips the `tool_use` and `tool_result` items of a caller's tool. If both `ToolHost` and an event report the same denied call (Codex), there is one span.

Span name `tool: <name>`; for the three Codex kinds the name is the kind. Attributes: `gen_ai.operation.name` = `execute_tool`, `gen_ai.tool.name`, `langfuse.observation.type` = `tool`, `tradewind.is_error`; an error also sets the span status ERROR with no description. The parent is always the turn span, given explicitly.

- [ ] **Step 1: Write the failing tests**
  - a caller's tool through a fake backend that calls `ctx.tools.call`: one span, child of the turn; inside the handler `trace.get_current_span()` is the tool span, and a span that the handler makes is its child;
  - the same with the call made from another task that has no current span (as the Claude SDK does);
  - the handler raises: the outcome is the same as before, `tradewind.is_error` is true, and the handler ran once;
  - `TurnTrace.tool` fails inside (monkeypatched tracer): the handler still runs, once;
  - a denied caller tool, once by `PermissionRequested` and once by the host's own broker with both signals: one span each;
  - an engine tool: `tool_use` then `tool_result` items give one span; two open at the same time are matched by id; one with no result ends with the turn;
  - each of the three Codex kinds, with the item shapes of `codex_backend.py`: one span, named by the kind;
  - Claude items of a caller's tool (name `mcp__tradewind__probe`) next to its `ToolHost` call: one span;
  - two sessions at the same time: each tool span is under its own turn;
  - a caller's tool still running when the turn is cancelled: its span ends, and is a child of the turn;
  - the marker in the tool's input, result, command, path and query is in no span.
- [ ] **Step 2: Run** `uv run pytest tests/unit/test_telemetry.py tests/unit/test_tool_host.py` — expected: fail.
- [ ] **Step 3: Implement.** In `execute()`, `observe` gets each event at the place where it is tapped (`_tap`), so gate events are included.
- [ ] **Step 4: Run** `./scripts/check.sh` — expected: "All checks passed".
- [ ] **Step 5: Commit** `feat: a span for each tool call`

---

### Task 4: The text setting

**Files:**
- Modify: `src/tradewind/application/telemetry.py`, `src/tradewind/application/config.py`, `src/tradewind/application/turn_runner.py`, `src/tradewind/__init__.py`
- Test: `tests/unit/test_telemetry.py`, `tests/unit/test_config.py`

**Interfaces:**
- Produces: `TradewindConfig.trace_text: bool = False`; `tradewind.TEXT_ATTRIBUTES: frozenset[str]` = `{"langfuse.observation.input", "langfuse.observation.output", "tradewind.error"}`, exported in `__all__`. An application's exporter uses it to remove the text for one address.

| Span | `langfuse.observation.input` | `langfuse.observation.output` | `tradewind.error` |
|---|---|---|---|
| turn | JSON `{"system_prompt", "prompt"}`; the caller's own prompt, not the text that Tradewind folds for an engine | the structured output as JSON, else the final text | the error text of a failed turn |
| tool | the input as JSON | the result text | none: an error result is the output |

For the three Codex kinds: `command_execution` has the command as input and its output as output; `file_change` the changes as input; `web_search` the query as input and the results as output.

- [ ] **Step 1: Write the failing tests**: with `trace_text=True`, the exact values above for a completed turn with and without a schema, a failed turn, a caller's tool, an engine tool, and each Codex kind. The marker, put in every text field at once, is only in attributes named in `TEXT_ATTRIBUTES`. An input that JSON cannot hold (a `Path`) is written with `str`, and the turn goes on. The default is False, and then the marker tests of Tasks 2 and 3 hold.
- [ ] **Step 2: Run** the two test files — expected: fail.
- [ ] **Step 3: Implement.** One private method of `telemetry.py` sets a text attribute and checks the setting, so there is one place that can put text on a span.
- [ ] **Step 4: Run** `./scripts/check.sh` — expected: "All checks passed".
- [ ] **Step 5: Commit** `feat: trace_text puts prompts, answers and tool text on the spans`

---

### Task 5: The log line, the documents and a real turn

**Files:**
- Modify: `src/tradewind/application/turn_runner.py`, `CHANGELOG.md`, `docs/ARCHITECTURE.md`, `docs/REQUIREMENTS.md`, `docs/RUNBOOK.md`, `docs/components/01-configuration-and-client.md`, `docs/components/02-session-store.md`
- Create: `tests/integration/test_telemetry_live.py`
- Test: `tests/unit/test_turn_runner.py`

- [ ] **Step 1: Write the failing test**: each way of ending of Task 2 writes exactly one INFO record on `tradewind.application.turn_runner`, message `turn ended: <status>`, with `extra` fields `session_id`, `turn_id`, `backend`, `model`, `status`, `end_reason`, `duration_s`, `tokens_input`, `tokens_output`, `tokens_cache_read`, `tokens_cache_write`, `cost_usd`. The marker of every text field is not in the record's `__dict__`.
- [ ] **Step 2: Run it** — expected: fail. **Implement**, with the `TurnEnd` value that `TurnTrace.end` gets. Run — expected: pass.
- [ ] **Step 3: Write the live test** (marked `integration`, in the style of `test_claude_live.py`): one Claude session on the subscription with a caller's tool, two turns, an in-memory exporter. It checks: two turn spans; one tool span under the first, and a span made in the handler under it; tokens above zero; and the second turn's cost is less than the first's.
- [ ] **Step 4: Run** `uv run pytest -m integration tests/integration/test_telemetry_live.py` — expected: pass. Put the output in the report.
- [ ] **Step 5: Update the documents.** Requirements: one new observability requirement. Architecture: the component, the rule "API only". Runbook: how an application sets up an SDK, the attribute tables, what the text setting sends. Changelog `Unreleased`: Added (spans, `trace_text`, `TEXT_ATTRIBUTES`, the log line). The release is a minor version, v0.20.0; the tag needs the owner's word, so no task makes it.
- [ ] **Step 6: Run** `./scripts/check.sh` — expected: "All checks passed".
- [ ] **Step 7: Commit** `feat: one log line for each turn, and the telemetry documents`
