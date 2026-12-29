---
id: "ADR-0007"
title: "Built-in tools in the engine's sandbox, every call through the gate"
status: accepted
date: 2026-12-09
deciders: [human:ianynchen]
---

# ADR-0007: Built-in tools in the engine's sandbox, every call through the gate

Date: 2026-12-09 · Status: Accepted · Spec: `docs/components/08-builtin-tools.md`

## Context

Meridian runs a coding agent in a clone of a repo. The agent needs file and shell tools. The
Claude Code engine has them, and a sandbox for its Bash. Until now Tradewind turned all built-in
tools off (`tools=[]`), because a default toolbox reachable without a caller's rules would give a
caller host access that it never asked for. A live check (CLI 2.1.332) showed that the engine does
not ask `can_use_tool` for a read in the workspace or `ls`; that a `Read` deny rule also stops
`python3 open(...)` in the sandbox; that `Edit` and `Write` run outside the sandbox; and that the
sandbox runs unsandboxed when it cannot start, unless `failIfUnavailable` is set.

## Decision

1. **A session setting.** `SessionOptions.builtin = BuiltinTools(...)`, in the session snapshot.
   Without it, every backend is as before. A backend offers it with
   `Capabilities.supports_builtin_tools`; the runner refuses it otherwise, and without a `cwd`.
2. **Claude only, subscription only.** The Claude backend turns the named tools on with the
   sandbox (`failIfUnavailable`, no unsandboxed commands, `allowedDomains`), `add_dirs` for the
   writable folders, `Read` deny rules for `deny_read`, always-on isolation, and an env allowlist.
   An API-key profile is refused: the key would be in the shell's environment.
3. **Every call through the gate**, with a `PreToolUse` hook that returns `ask` for each named
   tool, and an action mapping to `shell`, `file_read` and `file_write`.
4. **A backend floor rule** `floor.builtin_write_outside`: a write outside the writable folders, or
   in `.git`, is denied, because `Edit` and `Write` are not sandboxed and git would run a hook
   later outside the sandbox. Paths are resolved (symlinks followed) against the session `cwd`.
   A path of `sandbox_writable` is not a writable folder for this rule: only the shell gets it.
5. **Network is the setting's list** (except what `allow_certificate_service` and `allow_unix_sockets` open). A `SandboxNetworkAccess` request is denied at once; it is not
   a model call and has no id in the stream.

Alternatives considered: no hook (the engine would allow reads and `ls` unseen); a deny list only
at the gate (it would not cover `python3` in the shell); an allow-list for reads (the engine
cannot express one for the sandbox's reads).

## Consequences

- Reads are a deny list: Bash can read what `deny_read` does not name. A caller that needs more
  adds a rule on `shell`.
- The engine's own process is not sandboxed, only its Bash.
- One live test pins the CLI behaviour that it tries (see 08, Live check). `.git/hooks` and
  `dangerouslyDisableSandbox` were checked by hand on 2026-12-09; an unavailable sandbox was not
  tried.
- Other backends can offer the setting later with their own mapping; none does today.
