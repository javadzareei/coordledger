"""Regression tests for ledger validation, locking, and command behavior."""

from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from coordledger import (
    ConfigError,
    LedgerConfig,
    LedgerOperationError,
    announce_operation,
    check_gate,
    evaluate_gate,
    find_pending,
    init_ledger,
    load_json,
    parse_config,
    parse_timestamp,
    review_ledger,
    set_operation_status,
    validate_evidence,
    validate_ledger,
    validate_operation,
    write_ack,
    write_authorization,
    write_heartbeat,
)
from coordledger.cli import main
from coordledger.ops import ENV_PARTICIPANT, parse_prereq_assignment

T_NOW = parse_timestamp("2026-10-13T07:35:00Z")
assert T_NOW is not None


def _setup_deploy_ledger(
    tmp_path: Path,
    *,
    participants: list[str] | None = None,
    default_participant: str | None = None,
    impact_scope: str = "shared",
    requires_ack_from: list[str] | None = None,
    conflicts_with: list[str] | None = None,
    status: str = "ready",
    with_ack: bool = True,
    with_heartbeat: bool = True,
) -> tuple[Path, str]:
    ledger = tmp_path / "ledger"
    parts = participants or ["agent-a", "agent-b"]
    init_ledger(ledger, parts, default_participant=default_participant)
    op_id = "agent-a-20261013-deploy"
    announce_operation(
        ledger,
        "agent-a",
        op_id=op_id,
        kind="deploy",
        title="Deploy service",
        impact_scope=impact_scope,
        utc="2026-10-13T07:30:00Z",
        window_s=900,
        rollback="Revert service deploy",
        backup_ready=True,
        requires_ack_from=requires_ack_from,
        conflicts_with=conflicts_with,
        status=status,
    )
    if with_ack:
        for peer in parts:
            if peer != "agent-a":
                write_ack(ledger, peer, op_id, at="2026-10-12T12:00:00Z")
    if with_heartbeat:
        write_heartbeat(ledger, "agent-a", at="2026-10-13T07:32:00Z")
    return ledger, op_id


def test_gate_no_bypass_via_records_valid_participant_collision(tmp_path: Path) -> None:
    """participant named 'records_valid' must not overwrite corrupt-ack failure."""
    ledger, op_id = _setup_deploy_ledger(tmp_path, participants=["agent-a", "records_valid"])
    (ledger / "ack" / f"{op_id}.corrupt-peer.json").write_text("{corrupt json", encoding="utf-8")

    res = check_gate(ledger, op_id, now=T_NOW)
    assert res["ok"] is False
    assert any("corrupt-peer" in r or "unreadable" in r for r in res["reasons"])
    assert not all(res["checks"].values())


def test_gate_fails_closed_on_corrupt_conflicting_op_file(tmp_path: Path) -> None:
    """corrupt JSON in ops/*/*.json must fail the gate closed."""
    ledger, op_id = _setup_deploy_ledger(
        tmp_path,
        conflicts_with=["agent-b-20261013-migration"],
    )
    (ledger / "ops" / "agent-b" / "agent-b-20261013-migration.json").write_text(
        "{corrupt", encoding="utf-8"
    )

    res = check_gate(ledger, op_id, now=T_NOW)
    assert res["ok"] is False
    assert any("migration" in r or "unreadable" in r for r in res["reasons"])


def test_gate_fails_closed_on_malformed_conflicts_with(tmp_path: Path) -> None:
    """non-list or non-string conflicts_with on another in_progress op fails closed."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)
    bad_path = ledger / "ops" / "agent-b" / "agent-b-20261013-bad.json"

    # Unhashable dict element in conflicts_with must not raise TypeError
    bad_path.write_text(
        json.dumps(
            {
                "id": "agent-b-20261013-bad",
                "status": "in_progress",
                "conflicts_with": [{"a": 1}],
            }
        ),
        encoding="utf-8",
    )
    res_dict = check_gate(ledger, op_id, now=T_NOW)
    assert res_dict["ok"] is False
    assert res_dict["checks"]["no_active_conflict_op"] is False

    # String conflicts_with must also fail closed rather than iterating single characters
    bad_path.write_text(
        json.dumps(
            {
                "id": "agent-b-20261013-bad",
                "status": "in_progress",
                "conflicts_with": op_id,
            }
        ),
        encoding="utf-8",
    )
    res_str = check_gate(ledger, op_id, now=T_NOW)
    assert res_str["ok"] is False
    assert res_str["checks"]["no_active_conflict_op"] is False


def test_symlink_overwrite_rejected_on_init_and_writers(tmp_path: Path) -> None:
    """init --force and atomic JSON writers must never follow symlinks."""
    outer = tmp_path / "outer"
    outer.mkdir()
    victim = outer / "victim.txt"
    victim.write_text("DO NOT OVERWRITE", encoding="utf-8")

    # (a) init --force must not overwrite external symlink target for coordledger.toml
    ledger_a = tmp_path / "ledger_a"
    ledger_a.mkdir()
    (ledger_a / "coordledger.toml").symlink_to(victim)
    with pytest.raises(LedgerOperationError, match="symlink"):
        init_ledger(ledger_a, ["agent-a", "agent-b"], force=True)
    assert victim.read_text(encoding="utf-8") == "DO NOT OVERWRITE"

    # (b) write_heartbeat must not follow internal symlink status/agent-a.json -> ../auth/<op>.json
    ledger_b, op_id = _setup_deploy_ledger(tmp_path / "b", with_heartbeat=False)
    write_authorization(ledger_b, op_id, by="ops-lead", at="2026-10-12T13:00:00Z")
    auth_path = ledger_b / "auth" / f"{op_id}.json"
    auth_before = auth_path.read_text(encoding="utf-8")

    (ledger_b / "status" / "agent-a.json").symlink_to(f"../auth/{op_id}.json")
    with pytest.raises(LedgerOperationError, match="symlink"):
        write_heartbeat(ledger_b, "agent-a", at="2026-10-13T07:32:00Z")
    assert auth_path.read_text(encoding="utf-8") == auth_before


def test_symlink_read_fails_closed_in_gate_and_validate(tmp_path: Path) -> None:
    """symlinks inside ledger directories fail closed in gate and validate_ledger."""
    outer = tmp_path / "outer"
    outer.mkdir()
    outside_conflict = outer / "conflict.json"
    outside_conflict.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation_id": "agent-a-20261013-deploy",
                "acker": "agent-c",
                "ack": False,
                "conflict": "DO NOT RUN",
                "at": "2026-10-12T12:30:00Z",
            }
        ),
        encoding="utf-8",
    )
    outside_hb = outer / "outside-hb.json"
    outside_hb.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "participant": "agent-a",
                "at": "2026-10-13T07:32:00Z",
                "sync_ok": True,
            }
        ),
        encoding="utf-8",
    )

    # (a) Symlinked ack pointing outside root must fail gate closed
    ledger, op_id = _setup_deploy_ledger(
        tmp_path,
        participants=["agent-a", "agent-b", "agent-c"],
        requires_ack_from=["agent-b"],
        with_ack=False,
    )
    write_ack(ledger, "agent-b", op_id, at="2026-10-12T12:00:00Z")
    (ledger / "ack" / f"{op_id}.agent-c.json").symlink_to(outside_conflict)

    res = check_gate(ledger, op_id, now=T_NOW)
    assert res["ok"] is False
    assert any("symlink" in r for r in res["reasons"])

    # (b) Symlinked heartbeat pointing outside root must be rejected by validate_ledger and gate
    (ledger / "ack" / f"{op_id}.agent-c.json").unlink()
    (ledger / "status" / "agent-a.json").unlink()
    (ledger / "status" / "agent-a.json").symlink_to(outside_hb)

    val = dict(validate_ledger(ledger))
    assert val["status/agent-a.json"], "expected symlink error in validate_ledger"
    assert any("symlink" in e for e in val["status/agent-a.json"])

    res_hb = check_gate(ledger, op_id, now=T_NOW)
    assert res_hb["ok"] is False
    assert any("symlink" in r for r in res_hb["reasons"])


def test_ack_flags_and_none_config_fail_closed(tmp_path: Path) -> None:
    """--require-ack on own_project, --no-require-ack with conflict, and config=None."""
    # (a) require_ack=True on own_project op with empty requires_ack_from must require peers
    ledger_own, op_own = _setup_deploy_ledger(
        tmp_path / "own",
        impact_scope="own_project",
        requires_ack_from=[],
        with_ack=False,
    )
    res_req = check_gate(ledger_own, op_own, now=T_NOW, require_ack=True)
    assert res_req["ok"] is False
    assert res_req["checks"]["ack_agent-b"] is False

    # (b) require_ack=False must still block on an explicit peer conflict
    ledger_conf, op_conf = _setup_deploy_ledger(tmp_path / "conf", with_ack=False)
    write_ack(ledger_conf, "agent-b", op_conf, conflict="CRITICAL CONFLICT", at="2026-10-12T12:00:00Z")
    res_no_req = check_gate(ledger_conf, op_conf, now=T_NOW, require_ack=False)
    assert res_no_req["ok"] is False
    assert res_no_req["checks"]["no_conflict"] is False

    # (c) evaluate_gate(..., config=None) on shared op with empty requires_ack_from fails closed
    op_shared_empty = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy",
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Shared deploy",
        "services": ["api"],
        "impact_scope": "shared",
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "requires_ack_from": [],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    res_none_cfg = evaluate_gate(
        op_shared_empty,
        [],
        None,
        T_NOW,
        {"ok": True, "fetched_at": T_NOW - 60},
        config=None,
    )
    assert res_none_cfg["ok"] is False


def test_revoked_or_corrupt_auth_blocks_even_when_not_required(tmp_path: Path) -> None:
    """revoked or corrupt auth/<op>.json fails gate closed for any kind and surfaces error."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)

    # Explicit revocation on deploy (not in require_auth_kinds) must fail gate closed
    write_authorization(
        ledger,
        op_id,
        by="ops-lead",
        owner_authorized=False,
        at="2026-10-12T13:00:00Z",
    )
    res_revoked = check_gate(ledger, op_id, now=T_NOW)
    assert res_revoked["ok"] is False
    assert res_revoked["checks"]["owner_authorized"] is False

    # Corrupt auth JSON on deploy must fail closed and expose parse error reason
    (ledger / "auth" / f"{op_id}.json").write_text("{corrupt", encoding="utf-8")
    res_corrupt = check_gate(ledger, op_id, now=T_NOW)
    assert res_corrupt["ok"] is False
    assert any("unreadable" in r for r in res_corrupt["reasons"])

    # Corrupt auth JSON with require_auth=True must expose actual unreadable error
    res_corrupt_req = check_gate(ledger, op_id, now=T_NOW, require_auth=True)
    assert res_corrupt_req["ok"] is False
    assert any("unreadable" in r for r in res_corrupt_req["reasons"])


def test_missing_prereq_fails_when_expected_value_is_null() -> None:
    """missing prerequisite key must not match configured null expected value."""
    cfg = LedgerConfig(
        participants=("agent-a", "agent-b"),
        prerequisites={"deploy": {"active_incident": None}},
    )
    op = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy",
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "own_project",
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "requires_ack_from": [],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    res_missing = evaluate_gate(op, [], None, T_NOW, {"ok": True, "fetched_at": T_NOW - 60}, config=cfg)
    assert res_missing["ok"] is False
    assert res_missing["checks"]["prereq_active_incident"] is False
    assert any("missing" in r for r in res_missing["reasons"])

    # Explicit null value should pass
    op_explicit_null = {**op, "prerequisites": {"active_incident": None}}
    res_ok = evaluate_gate(
        op_explicit_null, [], None, T_NOW, {"ok": True, "fetched_at": T_NOW - 60}, config=cfg
    )
    assert res_ok["ok"] is True


def test_coordledger_as_honored_by_gate_and_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """COORDLEDGER_AS is honored by gate (heartbeat selection) and evidence (ownership)."""
    ledger, op_id = _setup_deploy_ledger(tmp_path, default_participant="agent-b")
    write_heartbeat(ledger, "agent-b", at="2026-10-13T07:32:00Z", sync_ok=False)

    # gate must use COORDLEDGER_AS=agent-a instead of default_participant=agent-b
    monkeypatch.setenv(ENV_PARTICIPANT, "agent-a")
    rc = main(
        [
            "gate",
            op_id,
            "--ledger",
            str(ledger),
            "--now",
            "2026-10-13T07:35:00Z",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["sync_source"] == "status/agent-a.json"

    # evidence must enforce ownership using COORDLEDGER_AS=agent-b and refuse writing for agent-a's op
    monkeypatch.setenv(ENV_PARTICIPANT, "agent-b")
    rc_ev = main(["evidence", op_id, "--ledger", str(ledger), "--result", "ok"])
    err_ev = capsys.readouterr().err
    assert rc_ev == 2
    assert "does not own" in err_ev
    assert not (ledger / "evidence" / f"{op_id}.json").exists()


def test_trailing_newlines_rejected_by_all_regexes() -> None:
    """trailing newlines must be rejected by participant, id, and commit regexes."""
    with pytest.raises(ConfigError):
        parse_config({"schema_version": 1, "participants": ["agent-a\n", "agent-b"]})

    cfg = LedgerConfig(participants=("agent-a", "agent-b"))
    op_nl = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy\n",
        "owner": "agent-a\n",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "own_project",
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "requires_ack_from": [],
        "prerequisites": {},
        "commit": "abcdef1\n",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    errs = validate_operation(op_nl, config=cfg)
    assert any("id must match" in e for e in errs)
    assert any("owner" in e for e in errs)
    assert any("commit" in e for e in errs)


def test_prereq_null_rejected_in_toml_and_integers_parsed(tmp_path: Path) -> None:
    """TOML rejects null prerequisites explicitly; CLI --prereq parses integers."""
    # Integer parsing and explicit type prefixes
    assert parse_prereq_assignment("quorum=1") == ("quorum", 1)
    assert parse_prereq_assignment("offset=-3") == ("offset", -3)
    assert parse_prereq_assignment("tag=str:1") == ("tag", "1")
    assert parse_prereq_assignment("count=int:42") == ("count", 42)
    assert parse_prereq_assignment("flag=true") == ("flag", True)
    assert parse_prereq_assignment("incident=null") == ("incident", None)

    # TOML must reject null prerequisite rather than silently dropping it
    with pytest.raises(LedgerOperationError, match="json"):
        init_ledger(
            tmp_path / "toml_null",
            ["agent-a", "agent-b"],
            prerequisites={"deploy": {"incident": None}},
            fmt="toml",
        )

    # JSON format preserves both null and integer prerequisites
    json_dir = tmp_path / "json_ok"
    init_ledger(
        json_dir,
        ["agent-a", "agent-b"],
        prerequisites={"deploy": {"incident": None, "quorum": 1}},
        fmt="json",
    )
    raw = json.loads((json_dir / "coordledger.json").read_text(encoding="utf-8"))
    assert raw["prerequisites"]["deploy"] == {"incident": None, "quorum": 1}


def test_find_pending_rejections_forgeries_and_own_project_requires_ack(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """conflict/reject not acked=True; forged ops excluded; own_project acks included."""
    ledger, op_id = _setup_deploy_ledger(tmp_path, status="proposed", with_ack=False)

    # (a) Conflict ack must report acked=False
    write_ack(ledger, "agent-b", op_id, conflict="maintenance window clash", at="2026-10-12T12:00:00Z")
    items = find_pending(ledger, "agent-b")
    assert len(items) == 1
    assert items[0]["acked"] is False
    assert items[0]["ack"] is False
    assert items[0]["conflict"] == "maintenance window clash"

    # (b) Forged op in ops/agent-b claiming owner=agent-a must not appear in pending/review
    forged_id = "agent-a-20261014-forged"
    forged_op = json.loads((ledger / "ops" / "agent-a" / f"{op_id}.json").read_text(encoding="utf-8"))
    forged_op["id"] = forged_id
    (ledger / "ops" / "agent-b" / f"{forged_id}.json").write_text(json.dumps(forged_op), encoding="utf-8")

    items_after_forge = find_pending(ledger, "agent-b")
    assert [i["id"] for i in items_after_forge] == [op_id]

    _, rev_pending = review_ledger(ledger, "agent-b")
    assert [i["id"] for i in rev_pending] == [op_id]

    # (c) own_project with explicit requires_ack_from=[agent-b] must appear in pending
    own_id = "agent-a-20261015-own-with-ack"
    announce_operation(
        ledger,
        "agent-a",
        op_id=own_id,
        kind="deploy",
        title="Own project needing peer signoff",
        impact_scope="own_project",
        requires_ack_from=["agent-b"],
        utc="2026-10-15T07:30:00Z",
        window_s=900,
        rollback="Revert service",
        backup_ready=True,
    )
    items_with_own = find_pending(ledger, "agent-b")
    assert {i["id"] for i in items_with_own} == {op_id, own_id}

    # CLI output shows acked=False and conflict detail
    rc = main(["pending", "agent-b", "--ledger", str(ledger)])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"{op_id}: status=proposed acked_by_agent-b=False" in out
    assert "conflict=" in out


def test_find_pending_scales_linearly_not_quadratically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """find_pending must scan ack/*.json once (O(N_ops + N_acks)), not per op."""
    import coordledger.gate as gate_mod

    ledger = tmp_path / "perf"
    init_ledger(ledger, ["agent-a", "agent-b"])
    n = 40
    for i in range(n):
        op_id = f"agent-a-20261013-op-{i:03d}"
        announce_operation(
            ledger,
            "agent-a",
            op_id=op_id,
            kind="deploy",
            title=f"Deploy service {i}",
            impact_scope="shared",
            utc="2026-10-13T07:30:00Z",
            window_s=900,
            rollback="Revert deploy",
        )
        write_ack(ledger, "agent-b", op_id, at="2026-10-12T12:00:00Z")

    read_count = 0
    real_load_json = gate_mod.load_json

    def counting_load_json(path: str | Path) -> Any:
        nonlocal read_count
        read_count += 1
        return real_load_json(path)

    monkeypatch.setattr(gate_mod, "load_json", counting_load_json)
    t0 = time.perf_counter()
    pending = find_pending(ledger, "agent-b")
    elapsed = time.perf_counter() - t0

    assert len(pending) == n
    # Linear: N op reads + N ack reads = 2 * N (quadratic would be N + N*N = 1640)
    assert read_count <= 2 * n + 2, f"expected linear reads (~{2 * n}), got {read_count}"
    assert elapsed < 5.0


def test_ack_rejects_whitespace_only_conflict(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--conflict with empty or whitespace-only text must be rejected (exit 2)."""
    ledger, op_id = _setup_deploy_ledger(tmp_path, with_ack=False)
    rc = main(["ack", op_id, "--ledger", str(ledger), "--as", "agent-b", "--conflict", "   "])
    err = capsys.readouterr().err
    assert rc == 2
    assert "conflict" in err.lower()
    assert not (ledger / "ack" / f"{op_id}.agent-b.json").exists()


def test_init_force_toml_preserves_old_config_on_error_and_escapes_del(
    tmp_path: Path,
) -> None:
    """init --force --format toml escapes DEL and never deletes old config on failure."""
    ledger = tmp_path / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"], fmt="json")
    assert (ledger / "coordledger.json").is_file()

    # If TOML rendering fails (e.g. null prereq), coordledger.json must remain intact
    with pytest.raises(LedgerOperationError):
        init_ledger(
            ledger,
            ["agent-a", "agent-b"],
            prerequisites={"deploy": {"k": None}},
            fmt="toml",
            force=True,
        )
    assert (ledger / "coordledger.json").is_file()
    assert not (ledger / "coordledger.toml").exists()

    # DEL character (\x7f) in prerequisite string must be escaped cleanly in TOML
    init_ledger(
        ledger,
        ["agent-a", "agent-b"],
        prerequisites={"deploy": {"k": "a\x7fb"}},
        fmt="toml",
        force=True,
    )
    assert (ledger / "coordledger.toml").is_file()
    assert not (ledger / "coordledger.json").exists()


def test_cli_handles_overflow_typeerror_and_oserror_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """extreme dates, huge epochs, corrupt prereq type, and PermissionError do not crash."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)

    # (a) Overflowing timezone conversion on announce
    rc = main(
        [
            "announce",
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--kind",
            "deploy",
            "--title",
            "Far future deploy",
            "--impact-scope",
            "own_project",
            "--utc",
            "9999-12-31T23:30:00Z",
            "--window-s",
            "60",
            "--timezone",
            "Europe/Berlin",
            "--rollback",
            "Revert",
        ]
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "error:" in err

    # (b) Overflowing age difference in gate
    rc_gate = main(
        [
            "gate",
            op_id,
            "--ledger",
            str(ledger),
            "--now=1e308",
            "--synced-at=-1e308",
        ]
    )
    out_gate = capsys.readouterr().out
    assert rc_gate == 1
    assert "NO" in out_gate

    # (c) set-status on op with non-dict prerequisites
    op_path = ledger / "ops" / "agent-a" / f"{op_id}.json"
    bad_op = json.loads(op_path.read_text(encoding="utf-8"))
    bad_op["prerequisites"] = 123
    op_path.write_text(json.dumps(bad_op), encoding="utf-8")

    rc_st = main(
        [
            "set-status",
            op_id,
            "ready",
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--prereq",
            "a=pass",
        ]
    )
    err_st = capsys.readouterr().err
    assert rc_st in (2, 3)
    assert "error:" in err_st

    # (d) PermissionError on read-only status directory in heartbeat
    if os.name == "posix" and os.geteuid() != 0:  # Windows has no such directory permissions
        status_dir = ledger / "status"
        status_dir.chmod(0o555)
        try:
            rc_hb = main(["heartbeat", "--ledger", str(ledger), "--as", "agent-a"])
            err_hb = capsys.readouterr().err
            assert rc_hb == 2
            assert "error:" in err_hb
        finally:
            status_dir.chmod(0o755)


def test_gate_invalid_cli_args_exit_2_and_json_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """invalid --now/--synced-at to gate exits 2 and emits JSON error when --json set."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)
    rc = main(["gate", op_id, "--ledger", str(ledger), "--now", "not-a-time", "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "invalid time" in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "invalid time" in payload["error"]


def test_validate_catches_unreadable_dirs_stray_files_self_acks_and_orphans(
    tmp_path: Path,
) -> None:
    """validate_ledger catches chmod 000 dirs, stray/nested files, self-acks, and orphans."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)

    # Stray file directly under ops/ and nested subdir under ops/agent-a/
    (ledger / "ops" / "stray-corrupt.json").write_text("{corrupt", encoding="utf-8")
    nested = ledger / "ops" / "agent-a" / "nested"
    nested.mkdir()
    (nested / "hidden-corrupt.json").write_text("{corrupt", encoding="utf-8")

    # Self-ack
    (ledger / "ack" / f"{op_id}.agent-a.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation_id": op_id,
                "acker": "agent-a",
                "ack": True,
                "at": "2026-10-12T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    # Orphan auth
    ghost_id = "agent-a-20261099-ghost"
    (ledger / "auth" / f"{ghost_id}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation_id": ghost_id,
                "owner_authorized": True,
                "by": "ops-lead",
                "at": "2026-10-12T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    results = dict(validate_ledger(ledger))
    assert results.get("ops/stray-corrupt.json"), "stray file under ops/ must fail"
    assert results.get("ops/agent-a/nested"), "nested dir under ops/<owner>/ must fail"
    assert any("self-acknowledgment" in e for e in results.get(f"ack/{op_id}.agent-a.json", []))
    assert any("orphan" in e for e in results.get(f"auth/{ghost_id}.json", []))

    # Unreadable participant dir (chmod 000) must fail both validate_ledger and check_gate without crashing
    if os.name == "posix" and os.geteuid() != 0:  # Windows has no such directory permissions
        b_dir = ledger / "ops" / "agent-b"
        b_dir.chmod(0o000)
        try:
            val_perm = dict(validate_ledger(ledger))
            assert val_perm.get("ops/agent-b"), "unreadable ops/agent-b must fail validate_ledger"
            res_perm = check_gate(ledger, op_id, now=T_NOW)
            assert res_perm["ok"] is False
        finally:
            b_dir.chmod(0o755)


def test_json_and_timestamp_strictness(tmp_path: Path) -> None:
    """reject NaN, duplicate JSON keys, non-RFC-3339 timestamps, and arbitrary planned.local."""
    # (a) Duplicate JSON keys rejected by load_json, validate_ledger, and gate
    ledger, op_id = _setup_deploy_ledger(tmp_path)
    dup_ack_path = ledger / "ack" / f"{op_id}.agent-b.json"
    dup_ack_path.write_text(
        '{"schema_version":1,"operation_id":"'
        + op_id
        + '","acker":"agent-b","ack":false,"conflict":"BLOCK",'
        + '"ack":true,"conflict":null,"at":"2026-10-12T12:00:00Z"}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_json(dup_ack_path)
    assert check_gate(ledger, op_id, now=T_NOW)["ok"] is False

    # NaN in JSON file rejected by load_json and validate_evidence
    nan_ev_path = ledger / "evidence" / f"{op_id}.json"
    nan_ev_path.write_text(
        '{"schema_version":1,"operation_id":"'
        + op_id
        + '","at":"2026-10-13T07:40:00Z","result":"ok","service_health":{"cpu":NaN}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="NaN"):
        load_json(nan_ev_path)
    assert validate_evidence(
        {
            "schema_version": 1,
            "operation_id": op_id,
            "at": "2026-10-13T07:40:00Z",
            "result": "ok",
            "service_health": {"cpu": float("nan")},
        }
    )

    # (b) Strict RFC 3339 timestamps (no surrounding whitespace, no week/compact dates)
    assert parse_timestamp(" 2026-10-13T07:30:00Z\n") is None
    assert parse_timestamp("2026-W42-2T07Z") is None
    assert parse_timestamp("20261013T073000Z") is None
    assert parse_timestamp("2026-10-13T07:30:00Z") is not None

    # (c) Arbitrary planned.local rejected
    cfg = LedgerConfig(participants=("agent-a", "agent-b"))
    op_bad_local = {
        "schema_version": 1,
        "id": op_id,
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "own_project",
        "planned": {
            "utc": "2026-10-13T07:30:00Z",
            "window_s": 900,
            "local": "not-a-timestamp-at-all",
            "timezone": "UTC",
        },
        "requires_ack_from": [],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    errs = validate_operation(op_bad_local, config=cfg)
    assert any("planned.local" in e for e in errs)


def test_rfc3339_offset_minutes_range() -> None:
    """Reject UTC offsets with minutes outside 00-59 and accept the valid boundary."""
    assert parse_timestamp("2026-01-01T00:00:00+00:60") is None
    assert parse_timestamp("2026-01-01T00:00:00-00:60") is None
    assert parse_timestamp("2026-01-01T00:00:00+00:99") is None
    assert parse_timestamp("2026-01-01T00:00:00+00:59") is not None
    assert parse_timestamp("2026-01-01T00:00:00-00:59") is not None


def test_validate_rejects_out_of_range_offset_minutes() -> None:
    """planned.utc, planned.local, and created_at reject offset minutes of 60 or more."""
    cfg = LedgerConfig(participants=("agent-a", "agent-b"))
    base_op = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy",
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "own_project",
        "planned": {
            "utc": "2026-10-13T07:30:00Z",
            "window_s": 900,
        },
        "requires_ack_from": [],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }

    bad_utc = {
        **base_op,
        "planned": {"utc": "2026-01-01T00:00:00+00:60", "window_s": 900},
    }
    errs = validate_operation(bad_utc, config=cfg)
    assert any("planned.utc" in e for e in errs), errs

    # Europe/London is UTC+01:00 on 2026-10-13, so +00:60 would otherwise normalize to +01:00
    # and match planned.utc.
    bad_local = {
        **base_op,
        "planned": {
            "utc": "2026-10-13T06:30:00Z",
            "window_s": 900,
            "local": "2026-10-13T07:30:00+00:60",
            "timezone": "Europe/London",
        },
    }
    errs = validate_operation(bad_local, config=cfg)
    assert any("planned.local" in e for e in errs), errs

    # planned.local may have offset seconds, +00:59:60 would normalize to +01:00 as well.
    bad_local["planned"]["local"] = "2026-10-13T07:30:00+00:59:60"
    errs = validate_operation(bad_local, config=cfg)
    assert any("planned.local" in e for e in errs), errs

    bad_created = {**base_op, "created_at": "2026-10-12T10:00:00+00:60"}
    errs = validate_operation(bad_created, config=cfg)
    assert any("created_at" in e for e in errs), errs


def test_write_heartbeat_rejects_out_of_range_offset_minutes(tmp_path: Path) -> None:
    """Heartbeat timestamps reject offset minutes of 60 or more."""
    ledger = tmp_path / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"])
    with pytest.raises(LedgerOperationError, match="invalid heartbeat record"):
        write_heartbeat(ledger, "agent-a", at="2026-01-01T00:00:00+00:60")


def test_authorize_validates_op_and_concurrent_set_status_preserves_updates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """authorize rejects invalid ops (exit 3); concurrent set-status preserves all updates."""
    ledger, op_id = _setup_deploy_ledger(tmp_path)

    # (a) Corrupt window_s to True -> authorize must exit 3
    op_path = ledger / "ops" / "agent-a" / f"{op_id}.json"
    op_data = json.loads(op_path.read_text(encoding="utf-8"))
    op_data["planned"]["window_s"] = True
    op_path.write_text(json.dumps(op_data), encoding="utf-8")

    rc = main(["authorize", op_id, "--ledger", str(ledger), "--by", "ops-lead"])
    err = capsys.readouterr().err
    assert rc == 3
    assert "invalid operation" in err
    assert not (ledger / "auth" / f"{op_id}.json").exists()

    # Restore valid window_s and test concurrent set_operation_status across 8 threads
    op_data["planned"]["window_s"] = 900
    op_path.write_text(json.dumps(op_data), encoding="utf-8")

    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            set_operation_status(
                ledger,
                "agent-a",
                op_id,
                "ready",
                prerequisites={f"k{idx}": "pass"},
            )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    final_op = json.loads(op_path.read_text(encoding="utf-8"))
    assert len(final_op["prerequisites"]) == 20


def test_evaluate_gate_direct_api_rejects_invalid_and_duplicate_acks() -> None:
    """direct evaluate_gate fails closed on invalid acks or duplicate ackers."""
    cfg = LedgerConfig(participants=("agent-a", "agent-b"))
    op = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy",
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "shared",
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "requires_ack_from": ["agent-b"],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    good_ack = {
        "schema_version": 1,
        "operation_id": op["id"],
        "acker": "agent-b",
        "ack": True,
        "at": "2026-10-12T12:00:00Z",
    }
    bad_ack = {"schema_version": 1, "operation_id": op["id"], "acker": "agent-b", "ack": "yes"}
    rej_ack = {**good_ack, "ack": False}

    sync = {"ok": True, "fetched_at": T_NOW - 60}
    res_bad = evaluate_gate(op, [good_ack, bad_ack], None, T_NOW, sync, config=cfg)
    assert res_bad["ok"] is False
    assert res_bad["checks"]["acks_valid"] is False

    res_dup = evaluate_gate(op, [rej_ack, good_ack], None, T_NOW, sync, config=cfg)
    assert res_dup["ok"] is False
    assert res_dup["checks"]["acks_valid"] is False


def test_version_accepted_after_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    """--version must work after a subcommand as documented in README."""
    with pytest.raises(SystemExit) as excinfo:
        main(["validate", "--version"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "coordledger" in out


def test_empty_at_rejected_not_defaulted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """empty --at '' must fail validation instead of silently using current time."""
    ledger, _ = _setup_deploy_ledger(tmp_path, with_heartbeat=False)
    rc = main(["heartbeat", "--ledger", str(ledger), "--as", "agent-a", "--at", ""])
    err = capsys.readouterr().err
    assert rc == 2
    assert "at must be" in err
    assert not (ledger / "status" / "agent-a.json").exists()


def test_announce_overwrite_preserves_created_at_and_replaces_corrupt(
    tmp_path: Path,
) -> None:
    """announce --overwrite preserves created_at and replaces an invalid file only when safe."""
    ledger = tmp_path / "ledger"
    init_ledger(ledger, ["agent-a", "agent-b"])
    op_id = "agent-a-20261013-deploy"
    announce_operation(
        ledger,
        "agent-a",
        op_id=op_id,
        kind="deploy",
        title="Original deploy",
        impact_scope="own_project",
        utc="2026-10-13T07:30:00Z",
        window_s=900,
        rollback="Revert",
        at="2026-10-12T00:00:00Z",
    )
    _, updated = announce_operation(
        ledger,
        "agent-a",
        op_id=op_id,
        kind="deploy",
        title="Updated deploy",
        impact_scope="own_project",
        utc="2026-10-13T07:30:00Z",
        window_s=900,
        rollback="Revert",
        at="2026-10-13T00:00:00Z",
        overwrite=True,
    )
    assert updated["created_at"] == "2026-10-12T00:00:00Z"
    assert updated["updated_at"] == "2026-10-13T00:00:00Z"

    path = ledger / "ops" / "agent-a" / f"{op_id}.json"
    options: dict[str, Any] = dict(
        op_id=op_id,
        kind="deploy",
        title="Recovered deploy",
        impact_scope="own_project",
        utc="2026-10-13T07:30:00Z",
        window_s=900,
        rollback="Revert",
        at="2026-10-13T01:00:00Z",
        overwrite=True,
    )

    # An unparseable file has no readable status, so it is not replaced.
    path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(LedgerOperationError, match="cannot read the status"):
        announce_operation(ledger, "agent-a", **options)

    # An invalid record whose raw status is active or finished keeps the status rules.
    for status, message in (("in_progress", "active"), ("done", "finished")):
        path.write_text(json.dumps({"id": op_id, "status": status, "broken": True}), encoding="utf-8")
        with pytest.raises(LedgerOperationError, match=message):
            announce_operation(ledger, "agent-a", **options)

    # An invalid record that is still only proposed can be replaced.
    path.write_text(json.dumps({"id": op_id, "status": "proposed", "broken": True}), encoding="utf-8")
    _, recovered = announce_operation(ledger, "agent-a", **options)
    assert recovered["title"] == "Recovered deploy"


def test_duplicate_requires_ack_from_and_fractional_sync_age(tmp_path: Path) -> None:
    """reject duplicate requires_ack_from/require_auth_kinds and preserve fractional sync age."""
    cfg = LedgerConfig(participants=("agent-a", "agent-b"))
    with pytest.raises(ConfigError, match="duplicate"):
        LedgerConfig(
            participants=("agent-a", "agent-b"),
            require_auth_kinds=("hard_reset", "hard_reset"),
        )

    op_dup = {
        "schema_version": 1,
        "id": "agent-a-20261013-deploy",
        "owner": "agent-a",
        "kind": "deploy",
        "title": "Deploy service",
        "services": ["api"],
        "impact_scope": "shared",
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "requires_ack_from": ["agent-b", "agent-b"],
        "prerequisites": {},
        "commit": "n/a",
        "backup": {"ready": True},
        "rollback": "Revert deploy",
        "status": "ready",
        "created_at": "2026-10-12T10:00:00Z",
        "updated_at": "2026-10-12T10:00:00Z",
    }
    errs = validate_operation(op_dup, config=cfg)
    assert any("duplicate" in e for e in errs)

    # Fractional second future skew and stale age must not truncate to misleading 0s / 1800s
    op_ok = {**op_dup, "requires_ack_from": ["agent-b"]}
    ack = {
        "schema_version": 1,
        "operation_id": op_ok["id"],
        "acker": "agent-b",
        "ack": True,
        "at": "2026-10-12T12:00:00Z",
    }
    res_future = evaluate_gate(
        op_ok, [ack], None, T_NOW, {"ok": True, "fetched_at": T_NOW + 0.5}, config=cfg
    )
    assert res_future["ok"] is False
    assert any("0.5s in the future" in r for r in res_future["reasons"]), res_future["reasons"]

    res_stale = evaluate_gate(
        op_ok,
        [ack],
        None,
        T_NOW,
        {"ok": True, "fetched_at": T_NOW - 1800.5},
        config=cfg,
        max_sync_age_s=1800,
    )
    assert res_stale["ok"] is False
    assert any("1800.5s old" in r for r in res_stale["reasons"]), res_stale["reasons"]


def test_docs_gaps_python_m_coordledger_and_evidence_service_health(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify python -m coordledger entrypoint and CLI evidence --service-health flag."""
    proc = subprocess.run(
        [sys.executable, "-m", "coordledger", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "coordledger" in proc.stdout

    ledger, op_id = _setup_deploy_ledger(tmp_path)
    rc = main(
        [
            "evidence",
            op_id,
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--result",
            "ok",
            "--service-health",
            "api=healthy",
            "--service-health",
            "workers=3",
        ]
    )
    capsys.readouterr()
    assert rc == 0
    ev = json.loads((ledger / "evidence" / f"{op_id}.json").read_text(encoding="utf-8"))
    assert ev["service_health"] == {"api": "healthy", "workers": 3}


def test_ledger_locks_only_live_while_in_use(tmp_path: Path) -> None:
    from coordledger.ops import _PATH_LOCKS, _lock_ledger

    for i in range(20):
        root = tmp_path / str(i)
        root.mkdir()
        with _lock_ledger(root):
            gc.collect()
            assert _PATH_LOCKS[root.resolve()].locked()
    gc.collect()
    assert not any(key.parent == tmp_path.resolve() for key in _PATH_LOCKS)
