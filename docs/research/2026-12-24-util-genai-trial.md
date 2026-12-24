# Trial: `opentelemetry-util-genai` for the turn and tool spans

Date: 2026-12-24. Version 1.4b0 (beta), with the OTEL API and SDK 1.46.2. **Result: not used.**
`application/telemetry.py` keeps its own spans on the plain OTEL API.

## Reason

A denied or refused call, and a Codex item, is one span with no length: its start and end are equal.
The helper cannot make one. `GenAIInvocation.__init__` calls `start_span` with no `start_time`
(`_invocation.py:262`). `_finish` ends the span at the current time (`:498`), or at `_end_time_ns`
(`:496`), a private field that no argument or method of the turn and tool invocations sets.
The spans were 28 to 41 microseconds long.

Three versions, with `tests/unit/test_telemetry.py` (82 tests) changed only in span names, text
attribute names and the patch of `get_tracer`, which also covers the helper's own module:

| Version | Tests | Lines (now 504) |
|---|---|---|
| Without the private field | 75 passed, 7 failed | 491 |
| The same, and it writes the private `_end_time_ns` | 82 passed | 493 |
| Helper, and the plain API for spans with no length | 82 passed | 513 |

The 7 failures are all `start_time == end_time`: the denied call, the refused call, and the 5 Codex
items. **The second version meets the plan's rule** (all tests pass, and it is shorter). We reject it on
judgement: it saves 11 lines, and it needs a private field of a beta package, `start_time`, which the
API's span does not have, and a newer OTEL API. The owner can overrule this.
The third is longer and makes tool spans in two ways. The `tracer_provider`
argument could take our own provider that sets the times, but that is more span code of ours.

## What worked

Parents, one span for each call, tokens, cost, a caller's span under its tool, the text switch, mypy.
Cost, cache tokens, the provider and the LangFuse names go through `invocation.attributes`.

## To know for a next try

- An exception that leaves `with invocation:` or `activate()` puts its message in the span's status,
  also with `NO_CONTENT` (`_invocation.py:442`). End the span first, with `Error(message=None, ...)`.
- With no metrics set up, OTEL's proxy provider keeps the meter of each handler for ever: 100 handlers,
  100 meters. Pass `NoOpMeterProvider()` and `NoOpLoggerProvider()`, or keep one handler.
- `input_messages` gives a structure, so the trial kept the turn's text in `langfuse.observation.*`.
- All three versions pass `_attach_to_context=False`, an argument whose name marks it as private.
- It needs `opentelemetry-api>=1.46`; we allow 1.44. Try again when `tool()` accepts a start time and an end time.
