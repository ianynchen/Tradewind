# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `BuiltinTools.allow_unix_sockets` (default empty; MERIDIAN-158): absolute paths of Unix sockets that a
  sandboxed command may use. The Claude backend sets the sandbox's `network.allowUnixSockets`. macOS only.
  The socket of a service can give a command all rights of that service.

### Fixed
- `ToolHost` also removes the temporary folder that it made for its socket (MERIDIAN-290). Before, each Codex
  turn left one empty `tradewind-tp-*` folder. After a cancel from an anyio scope around the turn, the socket
  file stayed too. A `socket_dir` of the caller stays.
- `setup_telemetry` gives `db.client.operation.duration` the buckets of the standard, 0.001 to 10 s
  (MERIDIAN-255). The database packages of OpenTelemetry for Python do not set them, so each query was
  in the bucket 0 to 5 s and its 95% value was 4.75 s. The counts were right.
- A Cursor call of a caller's tool is stored as `tool_use` with the tool's name and arguments. Before,
  the stored name was `mcp` and the input held the bridge's wrapper (`providerIdentifier`, `toolName`).
- An abandoned turn (a `break` out of `Session.stream()`) closes the engine stream of the Claude,
  Codex and Cursor adapters at once. Before, the close came later from the event loop, so the
  engine's interrupt could come after the caller had moved on.
- `Session.run()` ends the turn before it raises `TurnExecutionFailed`. Before, the turn was
  finalized later, so a caller that ran a new turn at once could get `TurnInProgress`.
- The usage and the computed cost of a Codex turn are those of the turn. Before, the adapter used
  `token_usage.total`, which is the total of the thread, so each later turn of a session counted
  all earlier turns again. Costs already saved are not corrected. A Codex turn that is
  interrupted, stopped or failed reports no tokens, so they are in no turn.
- `TurnResult.cost_usd` of a Claude turn is the cost of the turn. Before, it was the running total
  of the native session, so `Tradewind.usage()` counted money twice. The total is saved in the
  session's `native_meta`. Costs already saved are not corrected. The first Claude turn after the
  update of a session that exists already still has the whole total, once.
- The first open of a session store file asks no name server. Before, yoyo looked the host name up
  once for each migration, so on a machine whose reverse DNS does not answer the first open took
  106 s. yoyo's own log table (`_yoyo_log`) now stays empty; `_tradewind_yoyo_migrations` still
  records which migrations are applied, and when.
- A session store opens at a path that holds `#`, `?` or a `%` escape. Before, the migrations went
  to another file.
- The model silence limit counts from the end of the last work item when that is later than the last
  model signal. Before, a tool call longer than `model_silence_timeout_s` (300 s) ended the turn as
  `interrupted (timeout)` at the moment the tool finished.

### Changed
- `SessionStorePort` has a new method, `set_native_meta(session_id, meta)`; a caller's own store
  must add it. `rehome_native` to another native session id now clears `native_meta`.
  `Capabilities` has a new flag, `reports_running_cost` (default false).
- The version comes from the git tag (hatch-vcs): the commit tagged `v0.17.0` builds as `0.17.0`,
  a later commit as a `.devN` version, and `tradewind.__version__` reads the installed version.
  A release is only a pushed tag `v` + a semantic version on `main`; no file holds the version, and
  the release notes are generated from the PRs merged since the previous tag.

### Added
- `BuiltinTools.sandbox_writable` (default none): paths or glob patterns that a sandboxed command may
  write and the file tools may not (MERIDIAN-278). `writable` opens a folder to both.
- `BuiltinTools.allow_certificate_service` (default false): the Claude backend sets the sandbox's
  `enableWeakerNetworkIsolation`, so a sandboxed command can use the macOS certificate service. .NET
  needs it to download packages (a live check showed that the TLS connection fails without it).
- Two standard OpenTelemetry metrics: `gen_ai.invoke_agent.duration` for each turn and
  `gen_ai.execute_tool.duration` for each tool call, in seconds, with `error.type` on those that failed
  and the trace of the turn as example. No id and no text is an attribute. With no SDK they do nothing.
  `setup_telemetry` sends them, and every other metric of the process, to the OTLP address each 60 s
  and at `close`. **They are on when `OTEL_EXPORTER_OTLP_ENDPOINT` is set;** `OTEL_METRICS_EXPORTER=none`
  switches them off. LangFuse gets none. See `docs/RUNBOOK.md` "Metrics".
- `setup_telemetry(service_name=, otel_text=, langfuse_text=)` and `Telemetry` (with the extra
  `tradewind[telemetry]`): an application calls it once to send the spans to an OTLP address (for
  example Grafana Cloud) and to LangFuse, and with `OTEL_LOGS_EXPORTER=otlp` the log lines to the OTLP
  address. It uses the standard OpenTelemetry and LangFuse packages and the standard variables, copies
  the context entries to each span, and removes the keys from `os.environ`. Text goes to an address
  only with its switch on; the log lines are the exception: with `OTEL_LOGS_EXPORTER=otlp` all lines
  go out with their text, also with `otel_text=False`. `Telemetry.close(seconds)` ends within `seconds`. Tradewind never calls it.
  See `docs/RUNBOOK.md` "Telemetry".
- Telemetry with the OpenTelemetry API (`opentelemetry-api`): one `turn` span for each turn and one
  `tool: <name>` span for each tool call, with tokens, cost (USD), status and end reason. With no
  SDK set up in the application the spans do nothing. `Tradewind` sets up no SDK by itself.
  `TradewindConfig.trace_text` (default false) puts the text of a turn on the spans, only in the
  attributes of `TEXT_ATTRIBUTES`; an application removes those attributes for an exporter that
  must not see text. Each turn also writes one INFO log line `turn ended: <status>` (logger
  `tradewind.application.turn_runner`) with ids, outcome, `duration_s`, tokens and `cost_usd`,
  and never text. See `docs/RUNBOOK.md` "Telemetry".
- `BuiltinTools.allow_local_binding` (default false): the Claude backend sets the sandbox's
  `network.allowLocalBinding`, so a sandboxed command can listen on a local port. Gradle needs it
  for its file locks (a live check showed `SocketException: Operation not permitted` without it).
- `SessionOptions.builtin` (`BuiltinTools`): a session turns on the Claude Code engine's own file
  and shell tools (`Read`, `Edit`, `Write`, `Glob`, `Grep`, `Bash`) in its Bash sandbox, with every
  call through the policy gate as a `shell`, `file_read` or `file_write` action. The setting names
  the writable folders, the `deny_read` paths, the allowed network domains and the environment
  variables the engine keeps. It is stored with the session, so a bare `resume` keeps it. The
  runner refuses it on a backend without `Capabilities.supports_builtin_tools` and without a `cwd`;
  the Claude backend offers it, on a subscription profile only. Its floor rule
  `floor.builtin_write_outside` denies a write outside the writable folders and in `.git`. See
  `docs/components/08-builtin-tools.md` and ADR-0007. The runner also checks that the session
  row's `cwd` is set, absolute and equal to the options' `cwd`.
- The Claude backend passes `ModelSpec.effort` to the SDK (`ClaudeAgentOptions.effort`); before,
  the setting was ignored and every Claude session ran at the SDK's default effort. `EffortLevel`
  also takes `"max"`, the SDK's highest level; the Codex backend, whose highest level is `"xhigh"`,
  maps `"max"` to `"xhigh"`.
- A release workflow (`.github/workflows/release.yml`): a pushed tag `v` + a semantic version on
  `main` (for example `v0.16.3`) makes a GitHub release named `0.16.3`, with the version's
  CHANGELOG section as its notes and the wheel and sdist attached. `scripts/release-check.sh`
  first checks the tag, that its commit is on `main`, and that `pyproject.toml` and
  `tradewind.__version__` hold that version; a failed check releases nothing.

## [0.16.2] - 2026-11-28

### Changed
- `claude-agent-sdk` is now 0.2.189 (was 0.2.151). It bundles Claude Code 2.1.332. The old
  2.1.258 refused `claude-opus-5-5` ("version 2.1.280 or newer is required"), so a Claude
  session on Opus 5.5 failed before its first turn.

## [0.16.1] - 2026-11-23

### Fixed
- A `fetch_url` action of Tradewind's fetch tool now has the URL as its `summary`, as Codex's
  `openPage` and `findInPage` already do. Before, the summary was the tool's name
  (`tradewind_fetch_url`), so a recorded decision (`record=True`) did not show which URL the
  call fetched. A call with no usable URL keeps the tool's name.

## [0.16.0] - 2026-11-23

### Added

- Web access, slice 2 (`docs/components/07-web-access.md`):
  - `TurnContext.web` passes the session's web setting to the backend.
  - Claude: `web_search="gated"` (its own `WebSearch`, on only when `web.search`; each call is gated as `web_search` with its `query`; a call with no usable query is a missing critical field) and `fetch_url="gated"` (`tradewind_fetch_url`).
  - Codex: `web_search="observed"` (each completed web item is observed: a search is `web_search`, one action per query in order; `openPage` and `findInPage` are `fetch_url`; the first stop ends the turn) and `fetch_url="gated"` (through the shim). No web setting passes nothing (Codex keeps its default search); `web.search` on sets `web_search="live"`; a web setting with search off sets `"disabled"`. A Codex session that searches needs `fetch=True` too.
  - LangChain: `web_search=None`, `fetch_url="gated"`. Cursor: `None` for both.
  - Live tests: `tests/integration/test_web_live.py` (`TRADEWIND_RUN_WEB_INTEGRATION=1`).

### Fixed

- The fetch tool verifies TLS with certifi's CA bundle. The default trust store failed on macOS ("unable to get local issuer certificate").

### Changed

- `certifi` is now a declared dependency.

## [0.15.0] - 2026-11-22

### Added

- Web access, slice 1 (ADR-0006, `docs/components/07-web-access.md`):
  - `SessionOptions.web = WebAccess(search=..., fetch=..., observed=False)`, with `WebAccess` and `WebMode` exported from `tradewind`. It is part of the session snapshot. `None` (the default) changes nothing on any backend.
  - `Capabilities.web_search` and `Capabilities.fetch_url` (`"gated"`, `"observed"` or `None`). A web setting that the backend cannot serve, or an observed kind without `observed=True`, raises `Unsupported`; any web setting on a backend without action policy (Cursor) raises `Unsupported`.
  - A floor rule for each kind, built from the setting: `web_search` is denied unless `web.search` is on, `fetch_url` unless `web.fetch` is on. No caller rule can loosen it.
  - `tradewind_fetch_url`, Tradewind's own fetch tool (standard library only; `http` and `https`; no redirects; time and size limits; text, JSON and XML only), served when `web.fetch` is on. A caller tool with the same name raises `ConfigError`. One shared mapper classifies it as the `fetch_url` action kind.
  - Codex `web_search` records also hold the `action` and the `queries`.
  - `Tradewind.capabilities(profile=None)`: the capabilities of a profile's backend, with no session and no network call. An unknown profile raises `ConfigError`.
- Every backend's `web_search` and `fetch_url` are still `None`: slice 2 turns on Claude's gated search and Codex's observed search. So a session with a web setting raises `Unsupported` today.

## [0.14.0] - 2026-11-16

### Added

- Claude isolation: `Profile.backend_options["isolated"] = True` starts Claude with `setting_sources=[]` (the SDK's isolation mode: no user, project or local settings, so none of their plugins, hooks or permission rules) and `strict_mcp_config=True` (only the caller's MCP servers; the user's own servers in `~/.claude.json` are not loaded). Built-in tools stay off as before. Default `False`: nothing changes. A value that is not a bool is refused when the backend is built. For callers whose agents must not reach the user's files or tools (Meridian DEC-0018).

## [0.13.0] - 2026-11-15

### Added

- Workspace safety (ADR-0005, `docs/components/06-workspace-safety.md`; FR-12, NFR-7, NFR-8):
  - `session.scan_customizations()`, `CustomizationDecision` and the `customizations=` keyword on `run`, `stream` and `spawn`. Claude flags `.claude/settings.json`, `.claude/settings.local.json`, `.claude/hooks/**` and `.mcp.json`; Codex flags `.codex/config.toml` and `.codex/rules/**` (exec policies). Cursor's `.cursor/` is not checked. `CustomizationDecision` takes keywords only: `CustomizationDecision(action=..., fingerprint=...)`.
  - `TradewindConfig.customization_backup_dir` (where `delete` backs files up; required for `delete`).
  - `TurnResult.engine_version`.
  - `Backend.customization_patterns()`, `Backend.auth_env_vars()` and `Backend.engine_version()`; `CustomizationPattern` is exported from `tradewind` for third-party backends.
  - The `tests/safety/` suite (`TRADEWIND_RUN_SAFETY=1`), run on demand only.

### Changed

- On Claude and Codex, a turn in a folder with flagged files now raises `ConfigError` unless the caller passes a matching `CustomizationDecision` (a behaviour change for existing callers).
- Subscription profiles get each declared auth variable that is set blanked (set to the empty value) in the engine environment; as a consequence of the mechanism (not a live result), a process the engine starts sees `NAME=""`. API-key profiles are unchanged.
- A backend-factory error now raises before a turn row is created.

### Upgrading from 0.12

- On Claude and Codex, call `session.scan_customizations()` before each turn and pass a `CustomizationDecision(action=..., fingerprint=scan.fingerprint)` when it finds files; with no decision such a turn raises `ConfigError`.
- Set `TradewindConfig.customization_backup_dir` (outside the repository) to use `delete`; without it a `delete` raises `ConfigError` before the turn starts.
- `spawn()` children need their own decision (`spawn(..., customizations=...)`); a child never takes the parent's.
- A personal `.claude/settings.local.json` (often git-ignored) also triggers the check.

### Moved

- `tests/integration/test_codex_governance_live.py` is now `tests/safety/test_codex_safety.py` (gate `TRADEWIND_RUN_SAFETY=1`, not `TRADEWIND_RUN_CODEX_INTEGRATION=1`).

## [0.12.0] - 2026-11-15

### Changed

- A broker that raises now gives `deny` (05 §2.6); before, the error was not turned into a verdict.
- The hard cap (`TurnDefaults.request_timeout_s`) now pauses while a broker question is open, on all backends. Its default is now `None` = backend default: no hard cap on a backend with the work supervisor (Claude, Codex, LangChain), 600 s on one without (Cursor). A fired limit emits a `turn_timeout` notice (`ItemCompleted(kind="event")`) before the terminal event.
- Brokers on every governed backend (Claude, Codex, LangChain) now receive an extra `tradewind` key in the broker-copy arguments (`tradewind_action` if the tool already has a `tradewind` argument); the tool's own arguments are unchanged.
- A prompt is always treated as a message, never expanded as a slash command. `claude` now sends a prompt whose first non-whitespace character is `/` with the prefix `Message: `; `codex` (app-server passes text as-is) and `langchain` (no slash parsing) send it unchanged; `cursor` sends it unchanged (unverified). The mirror keeps the original prompt.
- New runtime dependency: `jsonschema>=4.26,<5`.
- On Claude and Codex the terminal event now arrives after the engine process has closed, so the process report can precede it; an event an adapter yields after its terminal now comes before the terminal.

### Added

- Turn governance (ADR-0004, `docs/components/05-turn-governance.md`; FR-4.5, FR-7.3, FR-8.1a, FR-11):
  - Action policy: a shared `Action` vocabulary, `SessionOptions.policy_rules` and `permission_mode` (`broker` / `engine_auto`); floor rules, caller rules, backend default rules and mode default; `gate` and `observe`.
  - Work supervisor: model silence (300 s) and work silence (1800 s) limits, `TurnDefaults.model_silence_timeout_s` and `work_silence_timeout_s`.
  - Process report (WARNING log and event item) when a limit fires, on interrupt, or when descendants stay alive.
  - Claude and Codex report their engine process (`TurnContext.engine_started` / `engine_closing`): a fired limit or an interrupt not answered within 15 s ends the engine's process tree (tree walk only; the caller's process group is never signalled), and descendants still alive at a normal end or an answered interrupt are reported, not killed.
  - Preflight checks: `SessionOptions.on_preflight`, `Ok` / `Ask` / `Stop`; `Stop` raises `ConfigError` before `TurnStarted`. A turn can now end with a terminal record and no `TurnStarted`.
  - Result-tool seam: `tradewind_submit_result` (validated with `jsonschema`, at most 3 calls) for engines with no output schema.
  - Capability flags `supports_engine_auto` / `supports_work_supervisor` / `supports_action_policy`: Claude False/True/True, Codex True/True/True, LangChain False/True/True, Cursor False/False/False. Claude `engine_auto` is unsupported because the SDK's auto mode bypasses `can_use_tool`; Codex `engine_auto` uses the auto-reviewer with the workspace-write sandbox. Unsupported settings raise `Unsupported` before `prepare_turn`.

- Structured output on the `claude` and `langchain` backends (FR-1.3):
  `supports_structured_output` is now `True` on both, and `output_schema` no
  longer raises `Unsupported` there (`cursor` still does). It is ADDITIVE on
  every backend: a schema turn's text and tool events are exactly those of a
  plain turn, and the result is added as the new
  `TurnResult.structured_output` (a dict; `None` on a turn without a
  schema). `final_text` keeps the model's own final text — prose on
  `claude`/`langchain`, the JSON final answer on `codex`, which now also
  sets `structured_output`.
  - `claude` passes the schema as the SDK's native `output_format`. The
    CLI's own `StructuredOutput` tool call is hidden from events and the
    mirror (live and on reconcile), is auto-allowed without consulting the
    broker, and does not use up a caller tool round; `max_tool_rounds`
    still holds exactly for caller tools (the adapter stops the first call
    past the cap and ends the turn as `max_tool_rounds`). A single model
    response that holds both a StructuredOutput call and a caller call past
    the cap therefore ends as `max_tool_rounds` with
    `structured_output=None`.
  - `langchain` makes ONE extra model call after the tool loop ends
    (`end_turn`), with `tool_choice` forced to a single schema tool. The
    call emits no content (its retry/compaction notices still appear) and
    is not a tool round; the tool loop keeps its 25-call guard.
  - A schema turn that ends normally without a valid result still
    completes, keeping its text, with `structured_output=None` (on claude
    this includes the CLI's `error_max_structured_output_retries`);
    `max_tool_rounds`, `max_tokens` and `broker_terminated` endings keep
    their `end_reason`, with no result.
- `turns.structured_output_json` column (migration
  `0003_tradewind_turn_structured_output`, applied automatically): the
  result is persisted as JSON beside `final_text`.
  `SessionStorePort.finalize_turn` takes a new optional
  `structured_output` keyword, which the turn runner always passes; custom
  store implementations must accept it.

### Fixed

- `claude`: `max_tool_rounds` now holds exactly (FR-6.5). The bundled CLI
  runs a response's tools before it checks its own `max_turns`, so
  `max_tool_rounds=0` still ran the first response's tools (and `N` let
  round `N+1` run). The adapter now counts caller-tool rounds itself and
  refuses the first call past the cap with an interrupt, and the turn
  ends as `max_tool_rounds`. `max_turns` stays only as a backstop
  (`N + 1`, or `N + 2` on a schema turn). On a plain turn the backstop
  cannot fire before the exact cap. On a schema turn it can, because
  invalid StructuredOutput attempts and the CLI's reminder also use CLI
  turns; that ending is a schema turn without a valid result
  (`end_turn`, `structured_output=None`, text kept), never
  `max_tool_rounds`. Uncapped turns are unchanged.

## [0.11.2] - 2026-09-03

### Added

- Compaction observability on every backend (FR-5.8): when a backend's own
  engine compacts its context, tradewind now records it as an ordinary
  `ItemCompleted` with `kind="compaction"` — the same event tradewind's own
  langchain compaction has always emitted, so one observer handler works
  everywhere and the record is mirrored and durable. `cursor` supplies the
  real summary text (its `summary` events ARE its compaction — verified
  against its persisted conversation model, which carries `summary`,
  `summary_archives` and `message_count_at_last_compaction` together);
  `claude` supplies its `PreCompact` trigger (`auto`/`manual`), the hook
  firing before a summary exists; `codex` supplies only its native turn id,
  encrypting the summary itself. No `source`/`backend` field is added — a
  caller knows which backend a session runs on — and success/failure is not
  recorded, since no engine exposes it through its typed API.
- README: a **Schema and migrations** section documenting that tradewind
  owns its schema, migrates automatically at construction, and requires its
  own SQLite file; and an **Observing compaction** section with the
  per-backend fidelity table.

## [0.11.1] - 2026-09-03

### Changed

- Schema migrations now run through **yoyo-migrations** over `.sql` files
  shipped in the package (`src/tradewind/migrations/sqlite/`), replacing the
  hand-stepped `PRAGMA user_version` ladder (ADR-0003). The ownership rule is
  stated explicitly: **tradewind owns its schema; the host supplies only a
  repository** (a path, later a DSN + `schema_name`) and never authors or
  applies tradewind's DDL. Existing stores need no adoption step — every
  statement is `IF NOT EXISTS`/`INSERT OR IGNORE`, so applying them merely
  records bookkeeping; `PRAGMA user_version` is still written but is no
  longer authoritative.
- Co-embedding safety, mandatory because the failure is otherwise SILENT (a
  shared bookkeeping table makes the second library skip its own identically
  named migration and report success): migration ids are namespaced
  (`0001_tradewind_schema`), the bookkeeping table is
  `_tradewind_yoyo_migrations`, Postgres will require a `schema_name`, and
  sharing a SQLite file with a host that also migrates it is unsupported.
- The ephemeral in-memory store (FR-5.7) applies the same `.sql` files
  directly through its own connection instead of via yoyo — each `:memory:`
  connection is a private database and yoyo opens its own, so yoyo would
  otherwise migrate a throwaway. Schema parity with a migrated file store is
  test-pinned.

### Fixed

- A store whose `content_shape_version` is OLDER than this library's is now
  refused loudly (`ConfigError`) instead of falling through silently — a
  trap armed for the first shape bump, which would have read old shapes as
  if they were current. The newer-than-library direction was already loud.

### Added

- Dependency: `yoyo-migrations==9.0.0` (binnacle's pin; adds one transitive
  dependency, `zipp`). Confined to `tradewind.adapters` by an import-linter
  contract.

## [0.11.0] - 2026-09-03

### Added

- NATIVE→REPLAY degrade and cross-backend continuation (FR-6.1/FR-10.2,
  closes ARCHITECTURE P-7): a lost native session (reaped claude jsonl,
  expired codex thread, archived cursor agent) or a backend change no
  longer fails the turn — tradewind renders the mirror's compacted view
  into a deterministic, budget-capped transcript preamble and injects it
  into a fresh native session (lossless rebuild on langchain), re-homing
  the row and archiving the stale pair. Claude's `probe_native` is now a
  real local-transcript existence check; codex/cursor degrade reactively
  on conservatively classified resume errors; ambiguous errors fail
  closed to `TurnFailed`. Every degrade is a mirrored `resume_degraded`
  event item. `ResumePlanner.plan()` is finally consulted every turn.

## [0.10.0] - 2026-09-03

### Added

- Rich broker verdicts (FR-4.4): `decide()` may return `Denial(reason,
  terminate)` alongside the unchanged `"allow"`/`"deny"` strings. The
  reason reaches the model on langchain (error tool_result text) and
  claude (native `PermissionResultDeny.message`), declared via the new
  required `Capabilities.supports_deny_reason`; codex's approval protocol
  has no reason channel (verified) — recorded in `PermissionRequested.
  reason` (new optional field) and the mirror instead. `terminate=True`
  delivers the batch's denials, then ends the turn honestly
  (`end_reason="broker_terminated"`; native interrupt on claude,
  reject-then-interrupt approximation on codex). Known limitation: no
  terminate on codex's shim-socket path.

### Changed

- **Breaking (Capabilities constructors):** `supports_deny_reason` is a
  required field.

## [0.9.0] - 2026-09-03

### Added

- Resilience (FR-6.6): transient model-call failures retry with
  exponential backoff on `langchain` (typed-first classification failing
  closed; the retry unit is one model call, so completed tool executions
  are never re-run); a context-overflow error compacts once and retries;
  SDK backends retry the pre-turn connect/spawn step only, declared via
  the new required `Capabilities.supports_turn_retry` flag. Every
  scheduled retry is a mirrored `retry_scheduled` event item.
- `TurnDefaults.request_timeout_s` is now ENFORCED on all four backends
  (watchdog + the backend's own `interrupt()`): a turn exceeding the
  deadline ends `status="interrupted"` with the new
  `end_reason="timeout"`; per-call `request_timeout_s` override added.
- Compaction trigger upgrade (FR-5.8): provider-reported token usage
  (via `turn_usages`) beats the chars/4 estimate where fresh, with Pi's
  staleness guard ported to seq-space; native-resume turns still issue
  zero extra store reads.

### Changed

- **Breaking (Capabilities constructors):** `supports_turn_retry` is a
  required field.
- Hung turns that previously ran forever now end at 600 s by default
  (the enforced timeout) — raise `request_timeout_s` if needed.

## [0.8.0] - 2026-09-03

### Added

- Versioned mirror content shapes (FR-5.9): `CONTENT_SHAPE_VERSION` with a
  store `meta` table (table-schema v2, forward-only); a store written by a
  newer tradewind is refused loudly (`ConfigError`) instead of risking
  corruption; the v1 per-kind shape table is documented in component spec
  02 with a bump-plus-migration rule for any change.
- Session accounting (FR-5.9): `SessionStorePort.turn_usages()` and the
  public `Tradewind.usage(session_id)` rollup — turn token/cost totals
  plus summarizer spend from compaction records, reported separately and
  summing to the session total with no double counting; a cost total is
  `None` only when every contributing cost is unknown.

### Changed

- **Breaking (custom store implementers):** `SessionStorePort` gains the
  abstract `turn_usages()` verb.
- No-double-count amendment to Phase 1: summarizer spend (tokens and the
  newly recorded `summarizer_cost_usd`) lives ONLY on the compaction
  record; a turn's `cost_usd` is the turn's own tokens (the langchain
  adapter no longer folds summarizer cost into it).

## [0.7.0] - 2026-09-03

### Added

- Model metadata (FR-10.5): optional `ModelMeta` on `ModelSpec`
  (`context_window`, `max_tokens`, `ModelCost` table in $/Mtok with
  whole-request pricing tiers) plus `calculate_cost`. `TurnResult.cost_usd`
  is now computed from token usage on `langchain`/`codex`/`cursor` when a
  cost table exists — on all auth modes; a subscription profile's figure is
  the API-equivalent price, not billed spend. Claude's reported cost is
  never overwritten. Absent metadata keeps `cost_usd` at `None`.
- Mirror compaction (FR-5.8, design ported from Pi, MIT): on mirror-fed
  paths (`langchain`), older transcript is summarized into a structured
  checkpoint recorded as a `kind="compaction"` mirror message and later
  requests rebuild from `[checkpoint + retained tail]` — cut points never
  split a tool call from its result, mid-turn cuts summarize the turn
  prefix separately (exact `turn_id` detection), and repeated compactions
  chain through `<previous-summary>`. Automatic triggering is doubly gated
  (`CompactionSettings.auto` AND the tier's `context_window`; conservative
  chars/4 estimate); `Session.compact(instructions)` compacts manually,
  metadata-free, and raises `Unsupported` on native-resume backends. A
  truncated summary is a hard failure (`CompactionFailed` / a loud event
  item), never a checkpoint. The mirror keeps every row; forks copy
  verbatim history without compaction records.

## [0.6.0] - 2026-09-03

### Added

- Per-call `history_scope` on `Session.run()`/`stream()` (FR-9.3):
  `"none" | "flat" | "tree"`. `"tree"` feeds descendant-session transcripts
  into the parent's context as wrapped blocks positioned after the spawning
  turn; defaults are per-backend and truthful (`"flat"` on langchain,
  `"none"` on native-resume backends, where an explicit `"flat"`/`"tree"`
  raises `Unsupported`).

### Changed

- **Breaking:** `TurnContext.load_history` is now an async, lazy closure
  (`Callable[[], Awaitable[list[StoredMessage]]]`) shaped by the turn's
  `history_scope`. The turn runner no longer reads the session's history
  eagerly on every turn — native-resume backends (claude/codex/cursor) now
  issue zero history queries per turn; langchain reads once, on demand.
  Custom `Backend` implementations must `await ctx.load_history()`.

## [0.5.0] - 2026-09-03

### Added

- `Tradewind(config, backend_factories=...)` (ADR-0002): keyword-only,
  per-instance backend-factory overrides consulted before the module
  registry — the public injection seam for embedders' no-network tests
  (previously only reachable by monkeypatching a private map).

### Fixed

- Langchain backend: `run()` no longer holds an `anyio.CancelScope` open
  across `yield` (the documented anyio async-generator pitfall). Abandoning
  the stream mid-turn — e.g. `Session.run()` raising on a `TurnFailed` —
  made asyncio's async-generator finalizer close the scope from its own
  task and blew up with "Attempted to exit cancel scope in a different task
  than it was entered in", failing otherwise-working turns. The turn now
  runs in a dedicated pump task (scope entered and exited in that one task)
  streaming events out through a memory channel.
- Langchain backend: a chat model without `bind_tools` support plus
  registered tools now fails loudly with a message naming the model and the
  operation (FR-1.2), instead of a `TurnFailed` whose message was the empty
  `str(NotImplementedError())`.
- `tradewind.__version__` is synced with `pyproject.toml` (it had been left
  at 0.1.0 through the 0.2.0/0.3.0 bumps).

## [0.4.0] - 2026-09-02

### Added

- Optional persistence (FR-5.7, ADR-0001): `TradewindConfig.store` may now
  be omitted — the mirror becomes an ephemeral in-memory sqlite database,
  private to the instance and gone at exit. Turns, history (so langchain
  keeps conversation context within the process), single-flight, and
  reconcile behave identically; SDK backends still persist natively.

### Changed

- **Breaking (ADR-0001):** `StoreConfig` is removed. `TradewindConfig.store`
  is one union field: `Path | SessionStorePort | None = None` — a path for
  the default sqlite engine (was `StoreConfig(sqlite_path=...)`), a
  caller-built store (was `StoreConfig(store=...)`), or `None` for the
  ephemeral mirror. The both-set error state is now unrepresentable.

## [0.3.0] - 2026-09-02

### Added

- `TurnResult.end_reason` (FR-6.5): a required, machine-readable statement
  of why the turn ended — `end_turn` | `max_tokens` | `max_tool_rounds` |
  `interrupted` — so truncated output can no longer be mistaken for a clean
  finish. All four adapters populate it. **Breaking:** `end_reason` and
  `Capabilities.supports_tool_round_cap` are required at construction.
- Per-call `max_tool_rounds` option on `Session.run()`/`stream()` (FR-6.5):
  caps tool-execution rounds on backends that can enforce it honestly
  (langchain: its own loop; claude: native `max_turns`); hitting the cap
  completes the turn as an honest partial (`end_reason="max_tool_rounds"`).
  Codex/Cursor expose no cap surface and raise `Unsupported` when it is set,
  declared via the new `Capabilities.supports_tool_round_cap` flag (FR-8.1).
- On the langchain backend, a response the provider truncated at
  `max_tokens` now completes with `end_reason="max_tokens"` and its
  (possibly truncated) tool calls are not executed.

## [0.2.0] - 2026-09-02

### Changed

- Lowered the supported Python floor from ≥3.13 to ≥3.12 so downstream
  projects declaring `requires-python = ">=3.12"` (e.g. sextant) can resolve
  tradewind. No source changes were needed; the full suite, mypy strict,
  ruff, and the import-linter contracts pass on both 3.12 and 3.13.
