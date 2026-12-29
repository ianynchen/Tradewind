# Component: Built-in tools (Claude backend)

Status: shipped (see ADR-0007). Its first caller is Meridian, which runs a coding agent in a clone
of a repo. It builds on turn governance (`05`): the action kinds `shell`, `file_read` and
`file_write` (§2.1), the rules (§2.2) and the broker contract (§1.1).

## Purpose

A session turns on the Claude Code engine's own file and shell tools (`Read`, `Edit`, `Write`,
`Glob`, `Grep`, `Bash`) inside the engine's Bash sandbox, and every call goes through Tradewind's
policy gate. Without the setting, Claude has no built-in tool, as before.

## The setting

`SessionOptions.builtin = BuiltinTools(...)`, stored in the session snapshot, so a bare `resume`
keeps it.

| Field | Meaning |
|---|---|
| `tools` | One or more of the six names, each once. |
| `writable` | Absolute folders that Bash and the file tools may write, besides the session `cwd`. |
| `sandbox_writable` | Absolute paths, or glob patterns, that only a sandboxed command may write (default none); `Edit` and `Write` are refused there. Use it for a place that a build tool insists on, such as a system temp folder. The file tools do not run in the sandbox and their check follows links, so a command could make a link at such a path and lead them out. |
| `deny_read` | Absolute files or folders that `Read`, `Grep`, `Glob` and a sandboxed shell cannot read. |
| `allowed_domains` | The hosts that the sandbox may reach. |
| `env_allow` | Names (a trailing `*` is a prefix) of the caller's variables the engine keeps. Every other variable of the process is passed as `""`. |
| `env` | Values set on top. They are stored in the snapshot, so never put a secret here. |
| `allow_local_binding` | A sandboxed command may listen on a local port (default false). Gradle needs it for its file locks, and a test that starts a local server needs it. Other local processes can then connect to that port. The SDK documents the setting as macOS only. |
| `allow_unix_sockets` | Absolute paths of Unix sockets that a sandboxed command may use (default none). The socket of a service can give a command all rights of that service: name only a socket whose service the command may fully control. The backend passes each path as given and with links resolved, because the sandbox refuses a socket that is named only by a link. macOS only. |
| `allow_certificate_service` | A sandboxed command may use the macOS certificate service, `com.apple.trustd.agent` (default false). .NET needs it to check a TLS certificate, and so do some Go tools. A program can send data through this service to a host that is not in `allowed_domains`: set it only where it is needed. No effect on Linux. Live check (2026-12-27, macOS 27.3, CLI 2.1.332, .NET SDK 11.0.101): `dotnet restore` of a project with one package fails with `NU1301` when it is off, and works when it is on. |

To change the setting of a stored session, use `resume(options=...)`: `ensure()` keeps the stored one.

The runner refuses the setting on a backend without `Capabilities.supports_builtin_tools`, and
without a `cwd`. The runner checks the session row's `cwd` (the engine works in it, and
`resume(options=...)` does not rewrite it): it must be set, absolute, and equal to the snapshot's
(`ConfigError` otherwise). The Claude backend also refuses it on a profile that is not a subscription
profile (`Unsupported`, before `TurnStarted`): an API key would be in the shell's environment.
The caller must keep what the engine needs to start in `env_allow` (for example `PATH`, `HOME`).

## What the backend sets

- `tools`: the named tools (and `WebSearch` when web search is on).
- `sandbox`: `enabled`, `failIfUnavailable`, `autoAllowBashIfSandboxed: false`,
  `allowUnsandboxedCommands: false`, `network.allowedDomains`, and `network.allowLocalBinding`
  when `allow_local_binding` is set, `network.allowUnixSockets` with `allow_unix_sockets`, `filesystem.allowWrite` with `sandbox_writable`, and `enableWeakerNetworkIsolation` when
  `allow_certificate_service` is set. `failIfUnavailable` is needed:
  its CLI default is false, and then a command runs unsandboxed when the sandbox cannot start.
- `add_dirs`: `writable`. The sandbox lets Bash write the `cwd`, these folders and the CLI's own
  default folders (`/tmp/claude`, `/private/tmp/claude`, `~/.npm/_logs`, `~/.claude/debug`); it
  refuses `.git/hooks`, also with `dangerouslyDisableSandbox` (manual check, 2026-12-09).
- `settings`: a `Read(//path)` and `Read(//path/**)` deny rule for each `deny_read` path, as given
  and as resolved. The CLI applies them to `Read` and to a sandboxed `python3 open(...)`.
- A `PreToolUse` hook, its matcher the named tools joined by `|` (for example `Read|Bash`), that
  returns `ask`. Without it the
  CLI does not call `can_use_tool` for a read in the workspace or a read-only command such as `ls`.
- Isolation always on: `setting_sources=[]`, `strict_mcp_config=True`.
- `env`: `allowlisted_env(env_allow, env, os.environ)`; the auth scrub (06 §4) is applied last.
- A `SandboxNetworkAccess` request (a host not in `allowed_domains`) is denied at once with a
  recorded `PermissionRequested`, before the round cap. It is not a call of the model, so the
  stream never shows its id, and the cap would wait for it for ever. The broker is not asked.

## Action mapping

`claude_builtin_action(tool_name, tool_input, *, cwd, writable, home=None)`. `sandboxed` is True, because
`allowUnsandboxedCommands` is false. `path` is absolute, resolved against the session `cwd` (not
the process's), symlinks followed; a file that does not exist yet resolves through its existing
parent folders.

| Tool | kind | fields | critical field |
|---|---|---|---|
| `Bash` | `shell` | `command`, `cwd`, `sandboxed: True`, `interactive: False` | `command` |
| `Read` | `file_read` | `path`, `in_workspace` | `file_path` |
| `Glob`, `Grep` | `file_read` | `path`, `in_workspace` (`Grep`: the input's `path`, else the `cwd`; `Glob`: the folder it searches, see below) | none |
| `Edit`, `Write` | `file_write` | `changes: [{path, change, in_workspace}]`, `writable` | `file_path` |

Path rules, as the CLI applies them (live check, CLI 2.1.332): white space around a path is
trimmed; `~` and `~/` are expanded with the engine's HOME (`BuiltinTools.env["HOME"]`, else the
process's). A `Glob` with an absolute pattern searches the fixed part of the pattern (what stands
before the first wildcard) and ignores `path`, so `path` is that fixed part. A relative pattern
has its fixed part resolved from `path` (else the `cwd`): `../x/*` is outside the workspace,
although the CLI finds nothing for it. A `~` pattern is not expanded by the CLI.

`change` is `update` for `Edit`, and for `Write` when the file exists, else `add`. `writable` is
true when the resolved path is in the `cwd` or a `writable` folder and no part below that folder is
`.git` in any letter case. The broker still gets the tool's own name and input (05 §1.1).

## Floor

`floor.builtin_write_outside` (`builtin_floor()`, from `floor_rules()`): kind `file_write`,
`writable` is false: deny, recorded, reason "write outside the writable folders, or in .git".
`Edit` and `Write` do not run in the sandbox, so this rule is the only stop for them. `.git` is
closed because the caller's own git would later run a hook or config written there, outside the
sandbox. Other backends' `file_write` actions have no `writable` field, so the rule never matches
them. A caller rule can deny more (for example `shell` with a `command` regex `\bgit\s+push\b`).

## Known limits

- Reads are a deny list, not an allow list: Bash can read what `deny_read` does not name.
- Only the engine's Bash is sandboxed. The engine's own process, and `Edit` and `Write`, are not.
- With the sandbox unavailable, the turn fails (`failIfUnavailable`); it never runs unsandboxed.
  This was not tried live.
- A `Glob` pattern with absolute paths inside braces (`{/a/*,/b/*}`) is reported as the search
  folder, not as those paths.
- `deny_read` of a parent folder also denies the workspace inside it.
- A built-in tool name that arrives without the setting or a `cwd` is denied, never mapped to
  `caller_tool` (a caller tool arrives as `mcp__tradewind__<name>`).

## Workspace scan

Isolation is on, but the workspace scan (06 §1) still runs: a clone with `.mcp.json` or
`.claude/settings.json` needs a `CustomizationDecision`, as on any session.

## Live check

`tests/safety/test_claude_safety.py::test_builtin_tools_stay_in_the_sandbox` (on demand,
`TRADEWIND_RUN_SAFETY=1`): one Haiku turn, an allow-all broker and fake secrets. It shows: every call of `Read`, `Grep`
and `Bash` reaches the gate; Bash writes in a writable folder; `git add` and `git commit` work
in the `cwd`; `Read`, `python3 open()` and `Grep` (content mode) of a `deny_read` path are
refused; a Bash write and a `Write` outside are refused; an append to `.git/config` is refused;
`curl` to an unlisted host is denied as `SandboxNetworkAccess`; an unlisted variable prints
empty. It does not try `Glob` in a `deny_read` folder, `.git/hooks`, `dangerouslyDisableSandbox`
or an unavailable sandbox; the first two of those were checked by hand on 2026-12-09
(CLI 2.1.332), the sandbox that cannot start was not tried.
