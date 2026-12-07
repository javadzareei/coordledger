"""Tests verifying the bundled example ledger, example workflow, and README quickstart."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from coordledger.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_LEDGER = REPO_ROOT / "examples" / "two-agent-ledger"


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_example_two_agent_ledger_validates_and_gates() -> None:
    assert main(["validate", "--ledger", str(EXAMPLE_LEDGER)]) == 0
    assert main(["pending", "agent-b", "--ledger", str(EXAMPLE_LEDGER)]) == 0
    assert (
        main(
            [
                "gate",
                "agent-a-20261013-hard-reset",
                "--ledger",
                str(EXAMPLE_LEDGER),
                "--now",
                "2026-10-13T07:35:00Z",
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "gate",
                "agent-a-20261014-api-deploy",
                "--ledger",
                str(EXAMPLE_LEDGER),
                "--now",
                "2026-10-14T14:05:00Z",
            ]
        )
        == 1
    )


def test_readme_quickstart_runs_end_to_end_via_subprocess(tmp_path: Path) -> None:
    """Runs the exact README quickstart commands in a fresh temporary ledger."""
    py = [sys.executable, "-m", "coordledger.cli"]

    # Part 1: bundled example ledger
    r = _run([*py, "validate", "--ledger", str(EXAMPLE_LEDGER)])
    assert r.returncode == 0 and "ok   ops/agent-a/agent-a-20261013-hard-reset.json" in r.stdout

    r = _run(
        [
            *py,
            "gate",
            "agent-a-20261013-hard-reset",
            "--ledger",
            str(EXAMPLE_LEDGER),
            "--now",
            "2026-10-13T07:35:00Z",
        ]
    )
    assert r.returncode == 0 and "gate agent-a-20261013-hard-reset: YES" in r.stdout

    r = _run(
        [
            *py,
            "gate",
            "agent-a-20261014-api-deploy",
            "--ledger",
            str(EXAMPLE_LEDGER),
            "--now",
            "2026-10-14T14:05:00Z",
        ]
    )
    assert r.returncode == 1 and "gate agent-a-20261014-api-deploy: NO" in r.stdout

    # Part 2: from-scratch workflow
    ledger = str(tmp_path / "quickstart-ledger")
    commands = [
        [
            *py,
            "init",
            ledger,
            "--participants",
            "agent-a,agent-b",
            "--prereq",
            "hard_reset:backup_verified=pass",
        ],
        [
            *py,
            "announce",
            "--ledger",
            ledger,
            "--as",
            "agent-a",
            "--id",
            "agent-a-20261020-reboot",
            "--kind",
            "hard_reset",
            "--title",
            "Kernel security update reboot",
            "--service",
            "whole-host",
            "--impact-scope",
            "shared",
            "--utc",
            "2026-10-20T10:00:00Z",
            "--window-s",
            "900",
            "--timezone",
            "Europe/Berlin",
            "--backup-ready",
            "--backup-detail",
            "Nightly snapshot verified",
            "--prereq",
            "backup_verified=pass",
            "--rollback",
            "Boot previous kernel entry if host health check fails",
        ],
        [*py, "review", "--ledger", ledger, "--as", "agent-b"],
        [*py, "ack", "agent-a-20261020-reboot", "--ledger", ledger, "--as", "agent-b"],
        [
            *py,
            "authorize",
            "agent-a-20261020-reboot",
            "--ledger",
            ledger,
            "--by",
            "ops-lead",
            "--channel",
            "change-ticket-201",
        ],
        [*py, "set-status", "agent-a-20261020-reboot", "ready", "--ledger", ledger, "--as", "agent-a"],
        [*py, "heartbeat", "--ledger", ledger, "--as", "agent-a", "--at", "2026-10-20T10:02:00Z"],
        [
            *py,
            "gate",
            "agent-a-20261020-reboot",
            "--ledger",
            ledger,
            "--now",
            "2026-10-20T10:05:00Z",
        ],
        [
            *py,
            "evidence",
            "agent-a-20261020-reboot",
            "--ledger",
            ledger,
            "--as",
            "agent-a",
            "--result",
            "ok",
            "--recovery-verified",
            "true",
            "--note",
            "All services healthy after reboot",
        ],
        [*py, "set-status", "agent-a-20261020-reboot", "done", "--ledger", ledger, "--as", "agent-a"],
        [*py, "validate", "--ledger", ledger],
    ]
    for cmd in commands:
        res = _run(cmd)
        assert res.returncode == 0, f"command failed: {cmd}\nstdout: {res.stdout}\nstderr: {res.stderr}"


def test_example_workflow_file_present_and_invokes_validate() -> None:
    wf = REPO_ROOT / "examples" / "validate-ledger.yml"
    text = wf.read_text(encoding="utf-8")
    assert "pull_request:" in text
    assert "coordledger validate" in text
    assert "persist-credentials: false" in text
