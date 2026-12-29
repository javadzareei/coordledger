"""Regression tests for plan-bound approvals and atomic local claims."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from coordledger import (
    announce_operation,
    check_gate,
    find_pending,
    init_ledger,
    load_json,
    make_operation_id,
    set_operation_status,
    write_ack,
    write_authorization,
    write_heartbeat,
)

START = "2026-10-13T07:30:00Z"
AT = datetime.fromisoformat(START).timestamp()
FIRST = "agent-a-20261013-first"
SECOND = "agent-b-20261013-second"


def announce(root: Path, owner: str = "agent-a", op_id: str = FIRST, **overrides: Any) -> dict[str, Any]:
    """Write a synthetic operation with an open window and safe defaults."""
    options = {
        "kind": "deploy", "title": "Example deployment", "impact_scope": "own_project",
        "utc": START, "window_s": 900, "rollback": "Restore previous revision",
        "backup_ready": True, "status": "ready",
        **overrides,
    }
    return announce_operation(root, owner, op_id=op_id, **options)[1]


def test_shared_quorum_respects_ledger_policy(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b", "agent-c"])
    announce(tmp_path, impact_scope="shared", requires_ack_from=["agent-b"])
    write_heartbeat(tmp_path, "agent-a", at=START)
    write_ack(tmp_path, "agent-b", FIRST)
    assert not check_gate(tmp_path, FIRST, now=AT)["ok"]
    assert [op["id"] for op in find_pending(tmp_path, "agent-c")] == [FIRST]

    init_ledger(tmp_path, ["agent-a", "agent-b", "agent-c"], ack_policy="listed", force=True)
    assert check_gate(tmp_path, FIRST, now=AT)["ok"]
    assert find_pending(tmp_path, "agent-c") == []


def test_plan_edits_invalidate_both_approvals(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce(tmp_path, impact_scope="shared", kind="hard_reset")
    write_heartbeat(tmp_path, "agent-a", at=START)
    write_ack(tmp_path, "agent-b", FIRST)
    write_authorization(tmp_path, FIRST, by="ops-lead")
    set_operation_status(tmp_path, "agent-a", FIRST, "acknowledged")
    assert check_gate(tmp_path, FIRST, now=AT)["ok"]

    set_operation_status(tmp_path, "agent-a", FIRST, "ready", prerequisites={"checkpoint": "pass"})
    result = check_gate(tmp_path, FIRST, now=AT)
    assert not result["ok"]
    assert sum("stale plan digest" in reason for reason in result["reasons"]) == 2
    assert not find_pending(tmp_path, "agent-b")[0]["acked"]
    write_ack(tmp_path, "agent-b", FIRST)
    write_authorization(tmp_path, FIRST, by="ops-lead")
    assert check_gate(tmp_path, FIRST, now=AT)["ok"]


def test_gate_requires_valid_other_operations(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce(tmp_path)
    announce(tmp_path, "agent-b", SECOND)
    write_heartbeat(tmp_path, "agent-a", at=START)
    assert check_gate(tmp_path, FIRST, now=AT)["ok"]
    (tmp_path / "ops" / "agent-b" / f"{SECOND}.json").write_text('{"status":"ready"}', encoding="utf-8")
    assert not check_gate(tmp_path, FIRST, now=AT)["ok"]


@pytest.mark.skipif(
    os.name != "posix", reason="start refuses on Windows: it requires a local filesystem with POSIX flock"
)
def test_start_claims_at_most_one_conflicting_operation(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    now = datetime.now(UTC)
    utc = (now - timedelta(seconds=10)).isoformat()
    announce(tmp_path, utc=utc, conflicts_with=[SECOND])
    announce(tmp_path, "agent-b", SECOND, utc=utc)
    write_heartbeat(tmp_path, "agent-a")
    write_heartbeat(tmp_path, "agent-b")
    commands = [
        [sys.executable, "-m", "coordledger", "start", op_id, "--ledger", str(tmp_path), "--as", owner]
        for owner, op_id in [("agent-a", FIRST), ("agent-b", SECOND)]
    ]
    first = subprocess.Popen(commands[0], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    second = subprocess.Popen(commands[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with first, second:
        outputs = [p.communicate(timeout=15) for p in (first, second)]
    assert sorted([first.returncode, second.returncode]) == [0, 1], outputs
    statuses = [
        load_json(tmp_path / "ops" / owner / f"{op_id}.json")["status"]
        for owner, op_id in [("agent-a", FIRST), ("agent-b", SECOND)]
    ]
    assert sorted(statuses) == ["ready", "started"]


def test_local_display_is_derived_and_mismatch_is_rejected(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a"])
    with pytest.raises(ValueError, match="does not match"):
        announce(tmp_path, timezone_name="Europe/Berlin", local_time="2026-10-13T11:30:00")
    op = announce(tmp_path, timezone_name="Europe/Berlin")
    assert op["planned"]["local"] == "2026-10-13T09:30:00+02:00"


def test_operation_id_keeps_four_digit_year() -> None:
    assert make_operation_id("agent-a", "0999-01-01T12:00:00Z", "demo") == "agent-a-09990101-demo"


def test_legacy_approvals_need_explicit_renewal(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce(tmp_path, impact_scope="shared", kind="hard_reset")
    write_heartbeat(tmp_path, "agent-a", at=START)
    approvals = [write_ack(tmp_path, "agent-b", FIRST), write_authorization(tmp_path, FIRST, by="ops-lead")]
    for approval in approvals:
        record = load_json(tmp_path / approval)
        record.pop("plan_digest")
        record.pop("plan_digest_version", None)
        (tmp_path / approval).write_text(json.dumps(record), encoding="utf-8")
    result = check_gate(tmp_path, FIRST, now=AT, require_ack=False)
    assert not result["ok"]
    assert sum("missing plan digest" in reason for reason in result["reasons"]) == 2


def test_offset_distinguishes_dst_fold(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a"])
    kwargs = {"timezone_name": "Europe/Berlin", "utc": "2026-10-25T01:30:00Z"}
    with pytest.raises(ValueError, match="does not match"):
        announce(tmp_path, local_time="2026-10-25T02:30:00+02:00", **kwargs)
    assert announce(tmp_path, **kwargs)["planned"]["local"] == "2026-10-25T02:30:00+01:00"
