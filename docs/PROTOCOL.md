# coordledger protocol (v1)

`coordledger` defines a Git-native protocol for multiple autonomous agents or human operators
sharing one host or set of resources. Instead of running a central lock server, participants
read and write plain JSON files inside a shared Git repository.

Core invariant: **fail closed**. Missing acknowledgments, missing authorizations, stale clones,
failed pulls, clock skew, corrupt JSON, or unreachable remotes never count as permission. When
any check is unknown or false, the gate refuses execution and the operation is safely deferred.

## What needs coordination

| Autonomous (no coordination required) | Record + peer ack (when `impact_scope: shared`) |
|---|---|
| Reading data, running analyses, writing reports | Deploys that restart or reload shared services |
| Commits that do not disturb running services | Service restarts on shared infrastructure |
| A participant's isolated jobs (`impact_scope: own_project`) | Network interruption or failover tests |
| | Recovery operations affecting shared resources |
| | Whole-host reboots or resets (`hard_reset`) |

- `impact_scope: own_project` records the operation for auditability and does not require peer
  acknowledgments.
- `impact_scope: shared` requires explicit `ack: true` with no conflict from every peer listed in
  `requires_ack_from` (defaulting to all other configured participants).
- Kinds listed in `require_auth_kinds` (by default `["hard_reset"]`) additionally require a
  human authorization record in `auth/<operation-id>.json`.

## One-file-per-writer layout

Every record type lives in its own file owned by a single writer so concurrent participants never
produce Git merge conflicts on the same path:

```text
coordledger.toml                  ledger configuration (or coordledger.json)
ops/<participant>/<id>.json       operations owned by <participant> (only <participant> writes)
ack/<id>.<acker>.json             peer <acker>'s acknowledgment or conflict for <id>
auth/<id>.json                    explicit human authorization for <id>
evidence/<id>.json                machine-readable post-operation outcome (owner writes)
status/<participant>.json         <participant>'s latest sync and monitoring heartbeat
```

- Operation IDs follow `<prefix>-<YYYYMMDD>-<slug>` (for example `agent-a-20261013-hard-reset`).
- Directory and filename stems must match record payloads (`ops/<owner>/<id>.json` must declare
  `"owner": "<owner>"` and `"id": "<id>"`, `ack/<id>.<acker>.json` must declare
  `"operation_id": "<id>"` and `"acker": "<acker>"`, etc.). `coordledger validate` rejects any
  mismatch.

## Operation lifecycle

```text
proposed -> acknowledged -> ready -> started -> done
                                                 -> failed
         -> postponed / cancelled
```

The diagram shows the recommended progression. Reserve `started` for `coordledger start`.
Finish an active operation before moving it back to a pre-start state. An owner can reopen a
`postponed` or `failed` operation when needed.

1. **Propose (`announce`)**: the owner writes `ops/<owner>/<id>.json` with `status: "proposed"`,
   planned UTC window, backup status, rollback plan, and prerequisites.
2. **Acknowledge (`ack`)**: each peer reviews pending operations and writes
   `ack/<id>.<peer>.json` with `ack: true` (no objection) or `ack: false` plus a non-empty
   `conflict` description.
3. **Authorize (`authorize`)**: for high-risk kinds in `require_auth_kinds`, a human grants
   explicit approval recorded in `auth/<id>.json`.
4. **Prepare (`set-status`)**: once acked and prerequisites pass, the owner updates its own
   operation file to `acknowledged` or `ready`.
5. **Claim (`start`)**: pull and validate the trusted revision, record a fresh heartbeat, run
   `coordledger start <id> --as <owner>`, and execute only if it records `started` and exits 0.
   The command holds the same local lock used by ledger writers. Use `gate` for inspection.
6. **Record (`evidence`, `set-status`)**: record the outcome and set the final status
   (`done` or `failed`).

Approvals bind to a SHA-256 digest of the operation ID, owner, kind, title, services, impact,
scope, planned times, conflicts, backup, prerequisites, reviewer list, target commit, and rollback.
The encoding uses sorted JSON keys, compact separators, ASCII escaping, and UTF-8. Array order is
preserved. An old record without a digest or a mismatched positive approval needs renewal. The
digest checks plan consistency. The Git and filesystem trust boundary establishes authorship.

## Monitoring cycle and heartbeats

**Writing a file to the ledger does not push-notify or wake another participant.** Each
participant runs on its own schedule (or is nudged by an operator). On every monitoring cycle
and immediately before any disruptive action, a participant:

1. pulls the shared ledger repository from the remote;
2. runs `coordledger validate` (or `coordledger review --as <participant>`);
3. answers pending operations with `coordledger ack`;
4. writes `status/<participant>.json` via `coordledger heartbeat --as <participant>` (or
   `--sync-failed` if the pull failed);
5. commits and pushes its own files.

When `coordledger gate <id>` runs without `--synced-at`, it reads `status/<participant>.json`
(for `--as`, else `COORDLEDGER_AS`, else `default_participant`, else the operation owner) to verify
both `sync_ok != false` and `0 <= now - heartbeat.at <= max_sync_age_s`. A missing, unreadable,
symlinked, failed, future-dated, or stale heartbeat fails the gate closed.

## Fail-closed gate rules

`coordledger.check.evaluate_gate` returns `ok: true` if and only if every applicable check passes:

1. **Schema valid (`schema_valid`)**: operation passes full schema and config validation.
2. **Runnable status (`status_runnable`)**: status is `acknowledged`, `ready`, or `in_progress`.
3. **Sync healthy (`sync_healthy`)**: latest sync succeeded (`sync_ok` not `false`).
4. **Sync fresh (`sync_fresh`)**: `0 <= now - fetched_at <= max_sync_age_s` (default 1800 s).
5. **Within window (`within_window`)**: `planned.utc <= now <= planned.utc + planned.window_s`.
6. **Backup ready (`backup_ready`)**: `backup.ready === true`.
7. **Rollback documented (`rollback_present`)**: `rollback` is a non-empty plan (>= 3 chars).
8. **Configured prerequisites (`prereq_<key>`)**: for the operation's `kind`, every key/value pair
   defined in `[prerequisites.<kind>]` is explicitly present in `prerequisites` and matches
   exactly (strict type matching, so booleans never match integers and missing keys never match
   `null`).
9. **Human authorization (`owner_authorized`)**: when `kind` is in `require_auth_kinds` (or
   `--require-auth` is passed), a valid `auth/<id>.json` with `owner_authorized: true` exists.
   Even for kinds not in `require_auth_kinds` (or when `--no-require-auth` is passed), an existing
   corrupt, mismatched, or explicitly revoked (`owner_authorized: false`) `auth/<id>.json` fails
   the gate closed.
10. **Peer acknowledgments (`ack_<peer>`)**: shared operations require all peers by default.
    Only `ack_policy = "listed"` with a nonempty list narrows that set. Each required peer has a valid
    `ack/<id>.<peer>.json` with `ack: true` and no conflict. Self-acknowledgments by the operation
    owner are ignored by `evaluate_gate` and rejected by `validate`.
    The gate ignores optional positive acknowledgments, while an explicit conflict from any peer blocks it.
11. **No conflicts and valid ack records (`no_conflict`, `acks_valid`)**: no valid acknowledgment
    from *any* participant (even one not in `requires_ack_from`, and even when `--no-require-ack`
    is passed) flags a non-empty `conflict`, and no corrupt, symlinked, or duplicate ack record
    exists for the operation (`acks_valid`).
12. **No active conflicting operation (`no_active_conflict_op`, `ops_valid`)**: the gate and
    `validate` apply the same schema, path, ownership, and ID uniqueness rules to all operation
    files. Either direction of a declared conflict blocks while the other operation has status
    `started` or `in_progress`. A reference may name a future operation that has not been announced.

## Participant isolation

Each participant touches only its own directories and files in the ledger (`ops/<self>/`,
`ack/<op>.<self>.json`, `status/<self>.json`, and `evidence/<self-op>.json`). Paired with Git
branch protection and `CODEOWNERS` or PR checks running `coordledger validate`, teams can enforce
write boundaries at merge time.
