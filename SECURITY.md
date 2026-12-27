# Security Policy

## Scope and security model

`coordledger` is a local, offline coordination validator and fail-closed gate for JSON records
stored in a Git repository. It never starts a shell itself: every external command is `git`, started
directly with an argument list. Git may start other programs that your Git configuration names,
such as clean filters or credential helpers, some of them through a shell. By default `coordledger`
also makes no network requests:

- **Network access happens only with claim pushes**, that is `coordledger start --push`, or any
  `start` when the ledger sets `claim_push = true` (`coordledger init --claim-push`). The claim is
  committed locally and sent with `git push` to the ledger's `claim_remote` (default `origin`). If
  that push times out, or fails without a clear refusal from the remote, `coordledger` tries to find
  out whether the claim arrived: if the push URL is unambiguous, it runs `git ls-remote` against it,
  and `git fetch` from it if the branch tip it reports is a commit the clone does not have. If it
  cannot tell, it reports the outcome as unknown and keeps the local claim.
- **Local `git` calls**: heartbeats run `git rev-parse` and `git merge-base` to record `HEAD` and
  check a heartbeat's commit against the clone's history, and claim pushes also run `git add`,
  `git commit` and `git reset` on the claim record, `git update-ref` to drop a claim commit the
  remote refused, and read-only calls that inspect the branch, the remote's URL and commits.
  Heartbeat calls ignore system and global Git config, except your own `safe.directory` entries
  (read only when Git refuses a clone that belongs to another account); claim-push calls run with
  Git hooks, `core.fsmonitor`, commit signing and the `ext::` transport disabled. Outside a Git
  clone, or without Git, the heartbeat check is skipped; a clone that Git cannot read fails it.

### Security boundaries to keep in mind

1. **Ledger write permissions live in Git, not in `coordledger`**:
   - `coordledger validate` enforces that each file's payload matches its directory and filename
     (for example, `ops/agent-a/<id>.json` must have `"owner": "agent-a"`), and `evaluate_gate`
     ignores self-acknowledgments.
   - However, anyone with direct push access to the default branch of your ledger repository can
     modify `auth/<id>.json` or another participant's `ack/` file unless you enforce branch
     protection, `CODEOWNERS`, required pull-request reviews, and signed commits on your Git host.
2. **Plan consistency and record provenance**:
   - Every new approval binds to a plan digest. The package does not authenticate writers
     or cryptographically verify Git signatures. Operate on a trusted revision and protect
     the config, operation, acknowledgment, authorization, and heartbeat namespaces.
3. **Sync freshness relies on the caller pulling before checking the gate**:
   - `coordledger gate` never runs `git pull` on its own. Your automation must pull the repository
     and update `status/<participant>.json` (or pass `--synced-at` from a verified pull step)
     immediately before invoking `coordledger gate`.
   - A heartbeat is self-asserted: coordledger cannot tell whether the pull it reports really
     happened. In a Git work tree it records the clone's `HEAD` commit and the gate fails closed
     when that commit is not in the clone's history or Git cannot read the clone, which catches a
     heartbeat copied from another clone but not a participant that writes a false one. `--synced-at` cannot override a
     heartbeat that reports a failed sync.
4. **Path traversal, symlinks, and malformed input**:
   - Operation IDs and participant names are restricted to safe lowercase ASCII patterns without
     path separators, dots, or trailing newlines, and symlinks inside the ledger root are rejected
     on both reads and writes (never followed outside or across ledger directories).
   - Strict JSON parsing rejects duplicate keys and non-standard numeric constants. The gate
     checks the whole operation inventory and the approval and heartbeat records used for its
     decision. It refuses a relevant revoked authorization or an invalid record.

5. **Execution claims and local filesystems**:
   - Use `start` for unattended local execution. It holds the ledger directory's POSIX lock
     across the gate and claim for cooperating writers. `gate` and the other read commands take
     no lock. Writes open each parent directory without following symlinks, so a directory
     swapped for a symlink after the path checks is refused. Git checkouts and other programs do
     not take that lock. Use a stable trusted worktree with no untrusted local writers.
     Separate worktrees or hosts require external coordination.

## Reporting a vulnerability

If you discover a security issue (such as a gate bypass, path traversal, or schema validation flaw):

- Do **not** open a public issue with exploit details before a fix is available.
- Report it privately via GitHub Security Advisories on the repository ("Security" -> "Report a
  vulnerability"), including minimal reproduction steps and the affected version.
- Expect an initial acknowledgement within 7 days.
