# Security Policy

## Scope and security model

`coordledger` is a local, offline coordination validator and fail-closed gate for JSON records
stored in a Git repository. It makes no outbound network requests and runs no shell commands.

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
4. **Path traversal, symlinks, and malformed input**:
   - Operation IDs and participant names are restricted to safe lowercase ASCII patterns without
     path separators, dots, or trailing newlines, and symlinks inside the ledger root are rejected
     on both reads and writes (never followed outside or across ledger directories).
   - Strict JSON parsing rejects duplicate keys and non-standard numeric constants. The gate
     checks the whole operation inventory and the approval and heartbeat records used for its
     decision. It refuses a relevant revoked authorization or an invalid record.

5. **Execution claims and local filesystems**:
   - Use `start` for unattended local execution. It holds the ledger directory's POSIX lock
     across the gate and claim for cooperating writers. Git checkouts and other programs do
     not take that lock. Use a stable trusted worktree with no untrusted local writers.
     Separate worktrees or hosts require external coordination.

## Reporting a vulnerability

If you discover a security issue (such as a gate bypass, path traversal, or schema validation flaw):

- Do **not** open a public issue with exploit details before a fix is available.
- Report it privately via GitHub Security Advisories on the repository ("Security" -> "Report a
  vulnerability"), including minimal reproduction steps and the affected version.
- Expect an initial acknowledgement within 7 days.
