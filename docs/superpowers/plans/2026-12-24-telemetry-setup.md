# Telemetry setup (MERIDIAN-251) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One call, `setup_telemetry(...)`, sends Tradewind's spans, and those of its caller, to an OTLP address and to LangFuse with standard packages only.

**Architecture:** `adapters/telemetry_setup.py` connects standard parts and holds no telemetry logic of its own. An application calls it once; Tradewind never calls it. `BaggageSpanProcessor` copies the caller's context entries onto each span, whatever their names are.

**Tech Stack:** `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` 1.46, `opentelemetry-processor-baggage` and `opentelemetry-instrumentation-logging` 0.67b2, `langfuse` 5.3.

**Spec:** Meridian, `docs/superpowers/specs/2026-12-24-telemetry-setup-design.md` (approved 2026-12-24), section "Tradewind".

## Global Constraints

- **Standard first.** Never write what an OTEL or LangFuse package does. If one seems not to do something, look for its option or hook, then stop and report.
- **Tradewind depends on no other project of the fleet and has no specific knowledge of one:** no import, setting, document type or name of a context entry. It copies the entries of the context without knowing which ones are there.
- Tradewind never sets up telemetry by itself. Only `setup_telemetry` does, and only when an application calls it.
- With no address: no SDK is loaded, no thread starts, nothing is sent.
- Text goes to an address only with the switch of that address on. Default: off.
- Never a key in a log line of ours, in an error, or in the environment after the setup.
- `close(seconds)` returns within `seconds`, and the process then ends.
- The base install gets no new package, unless the trial (Task 1) is taken.
- Python 3.12 and 3.13. mypy strict. Test first. Run no command that deletes. Read nothing under `~/.config`. No test uses a real address or a subscription. No push.
- Read the installed version's source or official documents, not memory.

## Review Focus

1. The collector is dead and log lines go to it: the lines about the failed export do not become the next export, again and again (Task 3).
2. Only one of the two LangFuse keys is set, or the address has a slash at its end: it works, or one warning that names the variable and not its value (Task 2).
3. The application already set a tracer provider, or calls the function twice: one clear error, and the first setup stays (Task 2).
4. `trace_text` is on for one address only: the other one gets no text, also not in an error's message (Task 2).
5. An engine starts after the setup: its environment has none of the keys (Task 2).

## Files

| File | Responsibility |
|---|---|
| `src/tradewind/adapters/telemetry_setup.py` (new) | `setup_telemetry`, `Telemetry` |
| `src/tradewind/adapters/span_text.py` (new) | The exporter that removes text for the OTLP address |
| `src/tradewind/application/telemetry.py` | Changed only if the trial is taken |
| `src/tradewind/__init__.py` | Exports the two names; loads no SDK |
| `pyproject.toml` | The extra `telemetry`, the import contracts |

---

### Task 1: Trial of `opentelemetry-util-genai`

**Files:** `src/tradewind/application/telemetry.py`, `pyproject.toml`, `tests/unit/test_telemetry.py`; create `docs/research/2026-12-24-util-genai-trial.md`.

It is official OTEL and beta (1.4b0). It would make the turn span (`TelemetryHandler.invoke_local_agent` or `invoke_remote_agent`) and the tool span (`TelemetryHandler.tool`). The matching of events to calls (`_CallLedger`) stays ours.

- [ ] **Step 1:** Replace the making and ending of the two spans in `TurnTrace` with the handler. `content_capturing_mode` comes from `trace_text`, not from the environment. Pass the turn span's context explicitly: the turn span is never current across a `yield`.
- [ ] **Step 2:** Run `uv run pytest tests/unit/test_telemetry.py -q`. A test may change only for a name: the span name, or the attribute that holds a text.
- [ ] **Step 3: Decide by this rule.** Take it only if each of these holds, and `telemetry.py` gets shorter:
  - all tests pass with only such changes: parents, one span for each call, tokens, cost, and a caller's span under its tool;
  - with `trace_text` off there is no text on a span, in an event, in a status description or in a log record;
  - the extra metrics and log records of the handler do nothing when the application has set up none.
- [ ] **Step 4: Taken:** add the package to `dependencies`, and `TEXT_ATTRIBUTES` gets the new names. **Not taken:** restore the two code files from git. In both cases write the result and its reason in the research file, at most 40 lines.
- [ ] **Step 5: Commit** `feat: the official GenAI helper makes the spans` or `docs: why the GenAI helper is not used`.

### Task 2: Traces

**Files:** create `src/tradewind/adapters/telemetry_setup.py`, `src/tradewind/adapters/span_text.py`, `tests/unit/test_telemetry_setup.py`; modify `src/tradewind/__init__.py`, `pyproject.toml`, `uv.lock`, `tests/architecture/test_no_otel_sdk.py`.

**Interfaces, produces** (both names from `tradewind`):

```python
def setup_telemetry(*, service_name: str, otel_text: bool = False,
                    langfuse_text: bool = False) -> Telemetry:
    """Send the spans of this process to the addresses in the environment. Call it once, before
    the first turn. It removes the keys from the environment. `ConfigError`: the extra is not
    installed, or a tracer provider is already set. Each other error is one warning, and the
    program runs without telemetry."""

class Telemetry:
    @property
    def text(self) -> bool: ...              # for TradewindConfig.trace_text
    def close(self, seconds: float = 2.0) -> None: ...
```

- [ ] **Step 1: Failing tests,** with two local HTTP servers that decode OTLP, each test in a new process because the provider is global:
  - `test_each_address_gets_its_spans_and_only_its_own_headers`: a turn, a tool, a span `SELECT` of another scope and one of the `mcp` library. The OTLP address gets all but `mcp`; LangFuse gets the turn and the tool. An `x-scope-orgid` of the OTLP headers is not in the LangFuse request.
  - `test_the_entries_of_the_caller_are_on_each_span`: baggage `made.up.name=1` and `another-one=2` is on each span that starts inside, and on none outside.
  - `test_the_entries_do_not_leave_the_process`: `propagate.inject` gives `traceparent` and no `baggage`.
  - `test_text_goes_only_where_its_switch_is_on`: all four combinations, with a marker in the prompt, the answer, a tool's input and result, and an exception recorded on a span.
  - `test_with_no_address_nothing_is_loaded`: `opentelemetry.sdk` and `langfuse` are not in `sys.modules`; no new thread.
  - `test_the_process_ends_with_a_dead_address`: one that refuses, one that never answers. `close(2)` takes less than 3 s, and the process less than 3 s more.
  - `test_the_keys_are_not_in_the_environment_after_the_setup`, also after a failed one.
  - One test for each of lines 2 and 3 of the Review Focus, and `test_without_the_extra_the_error_names_it`.
- [ ] **Step 2: Run them.** `uv run pytest tests/unit/test_telemetry_setup.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement,** in this order, measured on 2026-12-24:
  1. `TracerProvider(resource=…, shutdown_on_exit=False)`; `BaggageSpanProcessor(ALLOW_ALL_BAGGAGE_KEYS)` first.
  2. With `OTEL_EXPORTER_OTLP_ENDPOINT`: `BatchSpanProcessor` with `OTLPSpanExporter()`, which reads its own variables. Around it, with `otel_text` off, the exporter of `span_text.py`: a copy with no `TEXT_ATTRIBUTES`, no message and stack trace of an exception, no status description. The type of an exception stays.
  3. Remove `OTEL_EXPORTER_OTLP_*` from the environment. Without this LangFuse gets those headers.
  4. With `LANGFUSE_BASE_URL`: `Langfuse(tracer_provider=…, should_export_span=…, mask_otel_spans=…)`. The filter is `langfuse.span_filter.is_default_export_span`, without the scope of `mcp`. Then remove `LANGFUSE_*`.
  5. The provider and `TraceContextTextMapPropagator` become the global ones.

  `close` runs `Langfuse.shutdown` and `TracerProvider.shutdown` in daemon threads side by side and waits for both together at most `seconds`.
- [ ] **Step 4: Contracts.** Only `application/telemetry.py` and the two new modules import `opentelemetry`; only `telemetry_setup.py` imports `langfuse`. A new contract, "Tradewind depends on no project of the fleet", forbids `meridian`, `sextant`, `binnacle`, `binnacle_core`, `portolan` and `waypoint`; prove that it fails with such an import, then remove that import.
- [ ] **Step 5: Run** `./scripts/check.sh`. Expected: "All checks passed".
- [ ] **Step 6: Commit** `feat: setup_telemetry sends the spans to an OTLP address and to LangFuse`.

### Task 3: Log lines

**Files:** modify `src/tradewind/adapters/telemetry_setup.py`, `tests/unit/test_telemetry_setup.py`.

- [ ] **Step 1: Failing tests**
  - `test_the_log_lines_go_out_only_with_their_setting`: with `OTEL_LOGS_EXPORTER=otlp` a line arrives at `/v1/logs` with its level, its `extra` fields and the trace id of the current span; without it, or with only LangFuse set, none.
  - `test_a_dead_address_does_not_make_new_lines_for_itself`: the server gives 401; one line of the application gives one request.
  - `test_after_close_the_root_logger_is_as_before`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** with `LoggerProvider`, `BatchLogRecordProcessor`, `OTLPLogExporter` and `opentelemetry.instrumentation.logging.handler.LoggingHandler` on the root logger, with a `logging` filter that leaves out the lines of `opentelemetry` and `langfuse`. The exporter is made before step 3 of Task 2 removes the variables. `close` also closes it, within the same time.
- [ ] **Step 4: Run** `./scripts/check.sh`. Expected: pass.
- [ ] **Step 5: Commit** `feat: setup_telemetry can send the log lines`.

### Task 4: Documents

**Files:** `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md`, `docs/RUNBOOK.md`, `README.md`, `CHANGELOG.md`; the test of the runbook's example.

- [ ] **Step 1: Requirements.** Two of them say something that is no longer true for this one function:
  - FR-10.4 ("never reads … environment variables") and NFR-7 ("the caller's `os.environ` is never changed") hold for `Tradewind` itself. New FR-13.5: `setup_telemetry` reads the standard variables and removes the keys, only when an application calls it.
  - FR-13.2: the spans still use the API only; the SDK is in the setup module only.
  - New FR-13.6: Tradewind depends on no other project of the fleet and has no specific knowledge of one; it copies context entries without knowing their names.
- [ ] **Step 2: Runbook.** Replace the two hand-written setup examples with `setup_telemetry`, and run the new example in a test. State: the settings; what each address gets; with a text switch or the logs on, text goes to that server; put no secret in the baggage; the SDK writes several lines for a failed batch, and a header with a wrong format goes to the local log.
- [ ] **Step 3: Run** `./scripts/check.sh` on Python 3.12 and 3.13. Expected: pass.
- [ ] **Step 4: Commit** `docs: telemetry setup`.

Then: the final branch review, the PR, and after the merge the tag `v0.21.0` with the owner's word.
