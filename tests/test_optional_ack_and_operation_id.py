"""Regression tests for optional acknowledgments and UTC operation IDs."""

from datetime import datetime
from pathlib import Path

import pytest

from coordledger import (
    announce_operation,
    check_gate,
    find_pending,
    init_ledger,
    make_operation_id,
    review_ledger,
    write_ack,
    write_heartbeat,
)


def test_optional_ack_does_not_block_an_updated_plan(tmp_path: Path) -> None:
    at = "2026-10-13T07:30:00Z"
    now = datetime.fromisoformat(at).timestamp()
    op_id = "agent-a-20261013-deploy"
    options = {
        "op_id": op_id,
        "kind": "deploy",
        "impact_scope": "shared",
        "requires_ack_from": ["agent-b"],
        "utc": at,
        "window_s": 900,
        "rollback": "Restore previous revision",
        "backup_ready": True,
        "status": "ready",
    }

    init_ledger(tmp_path, ["agent-a", "agent-b", "agent-c"], ack_policy="listed")
    announce_operation(tmp_path, "agent-a", title="Deploy", **options)
    write_heartbeat(tmp_path, "agent-a", at=at)
    write_ack(tmp_path, "agent-b", op_id, at=at)
    write_ack(tmp_path, "agent-c", op_id, at=at)
    assert check_gate(tmp_path, op_id, now=now)["ok"]

    announce_operation(tmp_path, "agent-a", title="Updated deployment", overwrite=True, **options)
    assert not check_gate(tmp_path, op_id, now=now)["ok"]
    assert not find_pending(tmp_path, "agent-b")[0]["acked"]
    write_ack(tmp_path, "agent-b", op_id, at=at)
    assert find_pending(tmp_path, "agent-b")[0]["acked"]
    assert find_pending(tmp_path, "agent-c") == []
    _, optional_pending = review_ledger(tmp_path, "agent-c")
    assert optional_pending == []
    result = check_gate(tmp_path, op_id, now=now)
    assert result["ok"], result["reasons"]

    write_ack(tmp_path, "agent-c", op_id, at=at, conflict="Another deployment is running")
    result = check_gate(tmp_path, op_id, now=now)
    assert not result["ok"]
    assert any("Another deployment is running" in reason for reason in result["reasons"])

    write_ack(tmp_path, "agent-c", op_id, at=at, ack=False)
    assert check_gate(tmp_path, op_id, now=now)["ok"]
    write_ack(tmp_path, "agent-c", op_id, at=at, conflict="Another deployment is running")
    write_ack(tmp_path, "agent-c", op_id, at=at)
    assert check_gate(tmp_path, op_id, now=now)["ok"]


@pytest.mark.parametrize(
    ("planned", "expected_date"),
    [
        ("9999-12-31T23:59:59.999999Z", "99991231"),
        ("2026-10-13T00:30:00+01:00", "20261012"),
    ],
)
def test_operation_id_uses_the_utc_calendar_date(planned: str, expected_date: str) -> None:
    assert make_operation_id("agent-a", planned, "demo") == f"agent-a-{expected_date}-demo"
