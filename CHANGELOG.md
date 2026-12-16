# coordledger changelog

## Unreleased

- New opt-in `claim_push = true` ledger setting (and `start --push`, `init --claim-push`): `start` commits the `started` record and pushes it to `claim_remote` (default `origin`). The remote decides who claimed first across clones: a rejected push means NO and the local claim is rolled back (new check `claim_pushed`). Off by default, so ledgers without a remote are unchanged. Suggested by a reader of the launch article.
- Reconcile a timed-out claim push against the exact remote branch before rolling back. If it cannot be verified, refuse execution and retain the local claim with its SHA for operator recovery ([#22](https://github.com/javadzareei/coordledger/issues/22)).
- `gate` and `start` now refuse while another participant's `shared` operation is `started` or `in_progress` in an overlapping planned window, even when nobody declared a conflict (new check `no_shared_overlap`). Suggested by a reader of the launch article.
- `gate --synced-at` can no longer override a heartbeat that reports a failed sync; it still replaces a missing one.
- `heartbeat` records the ledger clone's Git `HEAD` as `commit` when `--commit` is not given. The gate checks a heartbeat's commit against the clone's history and fails closed when the clone does not have it (Git work trees only).
- `validate` reports two active operations by different owners that declare a conflict or share an overlapping window, which can happen when two clones each start one before pushing. The `start` lock is local to one machine, as the README says.
- A stray file under `ops/` (non-JSON file, extra subdirectory) no longer makes every gate say NO; the gate lists it under `warnings`, and `validate` still fails on it. Broken or invalid operation records still block.
- Writes now flush the directory after the atomic rename, so a new record survives a crash.
- A test keeps the bundled JSON Schemas in step with the validator; the README says they are for other tools.
- The README opening now calls coordledger a shared checklist for cooperating agents, not access control.
- `announce --overwrite` is stricter about replacing a record that fails validation; when it refuses, fix or remove the file by hand.
- Writes open each parent directory without following symlinks (POSIX), so a directory swapped for a symlink after the path checks is refused.
- `write_evidence` in the Python API now requires a participant (argument, `COORDLEDGER_AS` or `default_participant`), as the CLI already did.
- Acknowledgments and authorizations record `plan_digest_version`; a record with an unsupported version is refused, so a future change to the digest's canonical form cannot pass as a match. Records without the field are read as version 1.
- The README, PROTOCOL and SECURITY.md say that `gate` and the other read commands take no lock, and that heartbeats are self-asserted.

## 0.1.2 (2026-12-16)

Stricter status rules and gate checks. Ledgers that relied on the old, looser behaviour may need small changes.

- `set-status in_progress` now requires an operation that was claimed with `start`, and `announce` can no longer create an operation that is already `started` or `in_progress`.
- A `done`, `cancelled` or `failed` operation can no longer be moved back to another status or overwritten with `announce --overwrite`; announce a new operation instead.
- `gate` now says NO for an operation that is already `in_progress` (it already did for `started`).
- A heartbeat must record `sync_ok: true` to count as a healthy sync; a missing value now fails the gate.
- An explicit `--config` can no longer drop or relax rules from the ledger's own config (required authorizations, participants, `max_sync_age_s`, `ack_policy`, prerequisites).
- `gate --no-require-auth` now reports the skipped authorization under `waivers` (JSON) and prints it.
- Pin the GitHub Actions validation template to the published 0.1.2 release.

## 0.1.1 (2026-12-15)

Documentation release. The code is unchanged from 0.1.0.

- Rewrite the top of the README: a short example of the gate saying no, badges, and the install line.
- Use absolute links in the README so they work on PyPI.
- Pin the GitHub Actions validation template to the published 0.1.1 release.
- Add Related tools and Contributing sections to the README.

## 0.1.0 (2026-12-06)

- Record operations, approvals, heartbeats, and recovery evidence in a Git ledger.
- Validate record structure, required peer approvals, plan digests, timing, and declared conflicts.
- Check and claim an operation under one local POSIX lock.
- Ship JSON Schemas, an example ledger, and a GitHub Actions validation template.
