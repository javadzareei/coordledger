"""Tests for the trust-model fixes: failed syncs, stray files, commits, overlaps and schemas."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_gate import _setup_ready_ledger

from coordledger import gitinfo
from coordledger.check import (
    _ACK_FIELDS,
    _AUTH_FIELDS,
    _EVIDENCE_FIELDS,
    _HEARTBEAT_FIELDS,
    _OPERATION_FIELDS,
    load_config,
    load_schema,
    parse_timestamp,
)
from coordledger.cli import main
from coordledger.gate import check_gate, load_sync_from_heartbeat, validate_ledger
from coordledger.gitinfo import GitCheckError, commit_in_history, head_commit
from coordledger.ops import announce_operation, set_operation_status, write_heartbeat

NOW = parse_timestamp("2026-10-13T07:35:00Z")
HAS_GIT = shutil.which("git") is not None


def _git(root: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _set_status(ledger: Path, owner: str, op_id: str, status: str) -> None:
    path = ledger / "ops" / owner / f"{op_id}.json"
    rec = json.loads(path.read_text())
    rec["status"] = status
    path.write_text(json.dumps(rec, indent=2) + "\n")


def _announce_b(ledger: Path, op_id: str, **over: object) -> None:
    kwargs: dict[str, object] = {
        "op_id": op_id,
        "kind": "deploy",
        "title": "Worker restart",
        "services": ["worker"],
        "impact_scope": "shared",
        "utc": "2026-10-13T07:20:00Z",
        "window_s": 3600,
        "rollback": "Start the previous build",
        "backup_ready": True,
        "status": "ready",
    }
    kwargs.update(over)
    announce_operation(ledger, "agent-b", **kwargs)  # type: ignore[arg-type]


def test_synced_at_cannot_override_failed_heartbeat(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    assert NOW is not None
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", sync_ok=False, note="pull failed")
    res = check_gate(ledger, op_id, now=NOW, synced_at=NOW - 60)
    assert not res["ok"]
    assert res["checks"]["sync_healthy"] is False
    assert any("cannot override a failed sync" in r for r in res["reasons"])
    assert res["sync_source"] == "status/agent-a.json"

    # A missing heartbeat can still be replaced by an explicit sync time.
    (ledger / "status" / "agent-a.json").unlink()
    res_missing = check_gate(ledger, op_id, now=NOW, synced_at=NOW - 60)
    assert res_missing["ok"], res_missing["reasons"]
    assert res_missing["sync_source"] == "cli:--synced-at"


def test_stray_ops_files_warn_but_broken_records_still_block(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    assert NOW is not None
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z")
    (ledger / "ops" / "agent-b").mkdir(exist_ok=True)
    (ledger / "ops" / "agent-b" / "notes.txt").write_text("scratch\n")
    (ledger / "ops" / "README.md").write_text("ledger notes\n")
    (ledger / "ops" / "agent-b" / "drafts").mkdir()

    res = check_gate(ledger, op_id, now=NOW)
    assert res["ok"], res["reasons"]
    warnings = res.get("warnings", [])
    assert any("ops/agent-b/notes.txt" in w for w in warnings)
    assert any("ops/README.md" in w for w in warnings)
    assert any("ops/agent-b/drafts" in w for w in warnings)

    # validate still reports every stray file.
    results = dict(validate_ledger(ledger))
    assert results["ops/agent-b/notes.txt"]
    assert results["ops/README.md"]

    # A broken record could hide a conflicting operation, so it still blocks.
    (ledger / "ops" / "agent-b" / "agent-b-20261013-broken.json").write_text("{not json")
    res_broken = check_gate(ledger, op_id, now=NOW)
    assert not res_broken["ok"]
    assert res_broken["checks"]["ops_valid"] is False

    # So does a record with an unknown field.
    (ledger / "ops" / "agent-b" / "agent-b-20261013-broken.json").unlink()
    _announce_b(ledger, "agent-b-20261013-extra", impact_scope="own_project")
    path = ledger / "ops" / "agent-b" / "agent-b-20261013-extra.json"
    rec = json.loads(path.read_text())
    rec["surprise"] = True
    path.write_text(json.dumps(rec))
    res_invalid = check_gate(ledger, op_id, now=NOW)
    assert res_invalid["checks"]["ops_valid"] is False


def test_gate_cli_prints_warnings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z")
    (ledger / "ops" / "agent-a" / "notes.txt").write_text("scratch\n")
    rc = main(["gate", op_id, "--ledger", str(ledger), "--now", "2026-10-13T07:35:00Z"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "warning: ops/agent-a/notes.txt" in out


def test_validate_reports_two_active_overlapping_operations(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    other = "agent-b-20261013-worker-restart"
    _announce_b(ledger, other)
    _set_status(ledger, "agent-a", op_id, "started")
    _set_status(ledger, "agent-b", other, "in_progress")

    results = dict(validate_ledger(ledger))
    a_rel = f"ops/agent-a/{op_id}.json"
    b_rel = f"ops/agent-b/{other}.json"
    assert any(b_rel in e and "active at the same time" in e for e in results[a_rel])
    assert any(a_rel in e and "active at the same time" in e for e in results[b_rel])

    # Windows that do not overlap are fine while nobody is late.
    _set_status(ledger, "agent-b", other, "ready")
    rec_path = ledger / "ops" / "agent-b" / f"{other}.json"
    rec = json.loads(rec_path.read_text())
    rec["planned"]["utc"] = "2026-10-13T12:00:00Z"
    rec["status"] = "in_progress"
    rec_path.write_text(json.dumps(rec, indent=2) + "\n")
    results = dict(validate_ledger(ledger, now=NOW))
    assert not results[a_rel]
    assert not results[b_rel]

    # An hour into the second window the first operation is still active, so both run at once.
    later = parse_timestamp("2026-10-13T13:00:00Z")
    results = dict(validate_ledger(ledger, now=later))
    assert any(f"past its planned window: {a_rel}" in e for e in results[a_rel])
    assert any(f"past its planned window: {a_rel}" in e for e in results[b_rel])

    # Without ``now`` the current time counts, which is after both windows.
    assert dict(validate_ledger(ledger))[a_rel]

    # Once one of them is finished, nothing is reported.
    set_operation_status(ledger, "agent-b", other, "done")
    results = dict(validate_ledger(ledger))
    assert not results[a_rel]


def test_validate_reports_declared_conflict_between_active_operations(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    other = "agent-b-20261013-db-migration"
    _announce_b(
        ledger,
        other,
        impact_scope="own_project",
        utc="2026-10-13T12:00:00Z",
        conflicts_with=[op_id],
    )
    _set_status(ledger, "agent-a", op_id, "in_progress")
    _set_status(ledger, "agent-b", other, "started")
    results = dict(validate_ledger(ledger))
    assert any("declared as conflicting" in e for e in results[f"ops/agent-a/{op_id}.json"])


def test_heartbeat_records_and_checks_commit_in_git_clone(tmp_path: Path) -> None:
    if not HAS_GIT:
        pytest.skip("git is not installed")
    ledger, op_id = _setup_ready_ledger(tmp_path)
    assert NOW is not None
    _git(ledger, "init", "-q")
    first = _commit_all(ledger, "ledger")
    assert head_commit(ledger) == first

    rc = main(
        ["heartbeat", "--ledger", str(ledger), "--as", "agent-a", "--at", "2026-10-13T07:34:00Z"]
    )
    assert rc == 0
    hb = json.loads((ledger / "status" / "agent-a.json").read_text())
    assert hb["commit"] == first
    assert load_sync_from_heartbeat(ledger, "agent-a", load_config(ledger))["commit"] == first

    second = _commit_all(ledger, "heartbeat")
    assert commit_in_history(ledger, first) is True
    res = check_gate(ledger, op_id, now=NOW)
    assert res["ok"], res["reasons"]

    # A heartbeat that names a commit this clone does not have fails closed.
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="1" * 40)
    res_unknown = check_gate(ledger, op_id, now=NOW)
    assert not res_unknown["ok"]
    assert any("not in this clone's history" in r for r in res_unknown["reasons"])

    # So does a clone reset behind the commit its heartbeat reported.
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit=second)
    _git(ledger, "reset", "-q", "--hard", first)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit=second)
    assert commit_in_history(ledger, second) is False
    res_behind = check_gate(ledger, op_id, now=NOW)
    assert not res_behind["ok"]


def test_heartbeat_commit_not_checked_outside_git(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    assert NOW is not None
    if HAS_GIT and head_commit(ledger) is not None:
        pytest.skip("temporary directory is inside a Git work tree")
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="abcdef1")
    assert commit_in_history(ledger, "abcdef1") is None
    res = check_gate(ledger, op_id, now=NOW)
    assert res["ok"], res["reasons"]


def test_heartbeat_cli_leaves_commit_out_outside_git(tmp_path: Path) -> None:
    ledger, _ = _setup_ready_ledger(tmp_path)
    if HAS_GIT and head_commit(ledger) is not None:
        pytest.skip("temporary directory is inside a Git work tree")
    assert main(["heartbeat", "--ledger", str(ledger), "--as", "agent-a"]) == 0
    hb = json.loads((ledger / "status" / "agent-a.json").read_text())
    assert "commit" not in hb


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("operation", _OPERATION_FIELDS),
        ("ack", _ACK_FIELDS),
        ("auth", _AUTH_FIELDS),
        ("heartbeat", _HEARTBEAT_FIELDS),
        ("evidence", _EVIDENCE_FIELDS),
    ],
)
def test_bundled_schemas_match_the_validator_fields(name: str, fields: frozenset[str]) -> None:
    schema = load_schema(name)
    assert set(schema["properties"]) == set(fields)
    assert set(schema["required"]) <= set(fields)


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_heartbeat_commit_fails_in_a_repository_with_no_commits(tmp_path: Path) -> None:
    """A clone with no commits has no history, so no recorded commit can be in it."""
    ledger, op_id = _setup_ready_ledger(tmp_path)
    assert NOW is not None
    subprocess.run(["git", "init", "-q", str(ledger)], check=True)
    assert head_commit(ledger) is None
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="abcdef1")
    assert commit_in_history(ledger, "abcdef1") is False
    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("not in this clone's history" in r for r in res["reasons"])


def _cloned_ledger(tmp_path: Path) -> tuple[Path, str]:
    """A ready ledger in a Git clone whose heartbeat names a commit the clone never had."""
    ledger, op_id = _setup_ready_ledger(tmp_path)
    _git(ledger, "init", "-q")
    _commit_all(ledger, "ledger")
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="1" * 40)
    return ledger, op_id


def _owned_by_someone_else(monkeypatch: pytest.MonkeyPatch, home: Path, git_config: str) -> None:
    # Git's own tests use this switch to see a repository as another account's.
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    home.mkdir()
    (home / "config").write_text(git_config, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "config"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_gate_fails_when_git_refuses_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger, op_id = _cloned_ledger(tmp_path / "ledger")
    _owned_by_someone_else(monkeypatch, tmp_path / "home", "")
    refusal = "dubious ownership|unsafe repository"  # the second is Git before 2.38
    probe = subprocess.run(["git", "-C", str(ledger), "rev-parse"], capture_output=True)
    if probe.returncode == 0:
        pytest.skip("this Git does not know the switch that pretends another owner")

    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert res["checks"]["sync_healthy"] is False
    assert any(re.search(refusal, r) for r in res["reasons"])

    # A heartbeat without its commit would switch the check off, so none is written ...
    before = (ledger / "status" / "agent-a.json").read_text()
    heartbeat = ["heartbeat", "--ledger", str(ledger), "--as", "agent-a"]
    assert main(heartbeat) == 2
    assert re.search(refusal, capsys.readouterr().err)
    assert (ledger / "status" / "agent-a.json").read_text() == before

    # ... except to report a failed sync, which the gate refuses anyway.
    assert main([*heartbeat, "--sync-failed"]) == 0
    assert json.loads((ledger / "status" / "agent-a.json").read_text())["sync_ok"] is False


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_users_safe_directory_setting_is_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, op_id = _cloned_ledger(tmp_path / "ledger")
    head = head_commit(ledger)
    assert head is not None
    _owned_by_someone_else(monkeypatch, tmp_path / "home", "[safe]\n\tdirectory = *\n")
    assert head_commit(ledger) == head

    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("not in this clone's history" in r for r in res["reasons"])

    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit=head)
    res = check_gate(ledger, op_id, now=NOW)
    assert res["ok"], res["reasons"]


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_gate_fails_when_the_clone_is_broken(tmp_path: Path) -> None:
    ledger, op_id = _cloned_ledger(tmp_path)
    (ledger / ".git" / "HEAD").unlink()
    with pytest.raises(GitCheckError, match="not a git repository"):
        head_commit(ledger)
    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("Git could not check it" in r for r in res["reasons"])


def _config(ledger: Path, *settings: tuple[str, str]) -> None:
    for name, value in settings:
        _git(ledger, "config", name, value)


@pytest.mark.parametrize("foreign", [False, True])
@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_a_clone_cannot_run_a_program_through_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign: bool
) -> None:
    """Looking up a missing commit in a partial clone starts a fetch, unless that is refused."""
    ledger, op_id = _cloned_ledger(tmp_path / "ledger")
    head = head_commit(ledger)
    marker = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\n: > '{marker.as_posix()}'\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    _config(
        ledger,
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.url", ledger.as_posix()),
        ("remote.origin.promisor", "true"),
        ("remote.origin.uploadpack", program.as_posix()),
    )
    with contextlib.suppress(subprocess.CalledProcessError):
        _git(ledger, "cat-file", "-e", "1" * 40)
    if not marker.exists():
        pytest.skip("this Git does not fetch missing objects")
    marker.unlink()
    if foreign:
        _owned_by_someone_else(monkeypatch, tmp_path / "home", "[safe]\n\tdirectory = *\n")

    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("not in this clone's history" in r for r in res["reasons"])
    assert head_commit(ledger) == head
    assert not marker.exists()


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_every_git_call_refuses_transports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger, op_id = _cloned_ledger(tmp_path / "ledger")
    _owned_by_someone_else(monkeypatch, tmp_path / "home", "[safe]\n\tdirectory = *\n")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
    real_run = subprocess.run
    seen: list[tuple[str, str]] = []

    def run(cmd: list[str], **kwargs: Any) -> object:
        env = kwargs["env"]
        seen.append((env["GIT_ALLOW_PROTOCOL"], env["GIT_NO_LAZY_FETCH"]))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(gitinfo.subprocess, "run", run)
    assert not check_gate(ledger, op_id, now=NOW)["ok"]
    assert head_commit(ledger) is not None
    assert len(seen) > 4
    assert set(seen) == {("", "1")}


def _lose_head_commit(ledger: Path) -> None:
    sha = head_commit(ledger)
    assert sha is not None
    lost = ledger / ".git" / "objects" / sha[:2] / sha[2:]
    lost.chmod(0o644)  # Git writes it read-only, and Windows does not delete such a file
    lost.unlink()


def _empty_branch_file(ledger: Path) -> None:
    name = _git(ledger, "symbolic-ref", "HEAD").strip()
    (ledger / ".git" / name).write_text("", encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_lose_head_commit, "the commit that HEAD names"),
        (_empty_branch_file, "the commit that HEAD names"),
        (lambda ledger: _config(ledger, ("core.bare", "true")), "no work tree here"),
        (lambda ledger: _config(ledger, ("core.worktree", "/nowhere")), None),
    ],
    ids=["missing commit", "empty branch", "bare", "other work tree"],
)
@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_heartbeat_and_gate_stop_when_git_cannot_tell_the_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: Callable[[Path], None],
    message: str | None,
) -> None:
    ledger, op_id = _cloned_ledger(tmp_path)
    damage(ledger)

    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("Git could not check it" in r and (message or "") in r for r in res["reasons"])

    before = (ledger / "status" / "agent-a.json").read_text()
    assert main(["heartbeat", "--ledger", str(ledger), "--as", "agent-a"]) == 2
    assert "Git could not read the ledger's clone" in capsys.readouterr().err
    assert (ledger / "status" / "agent-a.json").read_text() == before


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_a_ledger_in_a_bare_repository_is_not_outside_git(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="1" * 40)
    subprocess.run(["git", "init", "-q", "--bare", str(ledger)], check=True)
    with pytest.raises(GitCheckError, match="no work tree here"):
        head_commit(ledger)
    assert not check_gate(ledger, op_id, now=NOW)["ok"]


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_heartbeat_has_no_commit_before_the_first_one(tmp_path: Path) -> None:
    ledger, _ = _setup_ready_ledger(tmp_path)
    subprocess.run(["git", "init", "-q", str(ledger)], check=True)
    assert main(["heartbeat", "--ledger", str(ledger), "--as", "agent-a"]) == 0
    assert "commit" not in json.loads((ledger / "status" / "agent-a.json").read_text())


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_heartbeat_has_no_commit_in_a_sha256_repository(tmp_path: Path) -> None:
    ledger, _ = _setup_ready_ledger(tmp_path)
    made = subprocess.run(
        ["git", "init", "-q", "--object-format=sha256", str(ledger)], capture_output=True
    )
    if made.returncode != 0:
        pytest.skip("this Git has no SHA-256 repositories")
    _commit_all(ledger, "ledger")
    assert head_commit(ledger) is None


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_an_empty_git_folder_is_not_a_clone(tmp_path: Path) -> None:
    ledger, _ = _setup_ready_ledger(tmp_path)
    if head_commit(ledger) is not None:
        pytest.skip("temporary directory is inside a Git work tree")
    (ledger / ".git").mkdir()
    assert commit_in_history(ledger, "abcdef1") is None


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_safe_directory_reaches_git_in_a_file(tmp_path: Path) -> None:
    """Git before 2.38 ignores safe.directory on the command line."""
    values = ("/srv/a b", "", 'C:/x "y"\\z', "~/ledger; # 1", "/line\nbreak")
    proc = gitinfo._git(
        tmp_path, "config", "--global", "-z", "--get-all", "safe.directory", safe=values
    )
    assert proc is not None
    assert proc.stdout.split("\0")[:-1] == list(values)
    assert not any("safe.directory=" in arg for arg in proc.args)


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_older_git_wording_for_another_accounts_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, _ = _cloned_ledger(tmp_path / "ledger")
    head = head_commit(ledger)
    _owned_by_someone_else(monkeypatch, tmp_path / "home", "[safe]\n\tdirectory = *\n")
    real_run = subprocess.run

    def run(cmd: list[str], **kwargs: object) -> object:
        proc = real_run(cmd, **kwargs)  # type: ignore[call-overload]
        proc.stderr = proc.stderr.replace("dubious ownership in", "unsafe repository")
        return proc

    monkeypatch.setattr(gitinfo.subprocess, "run", run)
    assert head_commit(ledger) == head


@pytest.mark.parametrize("stuck_command", ["rev-parse", "merge-base"])
@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
def test_gate_fails_when_git_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stuck_command: str
) -> None:
    ledger, op_id = _cloned_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit=head_commit(ledger))
    assert check_gate(ledger, op_id, now=NOW)["ok"]
    real_run = subprocess.run

    def run(cmd: list[str], **kwargs: object) -> object:
        if stuck_command in cmd:
            raise subprocess.TimeoutExpired(cmd, 10)
        return real_run(cmd, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(gitinfo.subprocess, "run", run)
    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert any("did not answer within" in r for r in res["reasons"])


def test_heartbeat_commit_not_checked_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", commit="abcdef1")

    def run(cmd: list[str], **kwargs: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(gitinfo.subprocess, "run", run)
    assert head_commit(ledger) is None
    res = check_gate(ledger, op_id, now=NOW)
    assert res["ok"], res["reasons"]


def test_gate_refuses_what_validate_would_flag(tmp_path: Path) -> None:
    # agent-a's shared reboot is ready while agent-b's own_project migration is running.
    ledger, op_id = _setup_ready_ledger(tmp_path)
    other = "agent-b-20261013-migration"
    _announce_b(ledger, other, impact_scope="own_project")
    _set_status(ledger, "agent-b", other, "started")
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z")

    res = check_gate(ledger, op_id, now=NOW)
    assert not res["ok"]
    assert res["checks"]["no_shared_overlap"] is False

    # This is the pair validate reports once both are active.
    _set_status(ledger, "agent-a", op_id, "started")
    results = dict(validate_ledger(ledger))
    assert any("active at the same time" in e for e in results[f"ops/agent-a/{op_id}.json"])
