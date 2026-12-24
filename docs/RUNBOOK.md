# RUNBOOK

Per GUIDELINES §5: lessons learned during execution, reviewed before starting new work
to avoid repeating past mistakes. This is the phase-1 (tasks 1–16) close-out record.

## Conformance matrix — final evidence (task 16, 2026-09-02)

Full matrix run against `tests/conformance/matrix.py`'s seven scenarios
(`single_turn_text`, `tool_allow_deny`, `interrupt_midturn`,
`resume_continues_context`, `history_flat_and_tree`, `structured_output`,
`system_prompt_respected`), one backend per column. `claude`/`codex` cells
are from real subscription-authenticated live runs this session; `langchain`
is the fake-model conformance suite (`tests/conformance/test_langchain.py`,
always runs in `check.sh`) plus its live-run status; `cursor` is the
permanent self-skip.

| Scenario | langchain | claude | codex | cursor |
|---|---|---|---|---|
| `single_turn_text` | PASS (fake model, `check.sh`) | PASS | PASS | BLOCKED: no cursor subscription |
| `tool_allow_deny` | PASS | PASS | PASS | BLOCKED: no cursor subscription |
| `interrupt_midturn` | PASS | PASS (flaky — see below) | PASS | BLOCKED: no cursor subscription |
| `resume_continues_context` | PASS | PASS | PASS | BLOCKED: no cursor subscription |
| `history_flat_and_tree` | PASS | PASS | PASS | BLOCKED: no cursor subscription |
| `structured_output` | PASS (fake model, forced schema-tool call) | NOT YET RUN LIVE (scenario rewritten for `TurnResult.structured_output`; spend-capped at $0.05) | PASS before the rewrite; NOT YET RE-RUN for `structured_output` | BLOCKED: no cursor subscription |
| `system_prompt_respected` | PASS | PASS | PASS | BLOCKED: no cursor subscription |

Commands:

```bash
bash scripts/check.sh                                                        # hermetic; includes langchain conformance
TRADEWIND_RUN_CLAUDE_INTEGRATION=1 uv run pytest tests/conformance/test_claude.py -v -m integration
TRADEWIND_RUN_CODEX_INTEGRATION=1  uv run pytest tests/conformance/test_codex.py  -v -m integration
TRADEWIND_RUN_SAFETY=1  timeout 1500 uv run pytest tests/safety -v -rP -m integration  # on demand only; includes the Codex governance tests
TRADEWIND_RUN_LANGCHAIN_INTEGRATION=1 uv run pytest tests/conformance/test_langchain_live.py -v -m integration  # ANTHROPIC_API_KEY from the operator's environment
TRADEWIND_RUN_WEB_INTEGRATION=1 uv run pytest tests/integration/test_web_live.py -v -m integration  # Claude + Codex web access
uv run pytest tests/conformance/test_cursor.py -v      # always self-skips; no env gate exists
```

**This session's runs (2026-09-02):**

- `bash scripts/check.sh` — **306 passed, 7 skipped**, 0 failed.
- Claude live matrix — first attempt: **5 passed, 1 failed** (`interrupt_midturn`), 1 skipped
  (`structured_output`, capability-gated). Isolated re-run of `interrupt_midturn` alone:
  **failed again**. Full re-run (third attempt): **6 passed, 1 skipped**, 0 failed — clean,
  including `interrupt_midturn`. Recorded honestly per GUIDELINES §13.6 rather than reporting
  only the clean run: see "Known live flakiness" below, this is a documented pre-existing
  characteristic (tasks 10/11), not a new regression, but this session's two-failures-then-pass
  pattern is worse than the "occasional" flakiness those tasks described and is flagged for
  follow-up if it recurs.
- Codex live matrix — **7 passed**, 0 failed, 0 skipped, first attempt, clean.
- `tests/integration/test_claude_live.py` (direct-adapter smoke test) — 1 passed, clean.
- `tests/conformance/test_cursor.py` — 1 skipped (module-level `BLOCKED` skip, expected, no
  Cursor subscription on this machine).
- langchain: no `GROQ_API_KEY`/`ANTHROPIC_API_KEY` on this machine, so
  `tests/integration/test_langchain_live.py`'s Groq live test **PASSED on 2026-09-02** (`ChatGroq(model="openai/gpt-oss-120b")` via the free tier; the originally planned `llama-3.3-70b-versatile` was retired by Groq and the test updated). The Anthropic-API variant **PASSED on 2026-09-02** (real API key in git-ignored `.env`; runs on `claude-haiku-4-5` (bumped from the EOL'd 3.5 pin before the first successful run))
  (both self-skip; part of `check.sh`'s 7 skips). The langchain adapter's own conformance
  coverage (`tests/conformance/test_langchain.py`, fake `_ScriptedChatModel`) runs and passes
  on every `check.sh` invocation — see the matrix row above.

**Web access live runs (2026-11-23, claude-sonnet via the subscription; Codex via the ChatGPT login):**

- Run 1: **4 passed, 1 failed**. `test_claude_fetch_tool` failed with a TLS error ("unable to
  get local issuer certificate"): the default trust store does not work on macOS.
- Fix: the fetch tool verifies with certifi's CA bundle; `certifi` is a declared dependency.
- Run 2 (after the fix): **5 passed** in 39.16 s.

## Known live flakiness

**`interrupt_midturn` on `claude` (and, less often, `resume_continues_context`) — live-model
instruction-compliance variance, not an adapter defect.** Root-caused in tasks 10 and 11
(see `.superpowers/sdd/2026-09-02-tradewind-implementation/task-10-report.md`,
`task-11-report.md`): the scenario sends `"hi"` plus an appended system-prompt instruction
("count to 1000" / "reply verbatim"), then interrupts (or checks history) expecting the model
to still be following that instruction when the check runs. The `claude_code` preset's own
persona sometimes wins over the appended instruction — the model replies with a short greeting
and finishes the turn naturally before the interrupt round-trip lands, or produces extra
`kind="thinking"` items the exact-shape assertions don't expect. `ClaudeSDKClient.interrupt()`
itself was independently verified correct in isolation (task-10: `terminal_reason=
"aborted_streaming"`, no `TurnCompleted`/`TurnFailed` leaking through when a turn genuinely
gets interrupted). Mitigation if this becomes disruptive: tighten the scenario's instruction
wording, or lengthen the "still working" window the harness waits on before calling `stop()`
— out of scope for this close-out task; flagged here for whoever revisits `matrix.py`.

**Codex**: no comparable live flakiness observed — 7/7 clean on every live run recorded
across tasks 13, 14, and this close-out session.

## Operational notes

### CLI interop (FR-6.4) — evidence status

- **`claude --resume`**: manually verified (task 10 report, "Verified SDK facts"): a session
  created by `ClaudeBackend` was independently resumed via `claude --resume <native id>` from
  the vendor CLI and continued the same conversation. Not written to a RUNBOOK entry at the
  time (this repo's `docs/RUNBOOK.md` didn't exist until this task) — recorded here now,
  retroactively, from the task-10 report.
- **`codex resume`**: manually verified (task 14 report, "Manual `codex resume` evidence"): a
  thread created by `CodexClient.thread_start()` in a standalone script, told a secret number
  in turn 1, was independently resumed via `codex exec resume <thread-id> "..."` from the
  bundled CLI and correctly recalled the secret — confirming the SDK-created native thread is
  a real, CLI-interoperable Codex session.
- **`cursor-agent` CLI ↔ SDK store sharing**: **unverified** — P-5 spike blocked, no Cursor
  subscription on this machine (task 15). `docs/ARCHITECTURE.md` §7 P-5 stays open.

### Codex FR-6.4 backfill limitation (confirmed live, task 14)

Live-streamed Codex `item/completed` notifications carry the model provider's own item id
(`msg_...`/`rs_...`); the *same logical item* read back later via `thread_read(includeTurns=
true)` comes back with a different, sequentially-renumbered id (`item-1`, `item-2`, ...), and
reasoning items are dropped from that persisted view entirely. `ResumePlanner.reconcile()`
always diffs against the mirror's last known native id, which — given the id-scheme mismatch
— can never match a `thread_read` id past the first turn. `CodexBackend.thread_read_items` was
fixed to treat a cursor miss as "return nothing" (not "return everything", which is
`ClaudeBackend`'s rule and previously caused unbounded duplication on Codex too) — this trades
away Codex's ability to backfill genuinely-new out-of-band native activity (DR-3, e.g. a human
resuming the same thread from the `codex` CLI) in favor of never corrupting the mirror.
`supports_transcript_read=True`/`supports_native_resume=True` stay set (resume, history,
interrupt, structured output, and tool-gating all verified working live) — this is a
data-completeness gap in one specific reconcile path, not a broken capability. Flagged as a
real open architectural item; see `docs/ARCHITECTURE.md` §7 for the pending-decision entry.

### Cursor — P-5 blocked (task 15)

The `cursor` adapter is implemented, unit-tested, and wired (capabilities, mapping, R-1
system-prompt emulation to `.cursor/rules/tradewind-session.mdc`), but ships marked
**`EXPERIMENTAL`** (module docstring) because it has never run against a live Cursor session:
no Cursor account/subscription exists on this machine, so `cursor-sdk-bridge` cannot
authenticate. Both the P-5 spike (whether `cursor-agent` CLI can resume an SDK-created agent)
and the live conformance run are `BLOCKED: no cursor subscription`, not faked or stubbed as
passed. `tests/conformance/test_cursor.py` self-skips unconditionally at module level; remove
that skip once a subscription exists (see the file's own docstring for the exact steps).

### Socket security posture (toolproxy shim, task 12)

The `ToolHost` unix-domain socket (`serve_socket()`/`shim_server_def()`) that proxies tool
calls from a spawned subprocess (Codex, and any future subprocess-shim backend) back to the
live tool registry in the host process has **no authentication of its own** — anything that
can connect to the socket can invoke every registered tool. Mitigated by filesystem
permissions and the same-user assumption:
- The socket's containing directory is created `0o700` (`serve_socket()` explicitly `chmod`s
  it past a permissive umask) whenever `ToolHost` creates the directory itself; a
  caller-supplied `socket_dir` that already exists is left untouched (documented choice, not
  an oversight — see `tool_host.py`'s own "Security" docstring paragraph).
- This is a same-machine, same-user security boundary, not a network one: any other local
  process running as the same OS user can still connect. Acceptable for the local-subscription
  deployment profile (`FR-10.1`); revisit before ever exposing the socket path across a
  container/user boundary.
- Socket filenames are kept short (`{uuid4().hex[:8]}.sock`) to stay under the ~104-byte
  `sockaddr_un.sun_path` cap on macOS when `socket_dir` is deeply nested.

### Codex sandbox default when no broker is configured (final fix wave)

`CodexBackend` used to default `sandbox` to `workspace-write` unconditionally (module
docstring's "Approval/sandbox defaults" section) — fine when a `PermissionBroker` actually
gates tool calls, but with no broker configured anywhere (`SessionOptions.permission_broker`
and `TradewindConfig.permission_broker` both unset, the common case — `turn_runner.py`'s
`_AllowAllBroker` fallback then permits every call), `workspace-write` meant unrestricted
filesystem writes with no human-in-the-loop backstop at all. Controller ruling ("disclose AND
safe default"): `CodexBackend._run_turn` now detects that exact case — a duck-typed
`is_default_allow_all` marker on `_AllowAllBroker`, checked via `getattr(ctx.broker, ...)` so
the adapter never has to import `application.turn_runner` itself — and defaults `sandbox` to
`read-only` instead. An explicit `Profile.backend_options["sandbox"]` still always wins,
whichever broker is or isn't configured. See README.md's "Security defaults" section for the
caller-facing summary.

**Claude isolation (0.14).** `Profile.backend_options["isolated"] = True` passes
`setting_sources=[]` (the CLI gets `--setting-sources=`: no user, project or local settings,
so no plugins, hooks, permission rules or CLAUDE.md) and `strict_mcp_config=True`
(`--strict-mcp-config`: only the caller's MCP servers). It does not change what the CLI
reads outside settings sources: managed (enterprise) policy, the login credentials, and its
own memory directory. A non-bool value is refused when the backend is built.

### Claude turn governance findings (claude-agent-sdk 0.2.151, CLI 2.1.258; task 8)

- **engine_auto is not enabled on Claude.** The SDK's `auto` permission mode lets a model
  classifier approve tool calls; `can_use_tool` is "not invoked for tool calls already
  permitted by ... `permission_mode`" (`claude_agent_sdk/types.py:2110-2125`) and
  `set_permission_mode` documents `'auto'` as "A model classifier approves or denies each
  tool call" (`claude_agent_sdk/client.py:294`). Setting it would let caller tools bypass the
  policy gate, so the adapter never sets `permission_mode`; `supports_engine_auto` stays
  `False` for Claude (05 §2.5).
- **Slash commands: prefix rule, not the CLI flag.** The CLI's `--disable-slash-commands`
  ("Disable all skills") still intercepts built-ins: `claude -p --disable-slash-commands
  "/cost"` answered "/cost isn't available in this environment." with `num_turns=0` and no
  model call. So a prompt whose first non-whitespace character is `/` is sent as
  `Message: <prompt>` (05 §5).
- **Process report reads a private PID.** The CLI's PID is reachable only through private
  attributes (`ClaudeSDKClient._transport._process`,
  `_internal/transport/subprocess_cli.py:233,853`); the adapter reads it with one guarded
  accessor, and a unit test fails if an SDK upgrade moves it (then the adapter logs
  "process report unavailable" and the turn runs without a report). The CLI is spawned
  without a new session, so it shares the caller's process group: the process group step
  of 05 §3.4 is skipped and only the tree walk from the CLI is used, which never includes
  the caller or its ancestors.
- **Late engine output after settle reaches the mirror only through reconcile.** The model's
  reply to an injected task-notification turn that arrives after the turn has settled, and
  later `ResultMessage`s read while settling, are not mirrored live; they reach the mirror
  through reconcile at the next turn (the native session id is unchanged within one client
  connection).

### Codex turn governance findings (openai-codex / app-server 0.147.0; task 9)

- **engine_auto = Codex's auto-reviewer.** `permission_mode="engine_auto"` starts or resumes
  the thread with `approvals_reviewer=ApprovalsReviewer.auto_review`
  (`openai_codex/generated/v2_all.py:235-238`; it is the value the SDK's own
  `ApprovalMode.auto_review` maps to, `openai_codex/_approval_mode.py:29-33`) with the
  `workspace-write` sandbox, also when no broker is set. Approval requests that still reach
  the client go through the gate. Without engine_auto nothing changed: `user` reviewer, and
  `read-only` when no broker is configured.
- **Write narrow `shell` / `file_write` rules.** Observe sees only a completed command or file
  change that had no approval request. A broad caller rule such as `shell → ask` therefore
  stops a turn after any sandboxed command Codex ran without asking (e.g. `ls`).
- **A file-change approval request carries no changes.** `FileChangeRequestApprovalParams`
  has only ids, `reason` and `grant_root` (app-server-protocol `v2/item.rs:1521-1535`); core
  emits the item's `item/started` (with its changes) before it asks
  (`core/src/tools/handlers/apply_patch.rs:553`). The adapter takes the changes from that
  start (`ApprovalLedger`, a bounded 2 s wait). The broker still gets today's
  `{"changes": params.get("changes")}`, which is `None` on 0.147.0; the real changes are in
  the `tradewind` action.
- **Confirmed live (2026-11-15, `gpt-5.6-sol`, `read-only` sandbox).**
  `tests/integration/test_codex_governance_live.py` (now in `tests/safety/test_codex_safety.py`), about 30 s for both tests.
  - A `fileChange/requestApproval` found its item's changes. The broker got a `file_write` action with `hello.txt` in
    `changes`, and there was no `missing_critical_field` deny.
  - A command approval reached the broker as a `shell` action. This passed 5 of 6 runs. In the one failure,
    no `shell` action reached the broker. The test did not yet print the turn's items, so the cause is not known
    (the model may not have run the command). The test now prints them on failure.
  - The file-change test passed 2 of 2 runs.
- **`/` prompts are not expanded** by the app-server: `turn/start` maps text input straight
  to core input (`app-server/src/request_processors/turn_processor.rs:512-516`,
  app-server-protocol `v2/turn.rs:328-336`); slash commands are a TUI feature. The prompt is
  sent unchanged.
- **Process report reads a private PID.** The `codex app-server` process is held only in the
  private `CodexClient._proc` (`openai_codex/client.py:222,259`); the adapter reads it with
  one guarded accessor, pinned by a unit test. It is spawned without a new session, so, as
  on Claude, the process group step is skipped and only the tree walk is used.

### Known limits of turn governance (PR 1)

- `in_workspace` on file actions is lexical; symlinks are not resolved.
- Cursor supports none of the governance features (`supports_action_policy`,
  `supports_work_supervisor`, `supports_engine_auto` are all False).
- The Antigravity adapter (`04-antigravity-adapter.md`) was stopped by the owner on 2026-11-15:
  Google's terms do not permit a subscription `agy` as a backend worker. Use Gemini through
  LangChain with an API key.

### Workspace safety suite (ADR-0005; `tests/safety/`)

On-demand only; it is never in `check.sh` or CI. Run it once after every engine upgrade (Claude CLI
through `claude-agent-sdk`, Codex through `openai-codex`) and before a release that changes workspace
safety. It makes real subscription calls with the cheapest models.

```bash
TRADEWIND_RUN_SAFETY=1 timeout 1500 uv run pytest tests/safety -v -rP -m integration
```

`-rP` prints the engine versions of the run. After an upgrade: run the command, compare each row below,
then add a new dated table. A row that changes means the engine changed a fact that the flags or the scrub
depend on (see "What a failure means"). Do not edit a past table.

**Live results, 2026-11-15** (owner-approved; claude-cli 2.1.258 with `claude_agent_sdk` 0.2.151; codex
app-server 0.147.0; models `haiku` and `gpt-5.6-sol`; 78 s in total). Command as above.

| Test | Result | Evidence |
|---|---|---|
| Claude `test_project_hook_runs_on_proceed_not_after_delete` | pass | hook marker present on `proceed`; absent after `delete`; backup made |
| Claude `test_project_allow_rule` | finding, then regression guard (pass) | a project `permissions.allow` rule (`mcp__tradewind__probe_tool`) did NOT bypass `can_use_tool`: the broker was still asked (`['probe_tool']`). The first run failed as "skips `can_use_tool`"; the test now guards against a future bypass |
| Claude `test_env_scrub_keeps_subscription` | pass | control (invalid `ANTHROPIC_API_KEY`, no scrub): "Invalid API key"; the scrubbed run completed on the subscription |
| Claude `test_caller_mcp_tool_reaches_broker` | pass | |
| Codex `test_shell_reaches_broker` | pass | |
| Codex `test_file_write_reaches_broker_with_changes` | pass | |
| Codex `test_env_scrub_keeps_subscription` | pass | control: "401 Unauthorized: Missing bearer or basic authentication" |
| Codex `test_project_config_keys_honored` | honored: yes | project `mcp_servers` started in a temp folder that a per-process `--config` override marked trusted (nothing written to `~/.codex`) |

What the results mean:

- `.claude/settings.json` stays flagged because hooks run in non-interactive mode. The allow-rule bypass did
  not happen on 2.1.258. The guard test fails if a future CLI skips `can_use_tool` for an allow rule.
- `.codex/config.toml` stays flagged: project `mcp_servers` are honored in a trusted project.
- The env scrub is an empty value (`NAME=""`) for both engines, and both treat it as unset. A process the
  engine starts (a hook, an MCP server, a shell command) therefore sees `NAME=""`, not a missing variable.
  This follows from the mechanism; the live suite did not inspect it.
- Not checked live: the Claude `Skill` tool being absent with `tools=[]` (verified in the bundle only), and
  Cursor `.cursor/` configuration (not scanned; no Cursor subscription).

What a failure means: a `proceed` hook that does not run means the file is no longer loaded (the flag may be
too wide); an allow-rule test that fails means the CLI now bypasses the broker (treat `permissions.allow` as
a flagged risk and tell the owner); a scrub test whose control does not show an auth failure is
"inconclusive", not a pass.

**One checkout per concurrent session.** A scan and the engine start are not atomic. A process that writes
into the checkout between them is the owner's own exposure (direct `claude` or `codex` use has the same).
Tradewind adds no lock. Give each concurrent session its own checkout or worktree.

### Env gates for integration/live runs

| Variable | Gates | Notes |
|---|---|---|
| `TRADEWIND_RUN_CLAUDE_INTEGRATION=1` | `tests/conformance/test_claude.py`, `tests/integration/test_claude_live.py` | Requires a real Claude Code subscription login on the machine; real, billed-by-subscription API calls (~40s for the full matrix). |
| `TRADEWIND_RUN_CLAUDE_INTEGRATION=1` (also) | `tests/integration/test_telemetry_live.py` | Two tiny real turns, one with a caller's tool; checks the spans through an in-memory exporter. |
| `TRADEWIND_RUN_CODEX_INTEGRATION=1` | `tests/conformance/test_codex.py` | Requires a real ChatGPT/Codex subscription login; spawns real `codex app-server` subprocesses (~100s for the full matrix). The governance tests moved to `tests/safety/test_codex_safety.py` (gate `TRADEWIND_RUN_SAFETY=1`). |
| `TRADEWIND_RUN_SAFETY=1` | `tests/safety/` (Claude and Codex workspace safety and governance tests) | Real subscription logins for both engines; about 80 s; on demand only, after an engine upgrade. See "Workspace safety suite". |
| `TRADEWIND_RUN_LANGCHAIN_INTEGRATION=1` | `tests/conformance/test_langchain_live.py` | Real Anthropic API calls for structured output (FR-1.3): proves the forced schema-tool call is accepted with caller tools bound. Needs `ANTHROPIC_API_KEY` in the operator's environment (read only from there, never from a file); `claude-haiku-4-5`, `max_tokens=256`, 5 model calls in total. |
| `ANTHROPIC_API_KEY` | `tests/integration/test_langchain_live.py::test_...anthropic` | Real Anthropic API key; ACTIVE — key in git-ignored `.env`, run via `scripts/live-tests.sh`; passed 2026-09-02. |
| `GROQ_API_KEY` | `tests/integration/test_langchain_live.py::test_...groq` | Free-tier Groq key (`console.groq.com`, `ChatGroq`, `openai/gpt-oss-120b`); ACTIVE — key in git-ignored `.env`, run via `scripts/live-tests.sh`; passed 2026-09-02. |
| (none — Cursor) | `tests/conformance/test_cursor.py` | No env gate exists; the module skips unconditionally until a Cursor subscription is available and the skip is removed by hand. |

None of these are read by the Tradewind library itself (NFR-5/FR-10.4: no env reads by the
library) — they are read only by the test files that need real credentials to run.

## Telemetry (FR-13)

Tradewind makes spans and metrics with the OpenTelemetry API. With no SDK they do nothing. Their
instrumentation scope is `tradewind`. `Tradewind` never sets up an SDK by itself. An application that
wants them sent calls `setup_telemetry` once. Do not set another tracer provider: a second one is
a `ConfigError`. Do not set another meter provider: the first one stays, and the SDK writes one
warning ("Overriding of current MeterProvider is not allowed").

`gen_ai.conversation.id` is the Tradewind session id. LangFuse takes it as its session for each span
that has no `langfuse.session.id`, so an application that groups by something else sets
`langfuse.session.id` on every span, the `turn` spans included.

### Set up (`setup_telemetry`)

Install the extra (there is no PyPI release yet): `pip install "tradewind[telemetry] @ git+https://github.com/ianynchen/Tradewind.git"`. Without it,
`setup_telemetry` raises a `ConfigError` that names the extra, but only when an address is set. The
base install has only `opentelemetry-api`.

The settings are the standard variables of OpenTelemetry and LangFuse. Set the ones for each address
you use, before the program starts. An address with no variable gets nothing. With no address at all,
`setup_telemetry` loads no SDK, starts no thread and gives an object that does nothing.

- `OTEL_EXPORTER_OTLP_ENDPOINT` is required for the OTLP address. `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`,
  `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` or `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` alone switches nothing on.
- `LANGFUSE_BASE_URL` is required for LangFuse: LangFuse's own default (the EU cloud) does not apply, and
  `LANGFUSE_HOST` is not read. With one or two of `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY` and
  `LANGFUSE_SECRET_KEY` set, you get one warning that names the missing ones, and LangFuse gets nothing.

| Variable | Value | Where to find it |
|---|---|---|
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` | Fixed. Tradewind sends only this protocol |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | The base address, for example `https://otlp-gateway-prod-eu-west-0.grafana.net/otlp`. No `/v1/traces` at the end | Grafana Cloud: the portal, your stack, **Launch**, the **OpenTelemetry** tile, **Configure**. The host depends on the region of the stack |
| `OTEL_EXPORTER_OTLP_HEADERS` | `Authorization=Basic%20<base64 of instance ID and token>` | The same page. Generate the token there and copy the `Authorization` line. Write `Basic%20`, not `Basic `: a space is not allowed in this variable |
| `OTEL_METRICS_EXPORTER` | `none` | Optional. Switches the metrics off. Not set (or `otlp`): they go to the same address. With another value, for example `prometheus`, no metric is sent |
| `OTEL_METRIC_EXPORT_INTERVAL` | Milliseconds, for example `30000` | Optional. The time between two sends of the metrics. Default: `60000` |
| `OTEL_LOGS_EXPORTER` | `otlp` | Optional. Sends the log lines to the same address |
| `LANGFUSE_BASE_URL` | `https://cloud.langfuse.com` (EU), `https://us.cloud.langfuse.com` (US), `https://jp.cloud.langfuse.com` (Japan), `https://hipaa.cloud.langfuse.com` (HIPAA), or your own server | The region of your LangFuse project |
| `LANGFUSE_PUBLIC_KEY` | The **project ID**, for example `cm0example0project0id` | In the address of the project page: `https://cloud.langfuse.com/project/<project ID>`. LangFuse now gives a secret key only, so the project ID takes the place of the public key |
| `LANGFUSE_SECRET_KEY` | A secret key, `sk-lf-...` | **Project Settings**, **API Keys**, create a key. The permission **Application** is enough. The permission cannot be changed later ([LangFuse RBAC](https://langfuse.com/docs/administration/rbac.md)) |

```sh
export OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf"
export OTEL_EXPORTER_OTLP_ENDPOINT="https://otlp-gateway-prod-eu-west-0.grafana.net/otlp"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic%20MTIzNDU2OmdsY19leGFtcGxl"
export OTEL_LOGS_EXPORTER="otlp"
export LANGFUSE_BASE_URL="https://cloud.langfuse.com"
export LANGFUSE_PUBLIC_KEY="cm0example0project0id"
export LANGFUSE_SECRET_KEY="sk-lf-example"
```

```python
import logging

from tradewind import setup_telemetry

logging.basicConfig(level=logging.INFO)  # first: the setup adds its handler to the root logger
telemetry = setup_telemetry(service_name="my-app", otel_text=False, langfuse_text=False)
try:
    # config = TradewindConfig(..., trace_text=telemetry.text)
    ...  # run the turns
finally:
    telemetry.close(seconds=2)
```

Use `try ... finally`: without `close`, the spans, measurements and lines that wait are lost, also when
a server fails at its start. `close` blocks its thread: call it last, after the turns have ended.

(The test `test_the_runbook_example_sends_to_both_addresses` runs both blocks, with two local
servers in place of the two addresses.)

What each address gets:

| Address | What it gets | Headers and keys |
|---|---|---|
| OTLP (Grafana Cloud or another) | Every span of the process, also those of the application and of its libraries. Not the spans of the `mcp` library: each tool call has a span of ours already. Also every metric of the process (see "Metrics"). With `OTEL_LOGS_EXPORTER=otlp` also the log lines | Only `OTEL_EXPORTER_OTLP_*` |
| LangFuse | The spans that LangFuse's library takes by default: those with a `gen_ai.*` attribute, those of LangFuse's own tracer, and those of known LLM libraries (for example `openinference`, `litellm`, `opentelemetry.instrumentation.openai`). Not the spans of `mcp`. No metric and no log line | Only the LangFuse sign-in. The OTLP headers never go to LangFuse |

Also:

- **Context entries.** Each entry of the OpenTelemetry baggage that the caller sets is copied to each
  span as an attribute, to both addresses. Tradewind does not know which entries exist. Put no secret
  in the baggage. No entry goes on a metric. The baggage does not leave the process: only W3C Trace
  Context is sent in outgoing calls.
- **Text.** `otel_text` and `langfuse_text` (default off) let the text go to that address. With a switch
  off, the address gets no text of Tradewind and no exception text: see "Text and `trace_text`" for
  what goes and what stays. `telemetry.text` is true when an address
  wants text: pass it as `TradewindConfig.trace_text`. With `OTEL_LOGS_EXPORTER=otlp` the text goes to
  the OTLP address in the log lines, also with `otel_text=False`: all lines go out, each with its
  message and, for an exception, its stack trace.
- **Log lines.** Set up `logging` before `setup_telemetry`. A later `logging.basicConfig` does
  nothing, and a later `logging.config.dictConfig` with a `root` entry removes the handler and so
  stops the export of the lines. The lines of OpenTelemetry and LangFuse themselves are not sent. Only
  the lines that reach the root logger go out. Uvicorn's own log config keeps its lines, also the stack
  trace of an unhandled error, away from it: call `logging.basicConfig` and start uvicorn with
  `log_config=None`.
- **LangFuse and cost.** LangFuse's server ignores the model, the tokens and the cost of a span with the
  operation `invoke_agent`. The setup deletes `gen_ai.operation.name` from a generation, in the copy for
  LangFuse only. An application that sends the spans to LangFuse with its own setup sees "no cost"
  and must do the same.
- **Environment, release and sampling.** `LANGFUSE_TRACING_ENVIRONMENT`, `LANGFUSE_RELEASE` and
  `LANGFUSE_SAMPLE_RATE` have no effect on the spans: the library applies them only to a provider that
  it makes itself. Use `OTEL_RESOURCE_ATTRIBUTES="langfuse.environment=production,langfuse.release=1.2"`.
  For a sample rate use `OTEL_TRACES_SAMPLER=parentbased_traceidratio` with `OTEL_TRACES_SAMPLER_ARG`
  (for example `0.1`); it applies to both addresses.
- **LangFuse with `langfuse_text=False`.** `LANGFUSE_TIMEOUT`, `LANGFUSE_OTEL_COMPRESSION`,
  `LANGFUSE_OTEL_TRACES_EXPORT_PATH` and `LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES` have no effect on the
  spans, and the upload of media is off.
- **The keys.** The setup removes each `OTEL_EXPORTER_OTLP_*` and `LANGFUSE_*` variable from
  `os.environ` when it ends, so an engine that starts later cannot read them. Read what you need of
  them before the call.
- **The stop.** `close(seconds)` sends what waits and stops, in at most `seconds`, also for an address
  that refuses or never answers. What is not sent by then is lost, and the process then ends.
  `force_flush` on the global provider does not send the spans that wait for the OTLP address: use
  `close`.
- **Errors.** `ConfigError` for a tracer provider that is already set, and for no extra when an address
  is set (with no address nothing is loaded, so the extra is not needed). Any other error is one
  warning with the type of the error, and the program runs without telemetry. A LangFuse address
  with a key missing is one warning, and LangFuse gets nothing.
  When the setup works, it writes one INFO line that says what is on, for example `telemetry: on: traces to OTLP, metrics to OTLP, log lines to OTLP, traces to LangFuse`. The logger is
  `tradewind.adapters.telemetry_setup`: the line shows only if the application shows INFO, and with the
  log lines on it goes to the OTLP address too.
- **What the SDK writes.** For a failed batch the SDK writes several log lines, not one. A header in
  `OTEL_EXPORTER_OTLP_HEADERS` with a wrong format is written by the SDK to the local log, so it can
  hold a key. Keep that log private until the header is right.

Costs are USD (`tradewind.cost_currency` is on each span with a cost). A turn with no reported
usage or cost has no such attribute. `gen_ai.usage.input_tokens` is input + cache read + cache
write; the `input` of `langfuse.observation.usage_details` does not include the cache.

### Span `turn` (one for each turn that began; a child of the caller's current span)

| Attribute | Value |
|---|---|
| `gen_ai.operation.name` | `invoke_agent` |
| `gen_ai.provider.name` | `anthropic` (claude), `openai` (codex), else the backend name |
| `gen_ai.request.model`, `gen_ai.conversation.id` | model id; session id |
| `tradewind.backend`, `tradewind.turn_id`, `tradewind.effort` | backend name; turn id; effort (when set) |
| `tradewind.status` | `completed`, `failed` or `interrupted` (a turn never ends `cancelled`: no backend tells a cancel from an interrupt) |
| `tradewind.end_reason` | the end reason; `error` for a failed turn |
| `gen_ai.usage.input_tokens`, `.output_tokens`, `.cache_read.input_tokens`, `.cache_creation.input_tokens` | when usage is reported |
| `gen_ai.usage.cost`, `tradewind.cost_currency` | USD; when a cost is reported |
| `langfuse.observation.type` | `generation` |
| `langfuse.observation.usage_details`, `.cost_details` | JSON for Langfuse; only when usage / cost is reported |

A failed turn has span status ERROR with no description.

### Span `tool: <name>` (one for each tool call; a child of its turn span)

| Attribute | Value |
|---|---|
| `gen_ai.operation.name`, `gen_ai.tool.name` | `execute_tool`; the tool name |
| `langfuse.observation.type` | `tool` |
| `tradewind.is_error` | true or false, when the call ended with a result |
| `tradewind.denied` | true for a denied call of a caller's tool (a zero-length span). An engine's own tool that was denied has only `tradewind.is_error` |

A caller's tool is current inside its handler, so a span that the handler makes is a child of the
tool span. The tools of a Codex engine (command, file change, web search) come as one
finished item: their spans have zero length. Cursor gives the call and its result together, so
its spans are near zero length. A call that the engine refused before the handler
also has a zero-length span.

### Metrics

The setup sends every metric of the process to the OTLP address: the two below, and those that the
libraries of the application make with OpenTelemetry (for example FastAPI's
`http.server.request.duration`). LangFuse gets none. Names, units and buckets are the standard's
([GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai)).

Both metrics are histograms in seconds. A histogram gives three numbers: how many, how slow (for example,
95 of 100 turns are faster than 40 s), and how many failed. **The count of the errors is the count of the
measurements that have `error.type`;** there is no error counter.

| Metric | Attribute | Possible values |
|---|---|---|
| `gen_ai.invoke_agent.duration`: each turn that began | `gen_ai.operation.name` | `invoke_agent` |
| | `gen_ai.provider.name` | `anthropic` (claude), `openai` (codex), `cursor`, `langchain` |
| | `gen_ai.request.model` | The model id of the profile |
| | `tradewind.end_reason` | `end_turn`, `max_tokens`, `max_tool_rounds`, `interrupted`, `timeout`, `broker_terminated`; `error` for a failed turn |
| | `error.type` | `_OTHER` for a failed turn; else the attribute is not there |
| `gen_ai.execute_tool.duration`: each tool call | `gen_ai.tool.name` | The name of the tool |
| | `error.type` | `_OTHER` for a call that failed; `denied` for a denied call of a caller's tool; else the attribute is not there |

What to know when you read them:

- **A turn that reached its time limit is not an error.** It has `tradewind.end_reason` = `timeout` and no
  `error.type`. Count the two values together if you want both.
- **A cancelled or abandoned turn counts as failed.** Only a stop through `interrupt` gives `interrupted`.
  When a server stops with open turns, or an application cancels the task of a turn, each of them has
  `tradewind.end_reason` = `error` and `error.type` = `_OTHER`. So a restart can show as a few errors.
- **The duration of a turn includes the time that it waits for a person,** for example for the answer to a
  permission question. The time limit of the turn stops in that time, the metric does not.
- **A denied tool of the engine looks like a failed one.** When the permission rules refuse a tool of the
  engine itself (for example Claude's `Bash`), its `error.type` is `_OTHER`. Only the caller's own
  tools give `denied`.
- **Codex's own tools count with 0 seconds** (command, file change, web search): Codex reports them only
  when they end. Their count and their errors are right, their latency is not. A Cursor tool is near 0
  seconds, and a call that was denied or refused before it started has 0 seconds.
- **From a number to its trace.** A histogram carries example traces (exemplars): the trace id and the span
  id of a measurement. The SDK keeps one for each bucket of a series, the last one, so not each turn has
  its example. A trace that the sampler left out is never an example.
- **No id and no text is an attribute:** each different value would be a new series. The ids are on the spans.
- **Sum over the instances.** The SDK gives each start of the process a new `service.instance.id`, which a
  server such as Grafana Cloud can make a label. A graph over a restart must sum over it. For the same
  reason the first failure after a start can be missing from `increase(...)`: its series starts with the
  value 1, and Prometheus sees no step from 0.
- **When the address is down, the counts are not lost:** they go out in full when it is back, if the
  process still runs. The example traces of that time are lost.
- **The SDK's own metrics are off.** `OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED=true` switches on the metrics
  that the SDK makes about its queues and exporters (`otel.sdk.*`).

### Text and `trace_text`

`TradewindConfig.trace_text` is false by default: no text is on any span. When true, the text is
put only in the attributes of `tradewind.TEXT_ATTRIBUTES`:
`langfuse.observation.input` (system prompt and prompt of a turn; input of a tool),
`langfuse.observation.output` (answer or structured output; result of a tool, or the reason of a denied call) and
`tradewind.error` (error text of a failed turn).

`setup_telemetry` takes the text off for an address whose switch is off. It sends a copy of each span
with no `TEXT_ATTRIBUTES`, no `error.message`, no status description, no event except the type of an
exception, and no attribute of a link. The same holds for LangFuse. An attribute that the
application or another library sets and that holds text, for example `db.query.text`, stays: this
removes only the names above, and the texts of exceptions.

An application that sets up its own exporters (no `setup_telemetry`) does this itself, for an
exporter that must not get text. Ended spans are shared by all exporters: change a copy, never the
span. It also removes the events and the status description of the spans of the `mcp` library, which
can hold exception text and are not in `TEXT_ATTRIBUTES`.

### Log line of a turn

Each turn that began writes one INFO record on `tradewind.application.turn_runner`, message
`turn ended: <status>`, with these `extra` fields: `session_id`, `turn_id`, `backend`, `model`,
`status`, `end_reason`, `duration_s` (monotonic seconds from the start of the turn),
`tokens_input`, `tokens_output`, `tokens_cache_read`, `tokens_cache_write`, `cost_usd`. Tokens and
cost are None when the backend reported none. It never holds text, also not the error text of a
failed turn, and it is written also when the turn span could not be made.

Live check: `TRADEWIND_RUN_CLAUDE_INTEGRATION=1 uv run pytest -m integration
tests/integration/test_telemetry_live.py` (a few tiny turns on the Claude subscription).

## Lessons

- **A conformance scenario written against one fake model silently encodes that model's
  quirks as the spec.** `matrix.py`'s original exact-history-list assertions
  (`single_turn_text`/`resume_continues_context`/`history_flat_and_tree`) were only ever
  validated against langchain's `_ScriptedChatModel`, which never emits a `kind="thinking"`
  item — so they broke against every real model (Claude's `claude_code` preset emits thinking
  blocks on nearly every turn). Generalized in task 11 to invariant-based assertions (prompt
  present, exactly one assistant reply, ordering) with a `_non_thinking()` filter, instead of
  an exact item list. Write conformance scenarios against invariants from the start when more
  than one real backend will exercise them.
- **A tool schema with no `properties` is technically valid JSON Schema but tells a real model
  nothing about parameter shape.** `{"type": "object"}` alone let both the Claude adapter's own
  schema-normalization bug (task 10 fix round 1: bare `{"type": "object"}` got reinterpreted by
  the SDK's shorthand-detection as a parameter literally named `type`) and plain model
  guessing (string `"1"` instead of int `1`) hide behind "the model complied roughly." Real
  `properties` with typed fields removes an entire class of live-conformance false failures.
- **A single shared instance-attribute for "the last native id this backend saw" leaks across
  sessions.** `ClaudeBackend` originally kept `last_native_session_id` as one attribute on an
  adapter instance that `Tradewind._resolve_backend` caches and reuses across every session on
  a profile — session A's native id could get written onto session B's row if B failed before
  producing its own result. Fixed by keying a dict on tradewind `session_id` and popping
  (never just reading) the entry, so a value is consumed exactly once by the turn that produced
  it. Any "last thing this backend instance saw" state needs to be scoped per session, not per
  adapter instance, the moment the adapter instance is shared/cached.
- **Two ids that look interchangeable (a live-stream item id vs. a transcript-read item id for
  the same logical item) are not the same value just because both are called `id`.** Confirmed
  on Codex (task 14): assuming they were the same, as `ClaudeBackend`'s own precedent correctly
  assumes for its two id sources, caused unbounded history duplication the first time a session
  reconciled. Verify id-scheme identity empirically before reusing a cross-adapter assumption,
  even one that held for a different adapter.
- **A per-turn subprocess-shim adapter (Codex) needs its own broker gate at the point tool
  calls actually arrive**, not just relayed through the approval-event bridge. Codex's shim
  path auto-accepts every call to tradewind's own MCP shim server (by design — `ToolHost.call()`
  gates authoritatively a moment later over the socket), but that division of labor initially
  meant a denied call produced a correct error result with **no `PermissionRequested` event**
  anywhere (FR-4.1 violation, task 14 fix round 1). Any adapter with more than one path a tool
  call can take to the model needs an explicit audit of "does every path that can deny still
  emit the event," not just "does the happy path."
- **The rules-file/fold system-prompt emulation for a backend without native system-prompt
  support must know which turn it's on.** Cursor's original wiring (task 15 fix round 1) reused
  one `prompt` variable for both what got persisted to the mirror and what the backend
  received, so the `[Instructions]/[Task]` fold wrapper got written into session history as if
  the caller had typed it, and re-applied on every turn instead of only the first. Fixed by
  keeping two variables (`backend_prompt` vs. the caller's original `prompt`) and gating the
  fold on `is_first_turn`. Emulation logic that touches what gets sent to a backend must never
  share a variable with what gets persisted as the caller's own words.
- **`requires-python` metadata gates downstream resolvers on the declared *range*, not the
  interpreter actually in use.** Sextant (declares `>=3.12`, runs 3.14) could not resolve
  tradewind at `>=3.13` even though every interpreter involved satisfied it — uv resolves for
  the whole declared range. Confirmed the floor was pure metadata: no 3.13-only construct in
  source, deps resolve on 3.12, and the full suite + mypy strict + ruff + import-linter pass
  on 3.12 unchanged. Keep the floor as low as the code actually needs, and when changing it,
  update `pyproject.toml` (`requires-python`, mypy `python_version`, ruff `target-version`),
  `uv.lock`, README, and ARCHITECTURE §6 together.
- **P-7 CLOSED (Phase 4)** — and one design lesson from it: the REPLAY preamble is a
  DETERMINISTIC rendering (serialize the compacted view, budget-capped) rather than a
  model-generated summary — zero billing, unit-testable, no summarizer-model
  dependency on SDK-only profiles, and it composes with existing compaction
  checkpoints for free. Codex's reactive degrade uses a worker→loop request/reply
  queue pair so the replay prompt is built LAZILY on the event loop (zero mirror
  reads on healthy turns) without relaunching the worker thread and disturbing its
  cleanup finally.
- **Automated string-replaces anchored on comments are fragile across formatter
  runs** (Phase 3): the langchain terminate-break block silently failed to insert
  because its anchor comment had been re-wrapped since Phase 1 — the script printed
  success (other replacements matched) and only the behavior test caught the hole.
  After any scripted multi-replacement, grep for EACH inserted marker, not just
  exit status.
- **FR-4.4 shim-socket limitation (recorded, not silent):** a broker
  `Denial(terminate=True)` on codex's in-process-tool path (ToolHost over the unix
  socket) delivers the deny + reason but cannot end the turn — ToolHost has no
  handle to interrupt. The approval-handler paths (exec/patch/external MCP) do
  terminate. Revisit if sextant needs socket-path terminate.
- **Phase-2c LIVE VALIDATION PASSED (2026-09-03)** — the first real-model exercise of
  compaction, and the "prompt quality unproven" caveat from the Phase-1 report is
  RESOLVED. Setup: haiku (`claude-haiku-4-5`) with declared `context_window=3000`
  (the cheap-window trick), reserve 700 / keep_recent 400, 10 fact-bearing turns of
  ~400 tokens each (`tests/integration/test_compaction_live.py`, gated, re-runnable
  via `scripts/live-tests.sh`). Evidence: TWO chained compaction records (both
  structured `##` checkpoints, ~0.9–1.1k chars); the trigger fired at threshold on
  provider-reported numbers both times (context 2017→trip at est. 2390→1096 after;
  regrow 1893→trip→1186) — **no calibration change needed**; the memory probe
  recalled fact #1's codeword EXACTLY after it had been summarized away through two
  chained checkpoints; `tw.usage()` on live traffic: turns $0.0152 + summarizer
  $0.0063, disjoint. Whole run ≈ $0.022.
- **Codex cost-mapping assumption VERIFIED live (2026-09-03)** — two real codex turns:
  `cached_input_tokens ⊆ input_tokens` held on both (4352≤15956, then 19968≤36250
  with the cache warming turn-over-turn), and `total_tokens = input + output` with
  reasoning a subset of output. The FR-10.5 mapping (`input − cached` at input rate,
  `cached` at cache-read rate) stands as written. Checked live again 2026-12-24:
  `token_usage.total` of `thread/tokenUsage/updated` is the THREAD's total (so the 36250 above
  was the sum of both turns), `last` is the last model call, and a resumed thread first repeats
  the previous turn's note. The usage of a turn is its last `total` minus (its first `total` minus
  its first `last`), from the notes with the turn's own native id (`_TurnUsage`).
- **`turn_usages()[-1]` during a turn is the turn ITSELF** — the runner opens the
  turn row before fetching, so the trigger upgrade initially read its own empty
  in-progress row instead of the last finished turn. Filter `status != "in_progress"`
  when "last turn" means "last FINISHED turn"; caught by the trigger test.
- **An accuracy upgrade can 'break' tests that depended on the old inaccuracy** —
  the provider-usage trigger stopped a rollup test's compaction from firing because
  the reported 40 tokens (correct) replaced a chars/4 estimate of ~101 (conservative
  overcount). When replacing an estimate with ground truth, audit every test that
  relied on the estimate's bias, and re-tune scenarios rather than loosening asserts.
- **Split turns keep eating scripted responses** (third occurrence): the overflow
  tests' 2-row single-turn history forced the split-turn path and its second
  summarizer call consumed the scripted 'recovered' response. The lesson is now a
  checklist item: any compaction-adjacent scripted test budgets summarizer calls
  FIRST (split turn = two), then turn replies.
- **When strict mypy blocks a content-dict read in the application layer, the read
  usually belongs in the domain** — `tw.usage()`'s summarizer extraction tripped
  `disallow_any_expr` in client.py; moving it to `domain/compaction.summarizer_spend`
  (where record semantics live, under the domain's documented relaxation) was better
  layering, not just a type-checker dodge.
- **Scripted-fake compaction tests must budget a response per SUMMARIZER call, and
  `FakeMessagesListChatModel` cycles its list** — the first Phase-1 integration tests
  under-provisioned: an unexpected split-turn cut consumed a second summarizer response,
  the fake wrapped around, and turn replies shifted by two. When a test's fake serves
  multiple consumers (turn loop + summarizer), count the calls per path (a split turn
  costs TWO) and script exact-length messages so the chars/4 trigger fires on the
  intended turn only.
- **FR numbering slipped a THIRD time** (FR-10.5 inserted above FR-10.4) — the grep
  habit exists but the insertion-anchor habit doesn't: anchor the Edit on the LAST
  existing bullet of the section, not the section header or the following heading.
- **`append_message`'s returned seq is a free "is this the session's first turn"
  oracle** — the prompt landing at seq 1 IS the empty-history fact, so FR-9.3's
  lazy loading could drop the eager whole-history read the R-1 emulation used to
  justify. When a read exists only to answer a yes/no question, look for a write
  that already returns the answer.
- **The Unreleased section of CHANGELOG.md silently accumulated four shipped
  versions** (0.2.0–0.5.0 all bumped pyproject without rolling the changelog) —
  caught while adding FR-9.3's entry. When bumping, roll `[Unreleased]` into a
  dated `[x.y.z]` section in the same commit; nothing enforces this, so it is a
  checklist discipline (now also a DoD reminder via this note).
- **Never hold an anyio `CancelScope` (or task group) open across a `yield` in an
  async generator.** `LangchainBackend.run`'s `with scope: async for ...: yield`
  passed every in-repo test yet failed sextant's first real integration: a consumer
  that abandons the stream (e.g. `Session.run` raising on `TurnFailed`) leaves the
  generator to asyncio's async-generator finalizer, which delivers `GeneratorExit`
  from ITS OWN task — the scope then exits in a task it wasn't entered in. The safe
  shape: run the work in a dedicated task that owns the scope end-to-end, stream
  events out through a memory channel; an anyio task group is NOT a fix (it is
  itself a scope across the yields). Regression-locked by
  `test_run_survives_being_closed_from_a_different_task` (proved failing pre-fix).
- **A `TurnFailed` whose error is `str(exc)` is only as good as the exception's
  message** — `str(NotImplementedError())` is empty, so `bind_tools` on a model
  without tool support produced `TurnFailed("")`. When wrapping third-party raises
  into event errors, catch the specific case and write the message yourself (§9).
- **Scripting langchain fakes: `GenericFakeChatModel` cannot script tool-call
  turns** — it streams by splitting message *content*, so a content-empty
  tool-call message yields zero chunks ("No generation chunks were returned"),
  and it has no `bind_tools`. Use `FakeMessagesListChatModel` (invoke-based; the
  whole message, tool_calls included, arrives as one chunk) subclassed with a
  no-op `bind_tools` returning `self` — the repo's `_ScriptedChatModel` pattern.
- **Never batch-rewrite code with a bare-substring regex.** The `StoreConfig`
  migration's `re.sub("StoreConfig, ", ...)` also matched *inside*
  `NativeStoreConfig, ` — producing `NativeTradewindConfig` imports and
  `native_config: Nativeevents:` signatures across six test files. Use word
  boundaries (`\bStoreConfig\b`) or AST-aware edits, and always run the suite
  immediately after a mechanical rewrite (which is what caught it).
- **`sqlite3` `":memory:"` + a single-connection store = a free ephemeral
  `SessionStorePort`.** `SqliteSessionStore` holds one connection for its
  lifetime, so `SqliteSessionStore(":memory:")` is a complete in-memory
  implementation (FR-5.7/ADR-0001) — no new store class, per-instance
  isolation guaranteed by sqlite's per-connection memory databases
  (test-locked by `test_two_ephemeral_instances_never_share_sessions`).
- **`__version__` in `__init__.py` drifts silently from `pyproject.toml`** —
  it sat at 0.1.0 through two confirmed bumps because nothing checks the two
  agree. Caught while touching the file for ADR-0001. When bumping, grep for
  the version string repo-wide; a follow-up could assert equality in a test.
- **Check a spec's numbering before citing a new requirement id.** FR-6.5's first draft
  cited "FR-6.3" in fourteen code comments — but FR-6.3 already existed (native-store
  durability); grep REQUIREMENTS.md for the id before writing it into code. Caught
  before commit this time.
- **A "reserved" enum member needs an emitter or a definition before it spreads to new
  contracts.** `TurnStatus`'s `"cancelled"` has neither: no backend distinguishes cancel
  from interrupt (each SDK has exactly one abort primitive — claude `interrupt()`,
  codex `TurnInterruptRequest`, cursor `run.cancel()` — and the runner normalizes all of
  them to `"interrupted"`, including cursor's own wire word "cancelled"). `EndReason`
  (FR-6.5) therefore deliberately does NOT mirror it; user-confirmed 2026-09-02. Open
  follow-up: decide whether `TurnStatus."cancelled"` gets defined semantics or is
  dropped at the next breaking rev.
- **The claude CLI reports its `max_turns` stop as an *error* result** (`subtype=
  "error_max_turns"`, `is_error=True`, `terminal_reason="max_turns"`). Since tradewind
  only ever sets `max_turns` from the caller's own `max_tool_rounds`, that "error" is the
  caller's requested cap working — `_drive_client` must reclassify it as an honest
  `max_tool_rounds` completion BEFORE the generic `is_error` → `TurnFailed` branch.
- **The bundled claude CLI runs a response's tools BEFORE its `max_turns` check**, so
  `max_turns` cannot be an exact tool-round cap (`max_tool_rounds=0` still ran the first
  response's tools). Tradewind enforces `max_tool_rounds` itself through the permission
  callback (`_CallerRoundCap`: count caller rounds per model response, refuse the first
  call past the cap with an interrupt) and keeps `max_turns` only as a backstop. On a
  schema turn that backstop can fire first — invalid StructuredOutput attempts and the
  CLI's reminder use CLI turns — so a `max_turns` result there is NOT a cap stop: it
  completes as a schema turn without a valid result (`end_turn`, no structured output).
- **RESOLVED (PR #2): the 50ms wall-clock perf test is rewritten as deterministic
  invariants.** Root cause of the flake (three occurrences: twice under local load, once on
  a shared CI runner at 163ms): an absolute stopwatch budget only ~3x above the ~17ms median
  runtime, when scheduler noise alone spans more than that — 58.9ms was observed on an IDLE
  dev machine within 15 runs. A wall clock measures the machine's momentary load, not the
  code. The rewrite asserts what the budget was a proxy for: exactly one SQL statement
  (trace callback), `raw_json` absent from that statement (NFR-1), an index SEARCH not a
  SCAN (`EXPLAIN QUERY PLAN`), plus a 2s catastrophic bound (~100x headroom). Lesson:
  **a perf assertion whose budget is within one order of magnitude of the typical runtime
  on dedicated hardware WILL flake on shared hardware — assert the mechanism (statement
  count, plan, selected columns), keep wall-clock only as a catastrophic bound.** The
  `perf` pytest marker is now unused; kept for future genuine benchmarks.
- `CHANGELOG.md` started and first version bump applied (0.1.0 → 0.2.0, user-confirmed) with
  the 3.12-floor change — the flag in the bullet below is resolved; versioning now follows
  GUIDELINES §11 as written. `PROJECT.md` still absent.
- No `CHANGELOG.md`/`PROJECT.md`/version bump exist in this repo as of phase 1 close-out
  (confirmed absent since task 9, unchanged through task 16) — GUIDELINES §5/§11 name them as
  house conventions; flagged again here in case phase 2 wants them started, matching the
  precedent every task report through 15 already recorded rather than introducing them
  unilaterally at close-out.
- **Each `:memory:` SQLite connection is a PRIVATE database.** Verified while
  adopting yoyo (ADR-0003): yoyo opens its own connection, so pointing it at
  the ephemeral store would have migrated a throwaway database while the
  store's own connection saw nothing — a silent no-op, not an error. Any tool
  that "connects to the database by URI" is incompatible with an in-memory
  store held open by someone else's connection; it must be handed the
  connection, or the work must be done directly on it.
- **A shared migration-bookkeeping table fails SILENTLY, not loudly.** yoyo
  keys migrations by filename-derived id, so two libraries co-embedded in one
  service, sharing `_yoyo_migrations` and both shipping `0001_schema`, would
  make the second one SKIP its own migration and report success — surfacing
  much later as `no such table`. Namespace migration ids and name the
  bookkeeping table per-library; on Postgres, scope everything to an owned
  schema via `search_path` (only `_yoyo_migrations` is renameable — `_yoyo_log`,
  `yoyo_lock`, `_yoyo_version` are fixed class attributes).
- **Ownership and execution are different questions.** An early framing in
  this repo's discussion held that the embedding service should apply
  tradewind's migrations because tradewind is a library. That conflated *who
  owns the schema* (tradewind) with *who runs the DDL* (also tradewind, inside
  the repository the host grants). `binnacle` had already solved this as a
  library; check sibling projects for precedent before designing from first
  principles.
- **yoyo 9.0.0 emits a `DeprecationWarning`** on Python ≥3.12 for sqlite's
  default datetime adapter (its own `backends/base.py`). Cosmetic today and
  harmless on the supported 3.12/3.13 floors, but it is a removal candidate in
  a future Python — revisit if the floor rises.
- **A vendored JS bundle can settle a question the typed Python API cannot.**
  Cursor's `SummaryStartedUpdate`/`SummaryUpdate`/`SummaryCompletedUpdate`
  looked like "a summary of the work done"; the Python types say nothing either
  way. Reading the vendored `@cursor/sdk` bundle settled it: its persisted
  conversation model carries `summary`, `summary_archive(s)`,
  `self_summary_count` and `message_count_at_last_compaction` in ONE message,
  and the SDK filters these three events out of the conversation delta flow --
  so summary IS cursor's compaction. When a wrapper SDK is too thin to answer a
  semantic question, the bundled implementation underneath usually can.
- **A thin wrapper SDK can silently drop wire fields.** Cursor's
  `summary-completed` carries `hookMessage` and `failed` on the wire, but the
  Python parser builds `SummaryCompletedUpdate(type=...)` and discards the
  payload -- so compaction success/failure is unreachable without going behind
  the SDK. Check the wire form before promising a field to callers.
- **Ask what the observer cannot derive.** The first design for the engine
  compaction record carried `source` ("tradewind"/"engine") and `backend`.
  Both restate what the caller already holds: with `session.stream()` you know
  the session, with `tw.history(session_id)` you queried by it, so the profile
  and backend follow. Dropping them also kept the langchain record's shape
  byte-identical, so `CONTENT_SHAPE_VERSION` needed no bump and no shape
  migration -- a field you do not add is a migration you do not write.
