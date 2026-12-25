"""Tests for ledger validation, heartbeat-backed freshness (Fix 1), and fail-closed disk gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coordledger.check import parse_timestamp
from coordledger.gate import (
    check_gate,
    find_pending,
    load_sync_from_heartbeat,
    parse_time_arg,
    validate_ledger,
)
from coordledger.ops import (
    announce_operation,
    init_ledger,
    set_operation_status,
    write_ack,
    write_authorization,
    write_heartbeat,
)


def _setup_ready_ledger(tmp_path: Path) -> tuple[Path, str]:
    init_ledger(
        tmp_path,
        participants=["agent-a", "agent-b"],
        prerequisites={"hard_reset": {"backup_verified": "pass"}},
    )
    op_id = "agent-a-20261013-hard-reset"
    announce_operation(
        tmp_path,
        "agent-a",
        op_id=op_id,
        kind="hard_reset",
        title="Planned host reboot",
        services=["whole-host"],
        impact_scope="shared",
        utc="2026-10-13T07:30:00Z",
        window_s=900,
        rollback="Boot previous kernel entry",
        backup_ready=True,
        backup_detail="Verified snapshot",
        prerequisites={"backup_verified": "pass"},
        status="ready",
    )
    write_ack(tmp_path, "agent-b", op_id, at="2026-10-12T12:00:00Z")
    write_authorization(tmp_path, op_id, by="ops-lead", channel="ticket-9", at="2026-10-12T13:00:00Z")
    return tmp_path, op_id


def test_regression_fix1_gate_reads_heartbeat_when_synced_at_omitted(tmp_path: Path) -> None:
    """Fix 1 regression: gate reads sync freshness from status/<participant>.json by default."""
    ledger, op_id = _setup_ready_ledger(tmp_path)
    now = parse_timestamp("2026-10-13T07:35:00Z")
    assert now is not None

    # Without heartbeat and without synced_at -> fails closed
    res_missing = check_gate(ledger, op_id, now=now)
    assert not res_missing["ok"]
    assert res_missing["checks"]["sync_healthy"] is False
    assert any("heartbeat missing" in r for r in res_missing["reasons"])

    # Fresh heartbeat for agent-a -> gate passes without synced_at!
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:32:00Z")
    res_fresh = check_gate(ledger, op_id, now=now)
    assert res_fresh["ok"], res_fresh["reasons"]
    assert res_fresh["sync_source"] == "status/agent-a.json"

    # Stale heartbeat -> gate fails closed
    write_heartbeat(ledger, "agent-a", at="2026-10-13T06:00:00Z")
    res_stale = check_gate(ledger, op_id, now=now)
    assert not res_stale["ok"]
    assert res_stale["checks"]["sync_healthy"] is True
    assert res_stale["checks"]["sync_fresh"] is False

    # Explicit synced_at overrides stale heartbeat
    res_override = check_gate(ledger, op_id, now=now, synced_at=now - 60)
    assert res_override["ok"], res_override["reasons"]
    assert res_override["sync_source"] == "cli:--synced-at"


def test_fix1_heartbeat_failure_modes_fail_closed(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    now = parse_timestamp("2026-10-13T07:35:00Z")
    assert now is not None

    # sync_ok=false fails closed
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:34:00Z", sync_ok=False, note="git pull timeout")
    res_failed = check_gate(ledger, op_id, now=now)
    assert not res_failed["ok"]
    assert res_failed["checks"]["sync_healthy"] is False
    assert any("sync_ok=false" in r for r in res_failed["reasons"])

    # Future heartbeat (clock skew) fails closed
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:45:00Z", sync_ok=True)
    res_future = check_gate(ledger, op_id, now=now)
    assert not res_future["ok"]
    assert res_future["checks"]["sync_fresh"] is False
    assert any("future" in r for r in res_future["reasons"])

    # Malformed JSON heartbeat fails closed without crashing
    (ledger / "status" / "agent-a.json").write_text("{corrupt", encoding="utf-8")
    res_corrupt = check_gate(ledger, op_id, now=now)
    assert not res_corrupt["ok"]
    assert res_corrupt["checks"]["sync_healthy"] is False

    # Participant mismatch in heartbeat fails closed
    (ledger / "status" / "agent-a.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "participant": "agent-b",
                "at": "2026-10-13T07:34:00Z",
                "sync_ok": True,
            }
        ),
        encoding="utf-8",
    )
    res_mismatch = check_gate(ledger, op_id, now=now)
    assert not res_mismatch["ok"]
    assert any("mismatch" in r for r in res_mismatch["reasons"])

    # Explicit participant selects that participant's heartbeat
    write_heartbeat(ledger, "agent-b", at="2026-10-13T07:34:00Z", sync_ok=True)
    res_other = check_gate(ledger, op_id, now=now, participant="agent-b")
    assert res_other["ok"], res_other["reasons"]
    assert res_other["sync_source"] == "status/agent-b.json"


def test_corrupt_ack_or_auth_fails_gate_closed(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:33:00Z")
    now = parse_timestamp("2026-10-13T07:35:00Z")
    assert now is not None

    # Corrupt auth fails closed without raising
    (ledger / "auth" / f"{op_id}.json").write_text("not-json", encoding="utf-8")
    res_auth = check_gate(ledger, op_id, now=now)
    assert not res_auth["ok"]
    assert res_auth["checks"]["owner_authorized"] is False

    # Restore valid auth, corrupt an extra ack file -> must fail closed (could hide a conflict)
    write_authorization(ledger, op_id, by="ops-lead", at="2026-10-12T13:00:00Z")
    (ledger / "ack" / f"{op_id}.extra.json").write_text("{broken", encoding="utf-8")
    res_ack = check_gate(ledger, op_id, now=now)
    assert not res_ack["ok"]
    assert res_ack["checks"]["acks_valid"] is False


def test_path_vs_payload_forgery_and_duplicates_caught(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:33:00Z")

    # Duplicate operation in agent-b directory fails both validate_ledger and check_gate
    op_copy = json.loads((ledger / "ops" / "agent-a" / f"{op_id}.json").read_text(encoding="utf-8"))
    op_copy["owner"] = "agent-b"
    (ledger / "ops" / "agent-b" / f"{op_id}.json").write_text(json.dumps(op_copy), encoding="utf-8")

    results = validate_ledger(ledger)
    failed_paths = {rel: errs for rel, errs in results if errs}
    assert f"ops/agent-a/{op_id}.json" in failed_paths
    assert f"ops/agent-b/{op_id}.json" in failed_paths

    res_dup = check_gate(ledger, op_id, now=parse_timestamp("2026-10-13T07:35:00Z"))
    assert not res_dup["ok"]
    assert any("duplicate" in r for r in res_dup["reasons"])

    # Remove duplicate and inject forged ack filename
    (ledger / "ops" / "agent-b" / f"{op_id}.json").unlink()
    forged_ack = {
        "schema_version": 1,
        "operation_id": op_id,
        "acker": "agent-a",
        "ack": True,
        "at": "2026-10-12T12:00:00Z",
    }
    (ledger / "ack" / f"{op_id}.agent-b.json").write_text(json.dumps(forged_ack), encoding="utf-8")
    results_forged = dict(validate_ledger(ledger))
    assert any("does not match filename" in e for e in results_forged[f"ack/{op_id}.agent-b.json"])


def test_active_conflicts_with_blocks_gate(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:33:00Z")

    other_id = "agent-b-20261013-db-migration"
    announce_operation(
        ledger,
        "agent-b",
        op_id=other_id,
        kind="deploy",
        title="Database schema migration",
        services=["postgres"],
        impact_scope="own_project",
        utc="2026-10-13T07:20:00Z",
        window_s=3600,
        rollback="Restore pre-migration snapshot",
        backup_ready=True,
        conflicts_with=[op_id],
        status="ready",
    )
    # The peer's record arrives through Git already in progress.
    other_path = ledger / "ops" / "agent-b" / f"{other_id}.json"
    other_rec = json.loads(other_path.read_text())
    other_rec["status"] = "in_progress"
    other_path.write_text(json.dumps(other_rec, indent=2) + "\n")

    now = parse_timestamp("2026-10-13T07:35:00Z")
    res_blocked = check_gate(ledger, op_id, now=now)
    assert not res_blocked["ok"]
    assert res_blocked["checks"]["no_active_conflict_op"] is False

    set_operation_status(ledger, "agent-b", other_id, "done")
    res_ok = check_gate(ledger, op_id, now=now)
    assert res_ok["ok"], res_ok["reasons"]


def test_find_pending_and_parse_time_arg(tmp_path: Path) -> None:
    ledger, op_id = _setup_ready_ledger(tmp_path)
    pending = find_pending(ledger, "agent-b")
    assert len(pending) == 1
    assert pending[0]["id"] == op_id
    assert pending[0]["acked"] is True

    # Done ops excluded by default, included with include_terminal=True
    set_operation_status(ledger, "agent-a", op_id, "done")
    assert find_pending(ledger, "agent-b") == []
    assert len(find_pending(ledger, "agent-b", include_terminal=True)) == 1

    # parse_time_arg handles both ISO-8601 and epoch floats, rejects invalid/non-finite
    t_iso = parse_time_arg("2026-10-13T07:30:00Z")
    assert parse_time_arg(str(t_iso)) == pytest.approx(t_iso)
    for bad in ("", "not-a-time", "nan", "inf", "2026-10-13"):
        with pytest.raises(ValueError):
            parse_time_arg(bad)


def test_load_sync_from_heartbeat_invalid_participant(tmp_path: Path) -> None:
    init_ledger(tmp_path, participants=["agent-a"])
    from coordledger.check import load_config

    cfg = load_config(tmp_path)
    res_bad: dict[str, Any] = load_sync_from_heartbeat(tmp_path, "../escape", cfg)
    assert res_bad["ok"] is False
    res_unknown = load_sync_from_heartbeat(tmp_path, "agent-z", cfg)
    assert res_unknown["ok"] is False


def test_gate_waivers_list_override_inputs(tmp_path: Path) -> None:
    """coordledger#76: --now, --synced-at and --max-sync-age-s appear as waivers."""
    from coordledger.check import DEFAULT_MAX_SYNC_AGE_S

    ledger, op_id = _setup_ready_ledger(tmp_path)
    now = parse_timestamp("2026-10-13T07:35:00Z")
    assert now is not None
    write_heartbeat(ledger, "agent-a", at="2026-10-13T07:32:00Z")

    # Plain gate: no override waivers.
    res_plain = check_gate(ledger, op_id, now=now)
    assert res_plain["ok"], res_plain["reasons"]
    assert "waivers" not in res_plain

    # --now: waiver names the override and the value.
    res_now = check_gate(ledger, op_id, now=now, now_overridden=True)
    assert res_now["ok"], res_now["reasons"]
    assert any(w.startswith("clock: --now") for w in res_now["waivers"])

    # --synced-at: waiver names the stand-in time.
    res_synced = check_gate(ledger, op_id, now=now, synced_at=now - 60)
    assert res_synced["ok"], res_synced["reasons"]
    assert any("--synced-at" in w for w in res_synced["waivers"])

    # --max-sync-age-s equal to the policy value: no waiver, the input did not change.
    res_equal = check_gate(ledger, op_id, now=now, max_sync_age_s=DEFAULT_MAX_SYNC_AGE_S)
    assert res_equal["ok"], res_equal["reasons"]
    assert "waivers" not in res_equal

    # --max-sync-age-s above the policy value: waiver names option and value.
    res_age = check_gate(ledger, op_id, now=now, max_sync_age_s=999999999)
    assert res_age["ok"], res_age["reasons"]
    assert any(
        "--max-sync-age-s 999999999" in w and "allows" in w for w in res_age["waivers"]
    )
