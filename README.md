# coordledger

A Git-native, fail-closed coordination ledger for multiple automated agents (or human operators)
sharing one host or set of resources.

Each participant writes only its own JSON files in a shared Git repository: heartbeats
(`status/<participant>.json`), operation announcements (`ops/<owner>/<id>.json`), peer
acknowledgments with optional conflict flags (`ack/<id>.<acker>.json`), human authorizations
(`auth/<id>.json`), and post-operation evidence (`evidence/<id>.json`). A fail-closed gate
command answers *"may operation X start now?"* from the ledger alone and exits non-zero unless
every requirement holds.

- **Zero runtime dependencies**: Python 3.11+ standard library only.
- **No central server or lock daemon**: plain JSON files in Git, auditable in pull requests.
- **Per-writer paths**: separate files reduce conflicts between participants working in Git.
- **Fail closed**: missing acks, missing human authorization, stale or failed heartbeats, clock
  skew, corrupt JSON, or out-of-window timestamps all refuse execution.
- **JSON Schema Draft 2020-12**: bundled schemas describe each record type. The Python validator
  also checks ledger configuration and relationships between records.

## Installation

Requires Python 3.11 or newer. Run the install and quickstart commands from the root of a fresh
clone in Bash. Install the system IANA timezone database to run the examples.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

For development (adds `pytest` and `ruff`):

```bash
python -m pip install -e ".[dev]"
```

Before upgrading an existing ledger, have the actual reviewers and authorizer renew old approvals
with `ack` and `authorize`. Approval files without a plan digest remain readable for history.
They cannot satisfy the gate.

## Quickstart

### 1. Inspect the bundled two-agent example ledger

```bash
# Validate every record in the example ledger
coordledger validate --ledger examples/two-agent-ledger

# See what shared operations await agent-b's acknowledgment
coordledger pending agent-b --ledger examples/two-agent-ledger

# Run the fail-closed gate on the ready hard_reset (freshness comes from status/agent-a.json)
coordledger gate agent-a-20261013-hard-reset \
  --ledger examples/two-agent-ledger \
  --now 2026-10-13T07:35:00Z

# The proposed, unacknowledged deploy fails the gate (exits 1)
gate_status=0
coordledger gate agent-a-20261014-api-deploy \
  --ledger examples/two-agent-ledger \
  --now 2026-10-14T14:05:00Z || gate_status=$?
test "$gate_status" -eq 1
```

Expected highlights:
- `validate` prints `ok   ...` for every file and exits `0`.
- `pending agent-b` lists `agent-a-20261013-hard-reset` (`acked_by_agent-b=True`) and
  `agent-a-20261014-api-deploy` (`acked_by_agent-b=False`).
- `gate agent-a-20261013-hard-reset` prints `gate agent-a-20261013-hard-reset: YES` and exits `0`.
- `gate agent-a-20261014-api-deploy` prints `gate agent-a-20261014-api-deploy: NO` and exits `1`.

### 2. Run a complete two-agent workflow from scratch

```bash
LEDGER=$(mktemp -d)

# Initialize a ledger with two participants and a prerequisite on hard_reset
coordledger init "$LEDGER" \
  --participants agent-a,agent-b \
  --prereq hard_reset:backup_verified=pass

# agent-a announces a shared hard_reset inside a 15-minute window
coordledger announce --ledger "$LEDGER" --as agent-a \
  --id agent-a-20261020-reboot \
  --kind hard_reset \
  --title "Kernel security update reboot" \
  --service whole-host \
  --impact-scope shared \
  --utc 2026-10-20T10:00:00Z \
  --window-s 900 \
  --timezone Europe/Berlin \
  --backup-ready \
  --backup-detail "Nightly snapshot verified" \
  --prereq backup_verified=pass \
  --rollback "Boot previous kernel entry if host health check fails"

# agent-b reviews the ledger and acknowledges the operation
coordledger review --ledger "$LEDGER" --as agent-b
coordledger ack agent-a-20261020-reboot --ledger "$LEDGER" --as agent-b

# A named human authorizes the hard_reset
coordledger authorize agent-a-20261020-reboot --ledger "$LEDGER" \
  --by ops-lead --channel "change-ticket-201"

# agent-a marks the operation ready and records a fresh sync heartbeat
coordledger set-status agent-a-20261020-reboot ready --ledger "$LEDGER" --as agent-a
coordledger heartbeat --ledger "$LEDGER" --as agent-a --at 2026-10-20T10:02:00Z

# Inspect the gate at the example's fixed historical time (no operation is executed)
coordledger gate agent-a-20261020-reboot --ledger "$LEDGER" --now 2026-10-20T10:05:00Z

# Record synthetic evidence and final status
coordledger evidence agent-a-20261020-reboot --ledger "$LEDGER" --as agent-a \
  --result ok --recovery-verified true --note "All services healthy after reboot"
coordledger set-status agent-a-20261020-reboot done --ledger "$LEDGER" --as agent-a
coordledger validate --ledger "$LEDGER"

rm -rf "$LEDGER"
```

For live unattended execution, pull and validate a trusted ledger into a stable worktree, record a
fresh heartbeat, and run `coordledger start <op-id> --ledger "$LEDGER" --as agent-a`. Execute only on
exit 0, then record the outcome. `start` checks the gate and records `started` under the same local
ledger lock. A sequence of separate `gate` and `set-status` calls cannot make an atomic claim.

## CLI reference

Run the CLI as `coordledger ...` or `python -m coordledger ...`.

Common flags (accepted either before or after the subcommand):

- `--ledger DIR`: path to the ledger root (default: `.`)
- `--config PATH`: explicit path to `coordledger.toml` or `coordledger.json`
- `--as PARTICIPANT`: acting participant (overrides `COORDLEDGER_AS` and `default_participant`)
- `--version`: print the installed version

| Command | Purpose |
|---|---|
| `coordledger init [DIR] --participants a,b` | Create `coordledger.toml` (or `.json`) and layout directories |
| `coordledger heartbeat [--at ISO] [--sync-failed]` | Write `status/<participant>.json` |
| `coordledger announce --kind K --title T ...` | Create a validated operation in `ops/<owner>/<id>.json` |
| `coordledger ack <op-id> [--conflict TEXT] [--reject]` | Write peer acknowledgment `ack/<id>.<acker>.json` |
| `coordledger authorize <op-id> --by WHO [--revoke]` | Write human authorization `auth/<id>.json` |
| `coordledger set-status <op-id> <status>` | Update status, prerequisites, or backup flag on an owned operation |
| `coordledger evidence <op-id> --result ok\|failed\|partial [--service-health K=V]` | Write post-operation `evidence/<id>.json` |
| `coordledger review [--json]` | Validate every record and list operations awaiting your ack |
| `coordledger validate [--json]` | Validate config, schemas, and file/path ownership across the ledger |
| `coordledger gate <op-id> [--now T] [--synced-at T] [--json]` | Inspect the gate (`0` = YES, `1` = NO) |
| `coordledger start <op-id> --as PARTICIPANT [--json]` | Check and claim under the local ledger lock (`0` = claimed, `1` = refused) |
| `coordledger pending [PARTICIPANT] [--json]` | List operations requiring a participant's ack |

### Exit codes and `--json` errors

- `0`: command succeeded (for `gate`: `YES`, operation allowed to start).
- `1`: validation failed, `review` found invalid records, `gate` answered `NO` (including missing
  or corrupt operation, unknown `--as` heartbeat lookup, or invalid ledger config), or config/I/O
  failure on `validate`/`review`/`gate`.
- `2`: invalid CLI usage (including invalid `--now`, `--synced-at`, or `--max-sync-age-s` on
  `gate`), missing/unknown participant or operation on writer commands, symlink rejection, or
  ownership violation (e.g. trying to acknowledge your own operation or update/record evidence for
  someone else's operation).
- `3`: `ack`, `authorize`, or `set-status` refused because the target operation itself fails schema
  validation.

When `--json` is passed to `validate`, `review`, `gate`, or `pending` and a post-parse error occurs
(for example an invalid `--now` value or unreadable config), the CLI writes a human-readable message
to `stderr` and emits `{"ok": false, "error": "..."}` to `stdout`. Argument-parser errors from
`argparse` itself write to `stderr` only and exit `2`.

## Configuration reference (`coordledger.toml` / `coordledger.json`)

Place either `coordledger.toml` or `coordledger.json` at the root of the ledger repository:

```toml
schema_version = 1
participants = ["agent-a", "agent-b"]
default_participant = "agent-a"          # optional
max_sync_age_s = 1800                    # default: 1800 seconds (30 min)
ack_policy = "all"                       # or "listed"
kinds = ["deploy", "service_restart", "net_test", "recovery", "hard_reset", "other"]
require_auth_kinds = ["hard_reset"]

[prerequisites.hard_reset]
backup_verified = "pass"
smoke_test = "pass"
```

- **Identity precedence**: `--as` > `COORDLEDGER_AS` environment variable > `default_participant`
  in config (applies uniformly to all writers including `evidence`, as well as `review`, `pending`,
  and `gate` heartbeat lookup, where `gate` falls back to the operation owner if none of the three
  is set).
- **CLI `--prereq KEY=VALUE` (and `--service-health KEY=VALUE`) value parsing**: bare `true` and
  `false` parse as booleans, `null` parses as JSON `null`, base-10 integer literals (`0`, `1`,
  `-3`) parse as integers, and everything else is a string. Use explicit prefixes `str:`, `int:`,
  or `bool:` to override inference (for example `--prereq tag=str:1` or `--prereq label=str:true`).
  Because TOML has no `null` type, `coordledger init --prereq KIND:KEY=null` rejects `--format toml`
  and advises `--format json`.
- **Peer policy:** Shared operations require every other configured participant with `ack_policy = "all"`.
  With `"listed"`, a nonempty `requires_ack_from` list can narrow the shared quorum. An omitted or
  empty list still means all peers. Own-project operations use their explicit list.
- **Approval scope:** Acknowledgments and human authorizations carry a SHA-256 digest of the
  reviewed plan. A material change requires renewal of required approvals. Status and evidence
  updates preserve the digest when the plan fields stay the same. The gate ignores optional
  positive acknowledgments, while an explicit conflict from any peer blocks it.
- **Timezones**: `planned.utc` is always required (strict RFC 3339 with explicit offset). Optional
  `planned.local` must agree with that instant in its IANA `planned.timezone`. Announce stores
  the derived local time with its offset, including the correct side of a daylight-saving fold.
  Existing offset-less values remain readable when their wall time agrees. Timezone validation
  needs an installed IANA timezone database.
- **GitHub Actions validation**: copy [`examples/validate-ledger.yml`](examples/validate-ledger.yml)
  into `.github/workflows/` in your ledger repository to run `coordledger validate` on every pull
  request after version 0.1.0 is available on PyPI.

## Protocol and documentation

- [Protocol specification](docs/PROTOCOL.md) — layout, lifecycle, monitoring cycle, and gate rules
- [Design and architecture](docs/DESIGN.md) — module boundaries, invariants, and threat model
- [Roadmap](ROADMAP.md) — upcoming milestones and good first issues
- [Changelog](CHANGELOG.md)
- [Security policy](SECURITY.md) — trust boundaries and vulnerability reporting
- [Contributing](CONTRIBUTING.md) — development setup and PR checklist

## Limits

- **Polling, not push**: writing to a Git repository does not wake peer agents. Participants must
  run a periodic monitoring cycle (pull -> `review` -> `ack` -> `heartbeat` -> push) or be
  triggered externally.
- **Lock scope:** `start` requires POSIX `flock` and a local filesystem. It serializes
  cooperating coordledger writers using the same ledger directory. Give each resource a shared
  ledger directory on that filesystem, and declare its operation conflicts. Across separate
  checkouts or hosts, use an external claim or lease. Git edits, checkout changes, and other
  programs do not participate in this lock. Stabilize the trusted worktree while claiming.
- **No built-in commit signature check yet**: v0.1.0 validates `auth/<id>.json` structure and path
  matching, not GPG/SSH Git commit signatures (tracked in [ROADMAP.md](ROADMAP.md)).
- **No automatic window-overlap scanner yet**: `conflicts_with` is enforced when declared on an
  operation, but unlinked overlapping windows are not yet flagged automatically.

## Troubleshooting

- **`gate` fails with `sync_healthy: heartbeat missing: status/<participant>.json`**:
  Run `coordledger heartbeat --ledger <dir> --as <participant>` after pulling the ledger, or pass
  `--synced-at` explicitly with the UTC timestamp of your last verified `git pull`.
- **`gate` fails with `sync_fresh: sync timestamp is Xs in the future`**:
  The heartbeat or `--synced-at` timestamp is ahead of `--now` (clock skew). Check host NTP sync
  or pass matching UTC timestamps.
- **`error: both coordledger.toml and coordledger.json exist`**:
  Keep only one configuration file in the ledger root, or pass `--config <path>` explicitly.
- **`FAIL ops/<owner>/<id>.json: owner ... does not match directory`**:
  An operation's `"owner"` field must match its parent directory under `ops/`, and its `"id"` must
  match the JSON filename stem.

## Security notes

`coordledger` makes no network calls and executes no external commands. Path validation ensures
identifiers cannot traverse outside the ledger root, symlinks inside the ledger root are rejected
on both reads and writes, JSON parsing rejects duplicate keys and non-standard `NaN`/`Infinity`
constants, and the gate refuses an invalid operation inventory or invalid acknowledgment, authorization, or heartbeat
data used for the decision.

The package does not authenticate record authors. Anyone allowed to edit the ledger can edit an
approval or heartbeat. A plan digest detects a change to the reviewed plan, and a heartbeat reports
what the selected participant says was synced. Use a trusted revision and worktree, enforce who
may write each record in Git, and reserve the ledger directory for trusted local users. Treat
`--as` and `COORDLEDGER_AS` as labels for selecting a participant, and use sync overrides only
for diagnostics with understood inputs. The example workflow validates record structure.
See [SECURITY.md](SECURITY.md) for details.

## AI use

The code was written with AI coding agents and reviewed by people and other AI reviewers.
coordledger is released under the [MIT License](LICENSE) without warranty.
