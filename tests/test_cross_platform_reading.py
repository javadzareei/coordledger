"""Reading a ledger written on another operating system.

The example ledger under examples/two-agent-ledger was written on Linux and
is checked into the repository, so every platform that runs the test suite
reads the very same files. These tests prove that the read-only commands
understand it on macOS and Windows too: UTC times, times with a UTC offset
and the ``local`` field written next to them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordledger.cli import main

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "two-agent-ledger"


def _op_records() -> list[dict[str, object]]:
    records = []
    for owner_dir in sorted((EXAMPLE / "ops").iterdir()):
        for record in sorted(owner_dir.glob("*.json")):
            records.append(json.loads(record.read_text(encoding="utf-8")))
    return records


def test_example_ledger_was_written_with_offset_times() -> None:
    """The shared example really carries a time with a UTC offset to parse."""
    planned = [record.get("planned", {}) for record in _op_records()]
    locals_ = [item.get("local") for item in planned if isinstance(item, dict)]
    assert any(isinstance(value, str) and ("+" in value[10:] or "-" in value[10:]) for value in locals_), (
        "the example ledger no longer exercises offset times; keep a local time with an offset in it"
    )


def test_read_commands_understand_the_linux_written_ledger(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """validate, gate, pending and windows all read the shared example."""
    assert main(["validate", "--ledger", str(EXAMPLE)]) == 0
    assert main(["pending", "agent-b", "--ledger", str(EXAMPLE)]) == 0
    assert main(
        [
            "gate",
            "agent-a-20261013-hard-reset",
            "--ledger",
            str(EXAMPLE),
            "--now",
            "2026-10-13T09:35:00+02:00",
        ]
    ) == 0
    capsys.readouterr()
    assert main(["windows", "--ledger", str(EXAMPLE), "--from", "2026-10-13T00:00:00+02:00"]) == 0
    out = capsys.readouterr().out
    assert "agent-a-20261013-hard-reset" in out


def test_gate_outside_the_window_uses_the_offset_time(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A time before the planned window keeps the gate closed."""
    assert main(
        [
            "gate",
            "agent-a-20261014-api-deploy",
            "--ledger",
            str(EXAMPLE),
            "--now",
            "2026-10-14T12:04:00+02:00",
        ]
    ) == 1
    out = capsys.readouterr().out
    assert "[ ] within_window" in out and "NO" in out
