"""Tests for directory-handle writes, evidence ownership and the plan digest version."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import coordledger.ops as ops_module
from coordledger import (
    LedgerOperationError,
    announce_operation,
    check_gate,
    init_ledger,
    load_json,
    validate_ack,
    validate_auth,
    write_ack,
    write_authorization,
    write_evidence,
    write_heartbeat,
)
from coordledger.check import PLAN_DIGEST_VERSION

START = "2026-10-13T07:30:00Z"
AT = datetime.fromisoformat(START).timestamp()
FIRST = "agent-a-20261013-first"


def announce(root: Path, **overrides: Any) -> dict[str, Any]:
    options = {
        "kind": "deploy", "title": "Example deployment", "impact_scope": "own_project",
        "utc": START, "window_s": 900, "rollback": "Restore previous revision",
        "backup_ready": True, "status": "ready", **overrides,
    }
    return announce_operation(root, "agent-a", op_id=FIRST, **options)[1]


@pytest.mark.skipif(
    not ops_module._DIR_FD_WRITES, reason="this system cannot open files relative to an open directory"
)
def test_parent_swapped_for_symlink_after_checks_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "ledger"
    outside = tmp_path / "outside"
    outside.mkdir()
    init_ledger(ledger, ["agent-a", "agent-b"])
    announce(ledger)

    real_check = ops_module._resolve_safe_write_target
    calls = {"n": 0}

    def swapping_check(root: Path, rel: str) -> Path:
        result = real_check(root, rel)
        calls["n"] += 1
        if rel.startswith("evidence/") and calls["n"] == 2:
            # Replace the evidence directory with a symlink after the last path check.
            target = root / "evidence"
            if target.is_dir():
                os.rmdir(target)
            target.symlink_to(outside, target_is_directory=True)
        return result

    (ledger / "evidence").mkdir(exist_ok=True)
    monkeypatch.setattr(ops_module, "_resolve_safe_write_target", swapping_check)
    with pytest.raises(LedgerOperationError, match="symlink"):
        write_evidence(ledger, FIRST, result="ok", participant="agent-a")
    assert list(outside.iterdir()) == []


def test_write_evidence_needs_a_participant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDLEDGER_AS", raising=False)
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce(tmp_path)
    with pytest.raises(LedgerOperationError, match="no participant specified"):
        write_evidence(tmp_path, FIRST, result="ok")
    with pytest.raises(LedgerOperationError, match="does not own"):
        write_evidence(tmp_path, FIRST, result="ok", participant="agent-b")
    assert write_evidence(tmp_path, FIRST, result="ok", participant="agent-a") == f"evidence/{FIRST}.json"


def test_approvals_record_the_digest_version(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce(tmp_path, impact_scope="shared", kind="hard_reset")
    write_heartbeat(tmp_path, "agent-a", at=START)
    approvals = [write_ack(tmp_path, "agent-b", FIRST), write_authorization(tmp_path, FIRST, by="ops-lead")]
    for approval in approvals:
        assert load_json(tmp_path / approval)["plan_digest_version"] == PLAN_DIGEST_VERSION
    assert check_gate(tmp_path, FIRST, now=AT)["ok"]

    for approval in approvals:
        record = load_json(tmp_path / approval)
        record["plan_digest_version"] = PLAN_DIGEST_VERSION + 1
        (tmp_path / approval).write_text(json.dumps(record), encoding="utf-8")
    result = check_gate(tmp_path, FIRST, now=AT)
    assert not result["ok"]
    assert sum("unsupported plan digest version" in reason for reason in result["reasons"]) == 2


@pytest.mark.skipif(os.name != "posix", reason="Windows has no umask for file permissions")
@pytest.mark.parametrize(
    ("mask", "expected_mode"),
    [(0o022, 0o644), (0o077, 0o600)],
    ids=["umask-022", "umask-077"],
)
@pytest.mark.parametrize("use_dir_fd", [True, False], ids=["dir-fd", "fallback"])
def test_new_files_follow_umask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_dir_fd: bool,
    mask: int,
    expected_mode: int,
) -> None:
    if use_dir_fd and not ops_module._DIR_FD_WRITES:
        pytest.skip("this system cannot open files relative to an open directory")
    previous_umask = os.umask(mask)
    try:
        monkeypatch.setattr(ops_module, "_DIR_FD_WRITES", use_dir_fd)
        ledger = tmp_path / "ledger"
        init_ledger(ledger, ["agent-a"])
        announce(ledger)
        write_heartbeat(ledger, "agent-a", at=START)

        for rel in ("coordledger.toml", f"ops/agent-a/{FIRST}.json", "status/agent-a.json"):
            mode = stat.S_IMODE((ledger / rel).stat().st_mode)
            assert mode == expected_mode, f"{rel} has mode {mode:04o}, expected {expected_mode:04o}"
    finally:
        os.umask(previous_umask)


def test_digest_version_validation() -> None:
    digest = "0" * 64
    ack = {
        "schema_version": 1, "operation_id": FIRST, "acker": "agent-b", "ack": True,
        "at": START, "plan_digest": digest,
    }
    assert validate_ack(ack) == []
    assert validate_ack({**ack, "plan_digest_version": 1}) == []
    assert any("positive integer" in e for e in validate_ack({**ack, "plan_digest_version": 0}))
    assert any("positive integer" in e for e in validate_ack({**ack, "plan_digest_version": True}))
    no_digest = {k: v for k, v in ack.items() if k != "plan_digest"}
    assert any("requires plan_digest" in e for e in validate_ack({**no_digest, "plan_digest_version": 1}))
    auth = {
        "schema_version": 1, "operation_id": FIRST, "owner_authorized": True, "by": "ops-lead",
        "at": START, "plan_digest": digest, "plan_digest_version": 1,
    }
    assert validate_auth(auth) == []
