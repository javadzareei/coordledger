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
   The command holds the same local lock used by ledger writers. Use `gate` for inspection; it
   reads without the lock, so its answer is advice and `start` decides.
   With `claim_push = true` (or `start --push`), `start` also commits only the operation file
   (`coordledger: start <id>`) and pushes that exact commit to the same branch on `claim_remote`.
   Use one push destination and a branch protected against force-pushes and deletion. A rejected
   push restores the previous local commit and record. The branch moves back only while the claim is
   its last commit (a compare-and-swap); after a commit by another process, `start` restores the
   record, leaves the claim commit in place and names it, so a person can undo it before the next
   push. A detached HEAD, missing remote, or ledger
   outside Git makes `start` say NO without pushing. Hooks and signing are skipped for this commit.
   An explicit `--config` cannot turn `claim_push` off or change `claim_remote`.

   A push is refused only when Git's own status line for the pushed branch says `[rejected]` or
   `[remote rejected]`; text that a server hook prints does not count. On a 60-second push timeout,
   or any other failed push, a bounded probe queries the exact push destination, not the
   clone's cached tracking ref or the remote's possibly different fetch URL. The exact claim at the
   observed remote tip can be recovered as YES if the remaining gate checks still pass. An
   advanced branch is not enough, even if it includes the claim: the operation or other gate
   inputs may have changed. A competing tip outside the claim's ancestry (and not containing
   the claim) means this push cannot fast-forward, so the caller rolls back. An old tip, missing
   ref, unreachable probe, or unverified ancestry does not prove the push failed.
   `start` returns NO and prints the SHA, keeping the local claim in these unresolved cases.
   Pause execution and retries, inspect the exact remote branch for that SHA and the current
   operation status, cancel an abandoned active claim there, and reconcile the local checkout
   before attempting a new claim. Probing does not push again or update a local tracking ref,
   tag, or `FETCH_HEAD`.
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

`coordledger heartbeat` records the ledger clone's `HEAD` as `commit` when the ledger is in a Git
work tree (or the value of `--commit`). When the gate reads a heartbeat with a `commit` inside a
Git work tree, that commit must be `HEAD` or one of its ancestors; a clone reset behind the commit
it reported, one that never had it, or a repository with no commits yet fails `sync_healthy`.
Outside Git, or when Git is not installed, the commit is not checked. A clone that Git cannot read
is not "outside Git": when Git refuses it (for example because it belongs to another account), does
not answer in time, cannot read the commit `HEAD` names, finds a repository but no work tree at the
ledger, or reports another error, `sync_healthy` fails with that message, and `coordledger heartbeat`
stops instead of leaving `commit` out. So keep a ledger either in a work tree or outside Git, not
in a bare repository. If you trust a clone that belongs to another account, add it to
`safe.directory` in your own Git configuration; that setting is honoured. Git reads that clone's
configuration then, but nothing is fetched and no program named in it is run. A repository that uses
SHA-256 has no commit that fits the ledger format, so its heartbeats have no `commit`.

`--synced-at` replaces a missing heartbeat for diagnostics, but if the participant's heartbeat
reports `sync_ok: false`, the gate still fails `sync_healthy`.

## Fail-closed gate rules

`coordledger.check.evaluate_gate` returns `ok: true` if and only if every applicable check passes:

1. **Schema valid (`schema_valid`)**: operation passes full schema and config validation.
2. **Runnable status (`status_runnable`)**: status is `acknowledged` or `ready`. An operation that is
   already `started` or `in_progress` is not runnable again, and a finished one (`done`, `cancelled`,
   `failed`) can never return to a runnable status; announce a new operation instead.
3. **Sync healthy (`sync_healthy`)**: the latest heartbeat records `sync_ok: true`. A missing
   `sync_ok` counts as unhealthy.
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
   the gate closed. When `--no-require-auth` skips an authorization the ledger's config asks for,
   the result lists it under `waivers` and the text output prints it.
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
    Files under `ops/` that cannot be operation records (a non-JSON file, an extra subdirectory,
    a file directly under `ops/`) are listed as gate `warnings` and fail only `validate`. A broken
    or invalid `.json` operation record still fails `ops_valid`, because it could hide a
    conflicting operation.
13. **No overlapping shared operation (`no_shared_overlap`)**: even when nobody declared a
    conflict, the gate refuses while another participant's operation has status `started` or
    `in_progress`, either that operation or this one is `shared`, and the two planned windows
    overlap. An operation that is still active after its planned window has not ended, so its
    window counts as open until now: it keeps blocking until its owner sets its status to `done`,
    `failed` or `cancelled`. An unreadable window on either operation also blocks. This is the
    same rule `validate` applies to two active operations. With `compare_shared_services = true`
    in the ledger config, a shared operation conflicts only when both operations name the same
    `services` entry, compared without surrounding blanks and without upper or lower
    case (`api`, `api ` and `API` are one service), and the reason names that service; an
    operation with an empty or missing `services` list still conflicts with everything. The setting is off by default and `--config`
    cannot turn it on when the ledger's own config leaves it off.
14. **Same owner, two active operations (`same_owner_active`)**: the gate never blocks an
    operation because the same owner has another one, but it says so: while another operation
    of the same owner is `started` or `in_progress` in an overlapping planned window, the
    answer carries a `same_owner_active` note that names that operation and its window. The
    answer and the exit code stay as they are. Because nothing stops two sessions that share
    one name from touching the same service at once, one name per session is the safe way.

## Participant isolation

Each participant touches only its own directories and files in the ledger (`ops/<self>/`,
`ack/<op>.<self>.json`, `status/<self>.json`, and `evidence/<self-op>.json`). Paired with Git
branch protection and `CODEOWNERS` or PR checks running `coordledger validate`, teams can enforce
write boundaries at merge time.

## Schema conformance and runtime validation

The development suite passes shared synthetic examples for all five record types
through the bundled Draft 2020-12 schemas (with date-time format checking) and
`coordledger validate`. Valid records, missing required fields, unknown fields,
and boolean schema versions are tested. The schema checker is a development
only dependency. The runtime remains standard-library only.

A schema-valid record is not necessarily valid in a ledger. Python additionally
checks configured participants and kinds, record paths and ownership, references
between records, and time-zone/local-time consistency. The execution gate also
checks freshness, approvals, conflicts, prerequisites and plan digests; JSON
Schema alone never authorizes execution. The Python validator requires actual
integers where specified, while JSON Schema also accepts mathematically integral
JSON numbers such as 1.0. The conformance fixtures test the shared contract, not
an equivalence claim for every possible JSON input.
