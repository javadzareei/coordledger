"""Tests for push-as-lock claims: ``start`` commits and pushes, and a failed push means NO."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from coordledger import (
    ConfigError,
    announce_operation,
    gitclaim,
    init_ledger,
    load_config,
    load_json,
    ops,
    start_operation,
    write_heartbeat,
)
from coordledger.check import parse_config
from coordledger.cli import main

pytestmark = [
    pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed"),
    pytest.mark.skipif(
        os.name != "posix",
        reason="start refuses on Windows: it requires a local filesystem with POSIX flock",
    ),
]

FIRST = "agent-a-20261013-first"
SECOND = "agent-b-20261013-second"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def make_clone(remote: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(dest)], check=True, capture_output=True)
    git(dest, "config", "user.name", "Test Agent")
    git(dest, "config", "user.email", "agent@example.invalid")
    return dest


def op_path(clone: Path, owner: str, op_id: str) -> Path:
    return clone / "ledger" / "ops" / owner / f"{op_id}.json"


@pytest.fixture
def two_clones(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare remote holding a claim_push ledger with two conflicting ready operations."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    first = make_clone(remote, tmp_path / "a")
    git(first, "checkout", "-q", "-b", "main")
    ledger = first / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"], claim_push=True)
    utc = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    common = {
        "kind": "deploy", "title": "Example", "impact_scope": "own_project", "utc": utc,
        "window_s": 900, "rollback": "Restore previous revision", "backup_ready": True,
        "status": "ready",
    }
    announce_operation(ledger, "agent-a", op_id=FIRST, conflicts_with=[SECOND], **common)
    announce_operation(ledger, "agent-b", op_id=SECOND, conflicts_with=[FIRST], **common)
    write_heartbeat(ledger, "agent-a")
    write_heartbeat(ledger, "agent-b")
    git(first, "add", "-A")
    git(first, "commit", "-q", "-m", "ledger")
    git(first, "push", "-q", "origin", "main")
    second = make_clone(remote, tmp_path / "b")
    return remote, first, second


def test_start_pushes_the_claim(two_clones: tuple[Path, Path, Path]) -> None:
    remote, first, _ = two_clones
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert result["ok"], result["reasons"]
    assert result["checks"]["claim_pushed"] is True
    assert result["claim"]["remote"] == "origin" and result["claim"]["branch"] == "main"
    assert git(remote, "rev-parse", "main") == git(first, "rev-parse", "HEAD") == result["claim"]["commit"]
    shown = git(remote, "show", f"main:ledger/ops/agent-a/{FIRST}.json")
    assert json.loads(shown)["status"] == "started"
    assert git(first, "log", "-1", "--format=%s") == f"coordledger: start {FIRST}"


def test_second_clone_loses_the_race_and_rolls_back(two_clones: tuple[Path, Path, Path]) -> None:
    _, first, second = two_clones
    assert start_operation(first / "ledger", FIRST, participant="agent-a")["ok"]

    head_before = git(second, "rev-parse", "HEAD")
    bytes_before = op_path(second, "agent-b", SECOND).read_bytes()
    result = start_operation(second / "ledger", SECOND, participant="agent-b")
    assert not result["ok"]
    assert result["checks"]["claim_pushed"] is False
    assert any("pull and run the gate again" in r for r in result["reasons"])
    assert "path" not in result
    assert git(second, "rev-parse", "HEAD") == head_before
    assert op_path(second, "agent-b", SECOND).read_bytes() == bytes_before
    assert git(second, "status", "--porcelain") == ""

    git(second, "pull", "-q", "--ff-only")
    again = start_operation(second / "ledger", SECOND, participant="agent-b")
    assert not again["ok"]
    assert "claim_pushed" not in again["checks"]


@pytest.mark.parametrize("moment", ["during_push", "before_the_claim_is_identified"])
def test_rollback_never_removes_another_commit(
    two_clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """Something else commits in the same clone while a claim that will be refused is under way."""
    remote, first, second = two_clones
    assert start_operation(first / "ledger", FIRST, participant="agent-a")["ok"]
    remote_tip = git(remote, "rev-parse", "main")
    base = git(second, "rev-parse", "HEAD")
    bytes_before = op_path(second, "agent-b", SECOND).read_bytes()
    real_git = gitclaim._git
    done = False

    def with_a_neighbour(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        nonlocal done
        proc = real_git(cwd, *args, **kwargs)
        if args[0] == ("push" if moment == "during_push" else "commit") and not done:
            done = True
            (second / "notes.txt").write_text("unrelated\n", encoding="utf-8")
            git(second, "add", "notes.txt")
            git(second, "commit", "-q", "-m", "unrelated commit", "--", "notes.txt")
        return proc

    monkeypatch.setattr(gitclaim, "_git", with_a_neighbour)
    result = start_operation(second / "ledger", SECOND, participant="agent-b")

    assert done and not result["ok"]
    assert git(second, "log", "--format=%s", f"{base}..HEAD").splitlines() == [
        "unrelated commit", f"coordledger: start {SECOND}",
    ]
    assert git(second, "show", "HEAD:notes.txt") == "unrelated"
    assert git(remote, "rev-parse", "main") == remote_tip
    assert op_path(second, "agent-b", SECOND).read_bytes() == bytes_before
    (reason,) = [r for r in result["reasons"] if r.startswith("claim_pushed: ")]
    if moment == "during_push":
        assert git(second, "rev-parse", "HEAD~1") in reason
    else:
        assert f"coordledger: start {SECOND}" in reason
    assert "before the next push" in reason


def test_rollback_keeps_other_staged_work(two_clones: tuple[Path, Path, Path]) -> None:
    _, first, second = two_clones
    assert start_operation(first / "ledger", FIRST, participant="agent-a")["ok"]
    head = git(second, "rev-parse", "HEAD")
    (second / "draft.txt").write_text("staged by someone\n", encoding="utf-8")
    git(second, "add", "draft.txt")
    assert not start_operation(second / "ledger", SECOND, participant="agent-b")["ok"]
    assert git(second, "rev-parse", "HEAD") == head
    assert git(second, "status", "--porcelain") == "A  draft.txt"


def test_unreachable_remote_keeps_the_claim_and_says_no(
    two_clones: tuple[Path, Path, Path], tmp_path: Path,
) -> None:
    """An unreachable remote cannot show whether the claim landed, so the claim stays local."""
    _, first, _ = two_clones
    git(first, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    head = git(first, "rev-parse", "HEAD")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"] and not result["checks"]["claim_pushed"]
    reasons = " ".join(result["reasons"])
    assert "failed (" in reasons and "remote outcome unknown" in reasons and "do not run or retry" in reasons
    claim = git(first, "rev-parse", "HEAD")
    assert claim != head and claim in reasons
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"
    assert not start_operation(first / "ledger", FIRST, participant="agent-a")["ok"]


def test_git_that_cannot_start_rolls_back(
    two_clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, first, _ = two_clones
    before = op_path(first, "agent-a", FIRST).read_bytes()
    head = git(first, "rev-parse", "HEAD")
    real_git = gitclaim._git

    def no_git_for_push(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        return None if args[0] == "push" else real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(gitclaim, "_git", no_git_for_push)
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"]
    assert any(r.startswith("claim_pushed: could not push") for r in result["reasons"])
    assert op_path(first, "agent-a", FIRST).read_bytes() == before
    assert git(first, "rev-parse", "HEAD") == head
    assert git(first, "status", "--porcelain") == ""


def test_a_push_the_server_refuses_rolls_back(two_clones: tuple[Path, Path, Path]) -> None:
    """A pre-receive hook that refuses the push gives "[remote rejected]": the claim did not land."""
    remote, first, _ = two_clones
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'branch is protected' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = op_path(first, "agent-a", FIRST).read_bytes()
    head = git(first, "rev-parse", "HEAD")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"] and not result["checks"]["claim_pushed"]
    reasons = " ".join(result["reasons"])
    assert "remote outcome unknown" not in reasons
    assert "refused the claim: [remote rejected] (pre-receive hook declined)" in reasons
    assert op_path(first, "agent-a", FIRST).read_bytes() == before
    assert git(first, "rev-parse", "HEAD") == head
    assert git(first, "status", "--porcelain") == ""


def _git_that_fails_after_pushing(tmp_path: Path, *, show_output: bool = False) -> Path:
    """The wrapper from the report: it runs the real push, then fails as if the connection dropped."""
    real = shutil.which("git")
    assert real is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do if [ "$a" = "push" ]; then\n'
        f'  "{real}" "$@"{"" if show_output else " >/dev/null 2>&1"}\n'
        '  echo "fatal: the remote end hung up unexpectedly" >&2; exit 128\n'
        "fi; done\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    return bin_dir


@pytest.mark.parametrize("message", [
    "Reminder: fetch first before your next update.",
    "Documentation: [remote rejected] means a policy refusal.",
    "[rejected] non-fast-forward",
    "!\\t%s:refs/heads/main\\t[rejected] (fetch first)",
])
def test_words_from_a_server_hook_are_not_a_refusal(
    two_clones: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str,
) -> None:
    """The server accepts the claim, its hook prints words from Git's refusals, then the push fails."""
    remote, first, _ = two_clones
    hook = remote / "hooks" / "post-receive"
    hook.write_text(f"#!/bin/sh\nread old new ref\nprintf '{message}\\n' \"$new\"\n")
    hook.chmod(0o755)
    bin_dir = _git_that_fails_after_pushing(tmp_path, show_output=True)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert result["ok"], result["reasons"]
    assert result["claim"]["commit"] == git(remote, "rev-parse", "main") == git(first, "rev-parse", "HEAD")
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"


REFSPEC = "a" * 40 + ":refs/heads/main"


@pytest.mark.parametrize(("status", "refusal"), [
    (f"!\t{REFSPEC}\t[rejected] (fetch first)", "[rejected] (fetch first)"),
    (f"!\t{REFSPEC}\t[remote rejected] (hook declined)", "[remote rejected] (hook declined)"),
    (f"!\t{REFSPEC}\t[remote failure] (remote failed to report status)", None),
    (f"!\t{REFSPEC}-old\t[rejected] (fetch first)", None),
    (f" \t{REFSPEC}\t1111111..aaaaaaa", None),
    (f"remote: !\t{REFSPEC}\t[rejected] (fetch first)", None),
    ("", None),
])
def test_only_the_status_line_of_the_pushed_ref_is_a_refusal(status: str, refusal: str | None) -> None:
    assert gitclaim._refusal(f"To origin\n{status}\nDone\n", REFSPEC) == refusal


def test_a_push_that_lands_and_then_fails_is_recovered(
    two_clones: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, first, _ = two_clones
    target, problem = gitclaim.prepare(first, "origin")
    assert target is not None, problem
    path = op_path(first, "agent-a", FIRST)
    path.write_text(path.read_text().replace('"ready"', '"started"'))
    monkeypatch.setenv("PATH", f"{_git_that_fails_after_pushing(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    pushed = gitclaim.commit_and_push(target, path, f"coordledger: start {FIRST}")
    assert not pushed.rollback_commit
    assert pushed.retain_record and pushed.recovered and pushed.problem is None
    assert pushed.commit == git(remote, "rev-parse", "main") == git(first, "rev-parse", "HEAD")


def test_start_says_yes_when_the_failed_push_landed(
    two_clones: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, first, _ = two_clones
    monkeypatch.setenv("PATH", f"{_git_that_fails_after_pushing(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert result["ok"], result["reasons"]
    assert result["claim"]["commit"] == git(remote, "rev-parse", "main") == git(first, "rev-parse", "HEAD")
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"


@pytest.mark.parametrize("remote_tip", ["old_tip", "competing_tip"])
def test_a_failed_push_rolls_back_only_when_it_cannot_land(
    two_clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, remote_tip: str,
) -> None:
    remote, first, second = two_clones
    prior = git(first, "rev-parse", "HEAD")
    original = op_path(first, "agent-a", FIRST).read_bytes()
    real_git = gitclaim._git

    def hang_up(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        if args[0] == "push":
            if remote_tip == "competing_tip":
                git(second, "commit", "--allow-empty", "-m", "competing update")
                git(second, "push", "origin", "main")
            return subprocess.CompletedProcess(
                list(args), 128, "", "fatal: the remote end hung up unexpectedly\n",
            )
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(gitclaim, "_git", hang_up)
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"] and not result["checks"]["claim_pushed"]
    reasons = " ".join(result["reasons"])
    assert "failed (fatal: the remote end hung up unexpectedly)" in reasons
    if remote_tip == "competing_tip":
        assert "pull and run the gate again" in reasons
        assert git(first, "rev-parse", "HEAD") == prior
        assert op_path(first, "agent-a", FIRST).read_bytes() == original
    else:
        assert "remote outcome unknown" in reasons and "do not run or retry" in reasons
        assert git(first, "rev-parse", "HEAD") != prior
        assert git(remote, "rev-parse", "main") == prior
        assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"


def test_missing_remote_or_detached_head_means_no(two_clones: tuple[Path, Path, Path]) -> None:
    _, first, _ = two_clones
    git(first, "remote", "remove", "origin")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"]
    assert "claim_pushed: the clone has no remote named 'origin'" in result["reasons"]
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "ready"

    git(first, "checkout", "-q", "--detach")
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert "claim_pushed: the clone has no current branch (detached HEAD)" in result["reasons"]


def _local_ledger(root: Path, *, claim_push: bool) -> None:
    init_ledger(root, ["agent-a"], claim_push=claim_push)
    utc = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    announce_operation(
        root, "agent-a", op_id=FIRST, kind="deploy", title="Example", impact_scope="own_project",
        utc=utc, window_s=900, rollback="Restore previous revision", backup_ready=True, status="ready",
    )
    write_heartbeat(root, "agent-a")


def test_ledger_outside_git(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    _local_ledger(plain, claim_push=False)
    assert start_operation(plain, FIRST, participant="agent-a")["ok"]

    pushed = tmp_path / "pushed"
    _local_ledger(pushed, claim_push=True)
    result = start_operation(pushed, FIRST, participant="agent-a")
    assert not result["ok"]
    assert "claim_pushed: ledger is not inside a Git work tree" in result["reasons"]

    flagged = tmp_path / "flagged"
    _local_ledger(flagged, claim_push=False)
    assert not start_operation(flagged, FIRST, participant="agent-a", push=True)["ok"]


def test_config_round_trip_and_weakening(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a"], claim_push=True, claim_remote="upstream")
    config = load_config(tmp_path)
    assert config.claim_push and config.claim_remote == "upstream"

    weaker = tmp_path / "weaker.toml"
    weaker.write_text('participants = ["agent-a"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="turns off claim_push"):
        load_config(tmp_path, config_path=weaker)

    for bad in ("-upload-pack=x", "", 1):
        with pytest.raises(ConfigError, match="claim_remote"):
            parse_config({"participants": ["agent-a"], "claim_remote": bad})
    with pytest.raises(ConfigError, match="claim_push"):
        parse_config({"participants": ["agent-a"], "claim_push": "yes"})


@pytest.mark.parametrize(
    ("ledger_value", "side_value"), [("true", "1"), ("false", "0"), ("1", "true"), ("0", "false")]
)
def test_config_weakening_compares_prerequisite_types(
    tmp_path: Path, ledger_value: str, side_value: str
) -> None:
    # In Python True == 1 and False == 0, but the gate tells them apart.
    text = 'participants = ["agent-a"]\nkinds = ["reboot"]\n[prerequisites.reboot]\ntests_passed = {}\n'
    (tmp_path / "coordledger.toml").write_text(text.format(ledger_value), encoding="utf-8")
    side = tmp_path / "side.toml"
    side.write_text(text.format(side_value), encoding="utf-8")
    with pytest.raises(ConfigError, match="prerequisite reboot.tests_passed"):
        load_config(tmp_path, config_path=side)

    side.write_text(text.format(ledger_value), encoding="utf-8")
    load_config(tmp_path, config_path=side)


def test_cli_start_push_reports_the_remote(two_clones: tuple[Path, Path, Path]) -> None:
    _, first, _ = two_clones
    proc = subprocess.run(
        [sys.executable, "-m", "coordledger", "start", FIRST, "--push",
         "--ledger", str(first / "ledger"), "--as", "agent-a"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().endswith("pushed to origin/main)")


@pytest.mark.parametrize("separate_push_url", [False, True])
def test_cli_recovers_lost_ack_from_exact_push_destination(
    two_clones: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    separate_push_url: bool,
) -> None:
    remote, first, _ = two_clones
    if separate_push_url:
        fetch = tmp_path / "fetch.git"
        subprocess.run(["git", "clone", "--bare", str(remote), str(fetch)], check=True, capture_output=True)
        git(first, "remote", "set-url", "origin", str(fetch))
        git(first, "remote", "set-url", "--push", "origin", str(remote))
    real_git = gitclaim._git

    def push_then_timeout(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        proc = real_git(cwd, *args, **kwargs)
        if args[0] == "push":
            assert proc is not None and proc.returncode == 0, proc
            raise gitclaim._Timeout
        return proc

    monkeypatch.setattr(gitclaim, "_git", push_then_timeout)
    assert main(["start", FIRST, "--ledger", str(first / "ledger"), "--as", "agent-a", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["checks"]["claim_pushed"]
    assert result["claim"]["commit"] == git(remote, "rev-parse", "main")
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"


@pytest.mark.parametrize("failure", ["old_tip", "probe_timeout_after_landing", "competing_tip"])
def test_unconfirmed_timeout_refuses_and_only_rolls_back_when_push_cannot_land(
    two_clones: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["old_tip", "probe_timeout_after_landing", "competing_tip"],
) -> None:
    remote, first, second = two_clones
    prior = git(first, "rev-parse", "HEAD")
    original = op_path(first, "agent-a", FIRST).read_bytes()
    real_git = gitclaim._git
    claim_sha = ""

    def timeout(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        nonlocal claim_sha
        if args[0] == "push":
            claim_sha = git(first, "rev-parse", "HEAD")
            if failure == "competing_tip":
                git(second, "commit", "--allow-empty", "-m", "competing update")
                git(second, "push", "origin", "main")
            if failure == "probe_timeout_after_landing":
                sent = real_git(cwd, *args, **kwargs)
                assert sent is not None and sent.returncode == 0, sent
                git(first, "update-ref", "refs/remotes/origin/main", prior)
            raise gitclaim._Timeout
        if args[:2] == ("ls-remote", "--exit-code") and failure == "probe_timeout_after_landing":
            raise gitclaim._Timeout
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(gitclaim, "_git", timeout)
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"] and not result["checks"]["claim_pushed"]
    assert "claim" not in result and "path" not in result
    assert claim_sha and claim_sha in " ".join(result["reasons"])
    assert git(first, "rev-parse", "refs/remotes/origin/main") == prior
    assert not (first / ".git" / "FETCH_HEAD").exists()
    if failure == "competing_tip":
        assert git(first, "rev-parse", "HEAD") == prior
        assert op_path(first, "agent-a", FIRST).read_bytes() == original
        assert git(remote, "rev-parse", "main") != prior
    else:
        assert git(first, "rev-parse", "HEAD") == claim_sha
        assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"
        remote_head = claim_sha if failure == "probe_timeout_after_landing" else prior
        assert git(remote, "rev-parse", "main") == remote_head
        assert "do not run or retry" in " ".join(result["reasons"])
        assert not start_operation(first / "ledger", FIRST, participant="agent-a")["ok"]


@pytest.mark.parametrize("cancel", [False, True])
def test_recovered_ancestor_is_not_enough_when_remote_advanced(
    two_clones: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    remote, first, second = two_clones
    real_git = gitclaim._git

    def push_then_advance(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        proc = real_git(cwd, *args, **kwargs)
        if args[0] == "push":
            assert proc is not None and proc.returncode == 0, proc
            git(second, "pull", "--ff-only")
            if cancel:
                path = op_path(second, "agent-a", FIRST)
                record = json.loads(path.read_text())
                record["status"] = "cancelled"
                path.write_text(json.dumps(record))
                git(second, "add", "--", str(path))
            git(second, "commit", "--allow-empty", "-m", "follow-up")
            git(second, "push", "origin", "main")
            raise gitclaim._Timeout
        return proc

    monkeypatch.setattr(gitclaim, "_git", push_then_advance)
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    sha = git(first, "rev-parse", "HEAD")
    git(remote, "merge-base", "--is-ancestor", sha, "main")
    assert not result["ok"] and "claim" not in result
    assert sha in " ".join(result["reasons"])
    expected = "claim changed or removed" if cancel else "unchanged claim on an advanced branch"
    assert expected in " ".join(result["reasons"])
    assert load_json(op_path(first, "agent-a", FIRST))["status"] == "started"


def test_recovered_exact_tip_still_refuses_when_window_has_expired(
    two_clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, first, _ = two_clones
    real_git = gitclaim._git
    real_gate = ops.check_gate
    expired = False

    def push_then_timeout(cwd: Path, *args: str, **kwargs: float) -> subprocess.CompletedProcess[str] | None:
        nonlocal expired
        proc = real_git(cwd, *args, **kwargs)
        if args[0] == "push":
            assert proc is not None and proc.returncode == 0, proc
            expired = True
            raise gitclaim._Timeout
        return proc

    def check_gate(*args, **kwargs):
        if expired:
            kwargs["now"] = (datetime.now(UTC) + timedelta(seconds=901)).timestamp()
        return real_gate(*args, **kwargs)

    monkeypatch.setattr(gitclaim, "_git", push_then_timeout)
    monkeypatch.setattr(ops, "check_gate", check_gate)
    result = start_operation(first / "ledger", FIRST, participant="agent-a")
    assert not result["ok"] and not result["checks"]["within_window"]
    assert "within_window" in " ".join(result["reasons"])
    assert git(first, "rev-parse", "HEAD") == git(remote, "rev-parse", "main")
