"""End-to-end tests for coordledger.ops and every CLI subcommand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordledger.cli import main
from coordledger.ops import ENV_PARTICIPANT


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_full_cli_lifecycle_all_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = tmp_path / "ledger"

    # 1. init
    rc, out, _ = _run_cli(
        [
            "init",
            str(ledger),
            "--participants",
            "agent-a,agent-b",
            "--default-participant",
            "agent-a",
            "--prereq",
            "hard_reset:backup_verified=pass",
            "--prereq",
            "hard_reset:smoke_test=pass",
        ],
        capsys,
    )
    assert rc == 0
    assert "coordledger.toml" in out

    # 2. announce (uses default_participant=agent-a and auto-generates local time from timezone)
    rc, out, _ = _run_cli(
        [
            "announce",
            "--ledger",
            str(ledger),
            "--slug",
            "host-reboot",
            "--kind",
            "hard_reset",
            "--title",
            "Planned maintenance reboot",
            "--service",
            "whole-host",
            "--impact-scope",
            "shared",
            "--impact",
            "Brief restart of shared services",
            "--utc",
            "2026-10-13T07:30:00Z",
            "--window-s",
            "900",
            "--timezone",
            "Europe/Berlin",
            "--prereq",
            "backup_verified=pass",
            "--prereq",
            "smoke_test=pending",
            "--backup-ready",
            "--backup-detail",
            "Snapshots verified",
            "--rollback",
            "Boot previous kernel entry",
        ],
        capsys,
    )
    assert rc == 0
    op_id = "agent-a-20261013-host-reboot"
    assert f"ops/agent-a/{op_id}.json" in out
    op_data = json.loads((ledger / "ops" / "agent-a" / f"{op_id}.json").read_text(encoding="utf-8"))
    assert op_data["planned"]["timezone"] == "Europe/Berlin"
    assert op_data["planned"]["local"] == "2026-10-13T09:30:00+02:00"
    assert op_data["requires_ack_from"] == ["agent-b"]

    # 3. pending (both positional and --json)
    rc, out, _ = _run_cli(["pending", "agent-b", "--ledger", str(ledger)], capsys)
    assert rc == 0
    assert f"{op_id}: status=proposed acked_by_agent-b=False" in out

    rc, out, _ = _run_cli(["pending", "agent-b", "--ledger", str(ledger), "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["pending"][0]["id"] == op_id

    # 4. review as agent-b via COORDLEDGER_AS env var
    monkeypatch.setenv(ENV_PARTICIPANT, "agent-b")
    rc, out, _ = _run_cli(["review", "--ledger", str(ledger)], capsys)
    assert rc == 0
    assert f"AWAITS agent-b: {op_id} (acked=False)" in out
    assert "records valid" in out

    # 5. ack as agent-b (first with conflict -> blocks gate; then clean ack)
    rc, out, _ = _run_cli(
        ["ack", op_id, "--ledger", str(ledger), "--conflict", "batch job running"],
        capsys,
    )
    assert rc == 0
    assert f"ack/{op_id}.agent-b.json" in out

    # 6. authorize
    rc, out, _ = _run_cli(
        [
            "authorize",
            op_id,
            "--ledger",
            str(ledger),
            "--by",
            "ops-lead",
            "--channel",
            "issue-42",
        ],
        capsys,
    )
    assert rc == 0
    assert f"auth/{op_id}.json" in out

    # 7. set-status by agent-a (explicit --as overrides COORDLEDGER_AS)
    rc, out, _ = _run_cli(
        [
            "set-status",
            op_id,
            "ready",
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--prereq",
            "smoke_test=pass",
        ],
        capsys,
    )
    assert rc == 0
    assert f"ops/agent-a/{op_id}.json" in out

    # 8. heartbeat as agent-a
    rc, out, _ = _run_cli(
        [
            "heartbeat",
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--at",
            "2026-10-13T07:32:00Z",
        ],
        capsys,
    )
    assert rc == 0
    assert "status/agent-a.json" in out

    # 9. gate fails while agent-b's conflict stands
    rc, out, _ = _run_cli(
        [
            "gate",
            op_id,
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--now",
            "2026-10-13T07:35:00Z",
        ],
        capsys,
    )
    assert rc == 1
    assert f"gate {op_id}: NO" in out
    assert "batch job running" in out

    # The prerequisite edit invalidated both approvals. Renew them for the current plan.
    rc, _, _ = _run_cli(["authorize", op_id, "--ledger", str(ledger), "--by", "ops-lead"], capsys)
    assert rc == 0
    rc, _, _ = _run_cli(["ack", op_id, "--ledger", str(ledger), "--as", "agent-b"], capsys)
    assert rc == 0

    rc, out, _ = _run_cli(
        [
            "gate",
            op_id,
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--now",
            "2026-10-13T07:35:00Z",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    gate_payload = json.loads(out)
    assert gate_payload["ok"] is True
    assert gate_payload["sync_source"] == "status/agent-a.json"

    # 10. evidence + final status
    rc, out, _ = _run_cli(
        [
            "evidence",
            op_id,
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--result",
            "ok",
            "--recovery-verified",
            "true",
            "--note",
            "Host rebooted cleanly",
        ],
        capsys,
    )
    assert rc == 0
    assert f"evidence/{op_id}.json" in out

    rc, _, _ = _run_cli(
        ["set-status", op_id, "done", "--ledger", str(ledger), "--as", "agent-a"],
        capsys,
    )
    assert rc == 0

    # 11. validate --json
    rc, out, _ = _run_cli(["validate", "--ledger", str(ledger), "--json"], capsys)
    assert rc == 0
    val_payload = json.loads(out)
    assert val_payload["ok"] is True
    assert val_payload["checked"] == 5


def test_cli_ownership_and_error_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = tmp_path / "ledger"
    rc, _, _ = _run_cli(
        ["init", str(ledger), "--participants", "agent-a,agent-b", "--format", "json"],
        capsys,
    )
    assert rc == 0
    assert (ledger / "coordledger.json").is_file()

    # Refuses to overwrite config without --force
    rc, _, err = _run_cli(["init", str(ledger), "--participants", "agent-a,agent-b"], capsys)
    assert rc == 2
    assert "already exists" in err

    # Missing participant when neither --as, env, nor default_participant is set
    rc, _, err = _run_cli(["heartbeat", "--ledger", str(ledger)], capsys)
    assert rc == 2
    assert "no participant" in err

    # Announce an op as agent-a
    op_id = "agent-a-20261013-deploy"
    rc, _, _ = _run_cli(
        [
            "announce",
            "--ledger",
            str(ledger),
            "--as",
            "agent-a",
            "--id",
            op_id,
            "--kind",
            "deploy",
            "--title",
            "Deploy worker",
            "--impact-scope",
            "shared",
            "--utc",
            "2026-10-13T07:30:00Z",
            "--window-s",
            "600",
            "--rollback",
            "Revert container tag",
        ],
        capsys,
    )
    assert rc == 0

    # Self-ack rejected with exit code 2
    rc, _, err = _run_cli(["ack", op_id, "--ledger", str(ledger), "--as", "agent-a"], capsys)
    assert rc == 2
    assert "cannot acknowledge its own operation" in err

    # Non-owner set-status rejected with exit code 2
    rc, _, err = _run_cli(
        ["set-status", op_id, "ready", "--ledger", str(ledger), "--as", "agent-b"],
        capsys,
    )
    assert rc == 2
    assert "does not own" in err

    # Path traversal ID rejected cleanly
    rc, _, err = _run_cli(
        ["ack", "../../etc/passwd", "--ledger", str(ledger), "--as", "agent-b"],
        capsys,
    )
    assert rc == 2
    assert "invalid operation id" in err

    # Corrupting operation causes ack to exit 3 (refusing to ack invalid operation)
    op_path = ledger / "ops" / "agent-a" / f"{op_id}.json"
    bad_op = json.loads(op_path.read_text(encoding="utf-8"))
    bad_op["planned"]["window_s"] = True
    op_path.write_text(json.dumps(bad_op), encoding="utf-8")

    rc, _, err = _run_cli(["ack", op_id, "--ledger", str(ledger), "--as", "agent-b"], capsys)
    assert rc == 3
    assert "refusing to ack an invalid operation" in err

    # Validate exits 1 on the corrupted record
    rc, out, _ = _run_cli(["validate", "--ledger", str(ledger)], capsys)
    assert rc == 1
    assert "FAIL" in out
