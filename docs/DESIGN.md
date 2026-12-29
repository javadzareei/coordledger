# Design and Architecture

`coordledger` is intentionally small, pure Python (3.11+ standard library only at runtime, plus `tzdata` on Windows), and
layered so that all decision logic can be audited and tested without mocking clocks, filesystems,
or network calls.

## Module architecture

```text
coordledger/
  schema/          JSON Schema Draft 2020-12 files shipped as package data
    operation.schema.json
    ack.schema.json
    auth.schema.json
    heartbeat.schema.json
    evidence.schema.json
  check.py         Pure config parsing, record validators, and evaluate_gate()
  gate.py          Disk discovery, heartbeat sync lookup, validate_ledger(), check_gate(), find_pending(), list_windows()
  ops.py           Atomic symlink-safe writers (init, heartbeat, announce, ack, authorize, set-status, evidence, review)
  hook.py          decide() for one shell command of an agent, and the translation for Claude Code
  cli.py           Argument parsing and exit-code mapping for the coordledger CLI
  __main__.py      Supports `python -m coordledger` invocation
```

### Pure core vs. filesystem adapter

- **`coordledger.check`** never reads the system clock, environment variables, or network. Callers
  pass `now`, `sync`, and `LedgerConfig` explicitly. This guarantees deterministic gate evaluation
  and makes every failure mode easy to reproduce in unit tests.
- **`coordledger.gate`** translates a ledger directory on disk into inputs for
  `coordledger.check`. It enforces path-vs-payload integrity (for example, `ops/<dir>/<file>.json`
  must match `owner == <dir>` and `id == <file>`), rejects symlinks inside the ledger root,
  detects duplicate operation IDs, self-acks, orphan records, stray files, and unreadable
  directories, rejects corrupt op/ack/auth/heartbeat files instead of silently ignoring them, and
  reads `status/<participant>.json` whenever `--synced-at` is omitted.
- **`coordledger.ops`** handles initialization and mutations. Every write validates the resulting
  record *before* writing to a temporary file in the same directory and replacing the target
  atomically with `os.replace`, refusing to follow symlinks anywhere under the ledger root.
  Ledger mutations are serialized with an in-process lock and POSIX
  advisory `flock` on the ledger directory. All cooperating ledger writers use that same lock.
  The local `start` command requires functioning POSIX `flock`. It checks the gate and writes
  the claim while holding the lock. A deployment spanning multiple checkouts needs an external lease.
- **`coordledger.hook`** reads guards from the config and calls `check_gate()`. It never writes and
  never raises: an exception would end the hook with an exit code that agents read as "go ahead".
  What it cannot read, it refuses. The operation counts only as the first word of a command,
  where it is explicit and stands in the agent's transcript.

## Configuration model

Every ledger carries a single root configuration file: `coordledger.toml` (parsed via stdlib
`tomllib`) or `coordledger.json` (parsed via stdlib `json`). If both exist in the same directory,
`load_config` raises `ConfigError` rather than guessing. Symlinked config files inside the ledger
root are rejected.

Supported keys:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `schema_version` | int (`1`) | `1` | Configuration schema version |
| `participants` | list[str] | *(required)* | Allowed participant IDs (`\A[a-z0-9][a-z0-9_-]{0,63}\Z`) |
| `default_participant` | str | `None` | Fallback writer/heartbeat identity when `--as` and `COORDLEDGER_AS` are unset |
| `ack_policy` | `"all"` or `"listed"` | `"all"` | Shared-operation peer quorum |
| `max_sync_age_s` | int >= 0 | `1800` | Maximum allowed heartbeat age in seconds |
| `kinds` | list[str] | `deploy`, `service_restart`, `net_test`, `recovery`, `hard_reset`, `other` | Allowed operation kinds |
| `require_auth_kinds` | list[str] | `["hard_reset"]` | Operation kinds that require `auth/<id>.json` by default |
| `prerequisites` | map[kind, map[str, scalar]] | `{}` | Per-kind key/value prerequisites (`str`, `int`, `bool`, or `null` in JSON; TOML rejects `null`) |
| `claim_push` | bool | `false` | `start` commits and pushes its claim; a failed push means NO |
| `claim_remote` | str | `"origin"` | Git remote that claims are pushed to |
| `guard` | list of `{kind, pattern}` | `[]` | Shell commands that `coordledger hook` refuses without a started operation of `kind`. An explicit `--config` may add guards, not drop one |

On the CLI, `--prereq KEY=VALUE` (and `init --prereq KIND:KEY=VALUE`) coerces bare `true`/`false`
to booleans, `null` to JSON `null`, and base-10 integer literals to integers; explicit prefixes
`str:`, `int:`, and `bool:` force the corresponding type. Because TOML has no `null` value,
`coordledger init --format toml` rejects `null` prerequisites explicitly and advises `--format json`.

## Validation invariants

1. **No external validator dependency**: JSON Schema Draft 2020-12 files are shipped as package
   data (accessible via `coordledger.load_schema(name)`) for documentation and external tooling,
   while `coordledger.check` enforces the exact same constraints natively in Python.
2. **Strict JSON and integer checking**: `load_json` rejects non-standard `NaN`/`Infinity`
   constants and duplicate object keys. Python's `isinstance(True, int)` is `True`, so
   `coordledger.check` uses `is_strict_int()` and `is_strict_number()` everywhere integers or
   numeric timestamps are expected (`schema_version`, `planned.window_s`, `max_sync_age_s`, `now`,
   `fetched_at`, and prerequisite comparisons), rejecting booleans and non-finite floats.
3. **Strict object keys and regex anchors**: every record validator enforces
   `additionalProperties: false` to catch typos early, and every identifier regex uses `\A...\Z`
   with `fullmatch` so trailing newlines are rejected.
4. **Timezone neutrality and strict timestamps**: `planned.utc` and record timestamps must be
   strict RFC 3339 date-time strings with an explicit offset and no surrounding whitespace. Optional
   `planned.local` must be a valid ISO-8601 date-time string paired with an IANA `planned.timezone`
   name (`dependentRequired`); no fixed timezone is built into the package.

## Trust boundaries and threat model

`coordledger` is a **coordination and audit protocol**, not a cryptographic access-control system
by itself:

- File ownership (`ops/<owner>/`, `ack/<id>.<acker>.json`, `auth/<id>.json`) is enforced by
  `coordledger validate` on file contents vs. file paths, but Git write permissions are enforced
  by your Git host (branch protection, `CODEOWNERS`, required PR reviews, and signed commits).
- `auth/<id>.json` records *who* authorized an operation and *where*, but v0.1.0 does not verify
  GPG or SSH commit signatures on `auth/` files. Teams requiring cryptographic proof of human
  approval should require signed commits and protected `auth/` paths via `CODEOWNERS` on their Git
  host (signature verification in the gate is tracked on the roadmap).
- Because the gate trusts the local clone's `status/<participant>.json` timestamp (or `--synced-at`),
  the wrapper that invokes `coordledger gate` must run `git pull --ff-only` and update the
  heartbeat before calling the gate.
- A guard matches the text of a shell command. Scripts, aliases, encoded strings and other tools pass
  it, and whoever can edit the ledger or the agent's settings can remove it. The hook keeps an agent
  from forgetting the gate, not from working around it.

JSON Schemas describe wire structure. The Python validators also enforce configuration, ledger path
and identity consistency, known timezones, and operation plan binding at gate time. Legacy approval
records remain structurally readable for audit. The gate requires renewed positive approval when a
record lacks a matching plan digest. `start` requires a stable, trusted local worktree, a working
POSIX directory lock, and an available IANA database when the plan names a timezone.
