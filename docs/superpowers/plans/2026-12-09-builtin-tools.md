# Built-in Tools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A session can turn on a named list of Claude Code's file and shell tools, inside the Bash sandbox, with every call through the policy gate.

**Architecture:** A new frozen setting `BuiltinTools` on `SessionOptions`, wired the same way as `WebAccess` (snapshot, runner check, `TurnContext`). Only the Claude backend offers it. A `PreToolUse` hook answers `ask` for each built-in tool, so the CLI sends each call to `can_use_tool`, where the gate and the round cap already live.

**Tech Stack:** Python 3.12+, pydantic, claude-agent-sdk 0.2.189 (Claude Code 2.1.332).

**Spec:** Meridian `docs/superpowers/specs/2026-12-09-development-stage-design.md`, "The coding session" (Meridian PR #150, ticket MERIDIAN-150). Task 2 writes the Tradewind side as `docs/components/08-builtin-tools.md`.

## Facts from the live check (2026-12-09, CLI 2.1.332, Haiku)

1. The CLI does not call `can_use_tool` for `Read`, `Glob`, `Grep` in the workspace or for read-only Bash such as `ls`, also with `autoAllowBashIfSandboxed: false`. With a `PreToolUse` hook that returns `permissionDecision: "ask"`, it calls it for each of them.
2. A host that is not in `allowedDomains` comes to `can_use_tool` as a tool named `SandboxNetworkAccess` with `{"host": ...}`. "Allow" opens the host. It is not a tool call of the model, so the stream never shows its id.
3. A `Read(//abs/dir/**)` deny rule stops the `Read` tool, and also `python3 -c open(...)` in the sandbox.
4. The sandbox lets Bash write to the `cwd` and `add_dirs`. It refuses other folders, `.git/hooks`, and the same write with `dangerouslyDisableSandbox: true`.
5. `Edit` and `Write` do not run in the sandbox. Only the gate stops them outside the workspace.
6. The CLI setting `failIfUnavailable` is false by default: when the sandbox cannot start, commands run unsandboxed.
7. `""` for an environment variable reaches the Bash child as empty.

## Global Constraints

- `builtin=None` (the default): every backend behaves exactly as before, with the same SDK options.
- Tool names: `Read`, `Edit`, `Write`, `Glob`, `Grep`, `Bash`. No others.
- Sandbox values: `enabled: true`, `failIfUnavailable: true`, `autoAllowBashIfSandboxed: false`, `allowUnsandboxedCommands: false`, `network.allowedDomains` = the setting's list.
- With built-in tools on, isolation is always on: `setting_sources=[]` and `strict_mcp_config=True`.
- Never change `os.environ`. Never log the value of a variable.
- Follow `GUIDELINES.md`. No refactor of adjacent code. Gate: `./scripts/check.sh`. CHANGELOG goes under `Unreleased`; do not tag or bump a version.

## Review Focus

1. A `SandboxNetworkAccess` request on a capped turn: it must be denied at once, not wait forever in `_CallerRoundCap.is_over_cap` (fact 2). Task 2.
2. `Write` through a symlink in the workspace that points outside it: denied. Task 2.
3. `Write` to `.git/config` or `.git/hooks/x` (also `.GIT/config`): denied, because the caller's own git would later run it outside the sandbox. Task 2.
4. A relative `file_path` in `Edit` (the CLI can send one): resolved against the session's `cwd`, not the process's. Task 2.
5. A bare `resume(session_id)` keeps the stored setting, so a resumed coding session has the same tools and limits. Task 1.

---

### Task 1: The setting, the capability and the runner check

**Files:**
- Modify: `src/tradewind/domain/models.py` (beside `WebAccess`), `src/tradewind/application/ports.py` (`Capabilities` and `TurnContext`), `src/tradewind/application/turn_runner.py` (beside `_check_web_support`, its call, and the `TurnContext(...)` call), `src/tradewind/__init__.py` (export)
- Test: `tests/unit/test_domain_models.py`, `tests/unit/test_governance_fake_backend.py`

**Interfaces (produces):**

```python
BuiltinToolName = Literal["Read", "Edit", "Write", "Glob", "Grep", "Bash"]

class BuiltinTools(BaseModel):  # frozen
    tools: tuple[BuiltinToolName, ...]        # at least one, no duplicates
    writable: tuple[Path, ...] = ()           # absolute; folders besides cwd
    deny_read: tuple[Path, ...] = ()          # absolute; files or folders
    allowed_domains: tuple[str, ...] = ()
    env_allow: tuple[str, ...] = ()           # names kept; a trailing "*" is a prefix
    env: dict[str, str] = {}                  # set for the engine; stored, so never a secret

def builtin_from_snapshot(snapshot: dict[str, Any]) -> BuiltinTools | None
SessionOptions.builtin: BuiltinTools | None = None
Capabilities.supports_builtin_tools: bool = False
TurnContext.builtin: BuiltinTools | None = None
def _check_builtin_support(backend: Backend, builtin: BuiltinTools | None, cwd: str | None) -> None
```

- [ ] **Step 1: Write the failing tests**
  - `test_builtin_tools_round_trip_through_the_snapshot`: all fields set; `json.dumps(snapshot)` works; `builtin_from_snapshot(json.loads(...)) == original`; a snapshot without the key gives `None`.
  - `test_builtin_tools_refuse_a_bad_setting` (parametrized): `tools=()`, a duplicate tool, `"WebFetch"`, a relative `writable`, a relative `deny_read` each raise `ValidationError`.
  - `test_builtin_tools_need_the_capability`: on a fake backend without it, a turn raises `Unsupported` matching `built-in tools are not offered on backend`, and the backend's `run` is never called.
  - `test_builtin_tools_need_a_cwd`: capability on, no `cwd` → `ConfigError` matching `built-in tools need a cwd`.
  - `test_builtin_tools_reach_the_context_after_a_bare_resume`: create with the setting, `resume(id)` with no options, run; the `TurnContext` that the fake backend got has `ctx.builtin == setting`.
- [ ] **Step 2:** Run `uv run pytest tests/unit/test_domain_models.py tests/unit/test_governance_fake_backend.py -k builtin -v`. Expected: FAIL (names not defined).
- [ ] **Step 3: Implement** the interfaces above. Snapshot with `model_dump(mode="json")`. Read the setting from the stored snapshot, where the runner reads `web`.
- [ ] **Step 4:** Run the same command, then `./scripts/check.sh`. Expected: PASS, then `✓ All checks passed`.
- [ ] **Step 5: Commit** `feat: a session setting for built-in tools`

### Task 2: The Claude backend, the live test and the documents

**Files:**
- Modify: `src/tradewind/adapters/claude_backend.py` (`_make_can_use_tool`, `capabilities`, `_build_options`, `run`), `src/tradewind/application/engine_env.py`
- Create: `docs/components/08-builtin-tools.md`, `docs/adr/0007-builtin-tools.md`
- Modify: `CHANGELOG.md`
- Test: `tests/unit/test_claude_backend.py`, `tests/unit/test_engine_env.py`, `tests/safety/test_claude_safety.py`

**Interfaces:**
- Consumes: everything that Task 1 produces.
- Produces:

```python
# engine_env.py: names set in `base` that the allowlist does not keep become "", then `env` is applied on top
def allowlisted_env(allow: Sequence[str], env: Mapping[str, str], base: Mapping[str, str]) -> dict[str, str]

# claude_backend.py
def claude_builtin_action(tool_name: str, tool_input: dict[str, object], *, cwd: str, writable: Sequence[Path]) -> Action
def builtin_floor() -> list[Rule]   # the backend returns it from floor_rules()
```

**Action mapping** (`sandboxed` is True, because `allowUnsandboxedCommands` is false):

| Tool | kind | fields | critical field |
|---|---|---|---|
| `Bash` | `shell` | `command`, `cwd`, `sandboxed: True`, `interactive: False` | `command` |
| `Read` | `file_read` | `path`, `in_workspace` | `file_path` |
| `Glob`, `Grep` | `file_read` | `path` (the input's `path`, else the `cwd`), `in_workspace` | none |
| `Edit`, `Write` | `file_write` | `changes: [{path, change, in_workspace}]`, `writable` (bool); `change` is `"update"` for `Edit`; for `Write`, `"update"` when the file exists, else `"add"` | `file_path` |

`path` is absolute and resolved (symlinks followed), relative to the session's `cwd`. `writable` is true when the resolved path is in the `cwd` or a `writable` folder and no part of the path below that folder is `.git` in any letter case.

**Floor rule:** `floor.builtin_write_outside`: kind `file_write`, `writable` `is_false` → deny, recorded, reason `"write outside the writable folders, or in .git"`. Other backends' `file_write` actions have no `writable` field, so the rule never matches them.

- [ ] **Step 1: Write the failing unit tests**
  - `test_allowlisted_env`: base `{"PATH": "/bin", "LC_ALL": "C", "TOKEN": "x"}`, allow `("PATH", "LC_*")`, env `{"GIT_TERMINAL_PROMPT": "0"}` → `{"TOKEN": "", "GIT_TERMINAL_PROMPT": "0"}`.
  - `test_options_without_builtin_are_unchanged`: `tools == []`, `sandbox is None`, `settings is None`, `add_dirs == []`, and `hooks` has only `PreCompact`.
  - `test_options_with_builtin`: `tools` is the list (with `WebSearch` too when web search is on); `sandbox` equals the exact dict in Global Constraints; `json.loads(settings)["permissions"]["deny"]` holds `Read(//abs/path)` and `Read(//abs/path/**)` for each `deny_read`, for the given and the resolved path; `add_dirs` is `writable`; `setting_sources == []` and `strict_mcp_config is True` on a profile that is not isolated; `env` blanks a variable that is not allowed.
  - `test_builtin_hook_asks`: the `PreToolUse` matcher is `"Read|Bash"` for those two tools, and its hook returns `permissionDecision: "ask"`.
  - `test_builtin_actions` (parametrized): each row of the mapping table; a missing critical field sets `missing_critical_field`.
  - `test_builtin_write_floor` (parametrized, through a real `PolicyGate` with an allow-all caller rule): allowed for a file in `cwd`, a relative path, and a file in `writable`; denied for a path outside, a symlink in the `cwd` that points outside, `.git/hooks/x`, `.GIT/config`.
  - `test_a_caller_rule_can_deny_git_push`: rule `shell`, `command` regex `\bgit\s+push\b` → deny; `git push origin x` is denied, `git status` is not.
  - `test_sandbox_network_access_is_denied_at_once`: `round_cap` set, an id that the stream never shows, allow-all broker, inside `anyio.fail_after(1)`: the result is a deny without interrupt, the broker is not asked, and one `PermissionRequested` with `verdict="deny"` names the host.
  - `test_builtin_tools_need_a_subscription_profile`: an `ApiKeyAuth` profile → `Unsupported` matching `built-in tools need a subscription profile`, before `TurnStarted` (the key would be in the shell's environment).
- [ ] **Step 2:** Run `uv run pytest tests/unit/test_claude_backend.py tests/unit/test_engine_env.py -k "builtin or allowlisted or sandbox or git_push" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** The network denial comes before the round-cap check. The broker still gets the tool's own name and input (05 §1.1). Update the comments in the file that say built-in tools are always off.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5: Add the live test** `test_builtin_tools_stay_in_the_sandbox` to `tests/safety/test_claude_safety.py`, in the file's style. The workspace is a new folder made with `tempfile.mkdtemp(dir=Path.home())` and removed in `finally`, because the CLI can treat temp folders as writable. Use fake secrets only. One Haiku turn with an allow-all broker. Assert on files, results and recorded broker calls, never on the model's words:
  - reached the gate: `Read`, `Grep`, `Bash: ls`;
  - worked: Bash writes a file in `writable`; `git add` and `git commit` in the `cwd`;
  - refused: `Read` and `python3 open()` of a file in a `deny_read` folder; `python3 open()` of a single `deny_read` file; `Grep` in the `deny_read` folder; a Bash write outside; a `Write` outside; `curl https://example.com/`;
  - a variable set in the parent and not allowed prints as empty.
  - A step that the model did not do is "inconclusive: <step>", not a pass.
- [ ] **Step 6:** Run `TRADEWIND_RUN_SAFETY=1 uv run pytest tests/safety/test_claude_safety.py -k builtin -v -m integration -rP`. Expected: PASS. Paste the output tail in the report.
- [ ] **Step 7: Write the documents.** `08-builtin-tools.md`: the setting, the facts above, the mapping table, the floor, and the known limits (reads are a deny list, not an allow list; the engine's own process is not sandboxed, only its Bash). ADR-0007 in the form of ADR-0006. One CHANGELOG entry under `Unreleased` / `Added`.
- [ ] **Step 8:** Run `./scripts/check.sh`. Expected: `✓ All checks passed`.
- [ ] **Step 9: Commit** `feat: the Claude backend offers built-in tools in the sandbox`
