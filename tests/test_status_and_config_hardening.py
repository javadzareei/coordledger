"""Regression tests: status changes, finished operations, heartbeats and side configs cannot open the gate."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from coordledger import (
    DEFAULT_KINDS,
    ConfigError,
    LedgerOperationError,
    announce_operation,
    check_gate,
    init_ledger,
    load_json,
    set_operation_status,
    start_operation,
    write_ack,
    write_authorization,
    write_heartbeat,
)
from coordledger.cli import main

START = "2026-10-13T07:30:00Z"
AT = datetime.fromisoformat(START).timestamp()
OP = "agent-a-20261013-deploy"


def _announce(root: Path, op_id: str = OP, **overrides: Any) -> dict[str, Any]:
    options = {
        "kind": "deploy", "title": "Example deployment", "impact_scope": "shared",
        "utc": START, "window_s": 900, "rollback": "Restore previous revision",
        "backup_ready": True, "status": "ready",
        **overrides,
    }
    return announce_operation(root, "agent-a", op_id=op_id, **options)[1]


def _ready_ledger(tmp_path: Path, **overrides: Any) -> Path:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    _announce(tmp_path, **overrides)
    write_ack(tmp_path, "agent-b", OP)
    write_heartbeat(tmp_path, "agent-a", at=START)
    return tmp_path


def _set_on_disk(root: Path, op_id: str, status: str) -> None:
    path = root / "ops" / "agent-a" / f"{op_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["status"] = status
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def test_set_status_in_progress_needs_a_claim(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    _announce(tmp_path, status="proposed")
    with pytest.raises(LedgerOperationError, match="use start"):
        set_operation_status(tmp_path, "agent-a", OP, "in_progress")
    assert load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")["status"] == "proposed"


def test_announce_cannot_create_an_active_operation(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    for status in ("started", "in_progress"):
        with pytest.raises(LedgerOperationError, match="use start"):
            _announce(tmp_path, status=status)
    assert not (tmp_path / "ops" / "agent-a" / f"{OP}.json").exists()


@pytest.mark.parametrize("finished", ["done", "cancelled", "failed"])
def test_finished_operation_cannot_be_reopened(tmp_path: Path, finished: str) -> None:
    _ready_ledger(tmp_path)
    assert check_gate(tmp_path, OP, now=AT)["ok"]
    set_operation_status(tmp_path, "agent-a", OP, finished)
    for status in ("proposed", "acknowledged", "ready", "postponed", "in_progress"):
        with pytest.raises(LedgerOperationError, match=f"already {finished}"):
            set_operation_status(tmp_path, "agent-a", OP, status)
    with pytest.raises(LedgerOperationError, match="finished operation"):
        _announce(tmp_path, overwrite=True)
    assert not check_gate(tmp_path, OP, now=AT)["ok"]
    # Re-recording the same final status stays allowed.
    set_operation_status(tmp_path, "agent-a", OP, finished)


def test_gate_says_no_for_operations_already_running(tmp_path: Path) -> None:
    _ready_ledger(tmp_path)
    for status in ("in_progress", "started"):
        _set_on_disk(tmp_path, OP, status)
        result = check_gate(tmp_path, OP, now=AT)
        assert not result["ok"]
        assert result["checks"]["status_runnable"] is False


@pytest.mark.skipif(
    os.name != "posix", reason="start refuses on Windows: it requires a local filesystem with POSIX flock"
)
def test_claimed_operation_can_still_move_to_in_progress_and_done(tmp_path: Path) -> None:
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    utc = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    _announce(tmp_path, utc=utc)
    write_ack(tmp_path, "agent-b", OP)
    write_heartbeat(tmp_path, "agent-a")
    assert start_operation(tmp_path, OP, participant="agent-a")["ok"]
    set_operation_status(tmp_path, "agent-a", OP, "in_progress")
    set_operation_status(tmp_path, "agent-a", OP, "done")
    assert load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")["status"] == "done"


def test_heartbeat_without_sync_ok_is_not_healthy(tmp_path: Path) -> None:
    _ready_ledger(tmp_path)
    assert check_gate(tmp_path, OP, now=AT)["ok"]
    path = tmp_path / "status" / "agent-a.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["sync_ok"]
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    result = check_gate(tmp_path, OP, now=AT)
    assert not result["ok"]
    assert result["checks"]["sync_healthy"] is False
    assert any("does not record sync_ok=true" in reason for reason in result["reasons"])


def _side_config(tmp_path: Path, **values: Any) -> Path:
    config = {
        "participants": ["agent-a", "agent-b"],
        "require_auth_kinds": ["hard_reset"],
        **values,
    }
    path = tmp_path / "side.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"require_auth_kinds": []}, "drops require_auth_kinds hard_reset"),
        ({"participants": ["agent-a"]}, "drops participants agent-b"),
        ({"max_sync_age_s": 999_999}, "raises max_sync_age_s"),
        ({"ack_policy": "listed"}, "changes ack_policy"),
        ({"default_participant": "agent-b"}, "changes default_participant"),
        ({"participants": ["agent-a", "agent-b", "ghost"]}, "adds participants ghost"),
        ({"kinds": [*DEFAULT_KINDS, "drop_database"]}, "adds kinds drop_database"),
    ],
)
def test_side_config_cannot_weaken_the_ledger(tmp_path: Path, values: dict[str, Any], message: str) -> None:
    ledger = tmp_path / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"])
    _announce(ledger, kind="hard_reset")
    write_ack(ledger, "agent-b", OP)
    write_heartbeat(ledger, "agent-a", at=START)
    assert not check_gate(ledger, OP, now=AT)["ok"]
    side = _side_config(tmp_path, **values)
    with pytest.raises(ConfigError, match=message):
        check_gate(ledger, OP, now=AT, config_path=side)
    if os.name == "posix":  # on Windows, start refuses before it reads a configuration
        with pytest.raises(ConfigError, match=message):
            start_operation(ledger, OP, participant="agent-a", config_path=side)
    assert main(["gate", OP, "--ledger", str(ledger), "--now", START, "--config", str(side)]) != 0


def test_side_config_that_is_as_strict_still_works(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"])
    _announce(ledger, kind="hard_reset")
    write_ack(ledger, "agent-b", OP)
    write_heartbeat(ledger, "agent-a", at=START)
    write_authorization(ledger, OP, by="ops-lead")
    side = _side_config(tmp_path, require_auth_kinds=["hard_reset", "deploy"], max_sync_age_s=60)
    assert check_gate(ledger, OP, now=AT + 90, config_path=side)["ok"] is False
    assert check_gate(ledger, OP, now=AT + 30, config_path=side)["ok"] is True


def test_no_require_auth_is_reported_as_a_waiver(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready_ledger(tmp_path, kind="hard_reset")
    assert not check_gate(tmp_path, OP, now=AT)["ok"]
    result = check_gate(tmp_path, OP, now=AT, require_auth=False)
    assert result["ok"]
    assert any("waived by --no-require-auth" in waiver for waiver in result["waivers"])
    assert "waivers" not in check_gate(tmp_path, OP, now=AT, require_auth=True)

    assert main(["gate", OP, "--ledger", str(tmp_path), "--now", START, "--no-require-auth"]) == 0
    assert "waived by --no-require-auth" in capsys.readouterr().out
    main(["gate", OP, "--ledger", str(tmp_path), "--now", START, "--no-require-auth", "--json"])
    assert json.loads(capsys.readouterr().out)["waivers"]
