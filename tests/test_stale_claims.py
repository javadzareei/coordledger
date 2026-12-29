"""Holder details on claims, ``stale`` and ``release-stale``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from coordledger import (
    LedgerOperationError,
    announce_operation,
    check_gate,
    find_pending,
    find_stale,
    init_ledger,
    load_json,
    load_schema,
    release_stale,
    set_operation_status,
    start_operation,
    validate_ledger,
    validate_operation,
    write_ack,
    write_heartbeat,
)
from coordledger import holder as holder_mod
from coordledger.cli import main

OP = "agent-a-20261013-deploy"
HOST = "box-1"
NOW = datetime.now(UTC).timestamp()

needs_start = pytest.mark.skipif(
    os.name != "posix", reason="start refuses on Windows: it requires a local filesystem with POSIX flock"
)
needs_process_check = pytest.mark.skipif(
    None in holder_mod.local_identity(),
    reason="only on Linux can coordledger tell whether the holding process runs; elsewhere age decides",
)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def claimed(
    root: Path, *, pid: int | None = None, shared: bool = False, window_s: int = 3600,
) -> dict[str, Any]:
    """Init a ledger, announce a ready operation in an open window, and start it as agent-a."""
    init_ledger(root, ["agent-a", "agent-b"])
    announce_operation(
        root, "agent-a", op_id=OP, kind="deploy", title="Example deployment",
        impact_scope="shared" if shared else "own_project", utc=_iso(NOW - 60), window_s=window_s,
        rollback="Restore previous revision", backup_ready=True, status="ready",
    )
    if shared:
        write_ack(root, "agent-b", OP)
    write_heartbeat(root, "agent-a")
    result = start_operation(root, OP, participant="agent-a", holder_pid=pid)
    assert result["ok"], result["reasons"]
    return load_json(root / "ops" / "agent-a" / f"{OP}.json")


def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


# ---- what start records -------------------------------------------------------------------------


@needs_start
def test_start_records_holder_details(tmp_path: Path) -> None:
    op = claimed(tmp_path, pid=os.getpid())
    held = op["holder"]
    assert set(held) == {"participant", "host", "boot_id", "pid_namespace", "pid", "start_ticks", "claim_id"}
    assert held["participant"] == "agent-a" and held["pid"] == os.getpid()
    assert held["host"] == holder_mod.socket.gethostname()
    assert len(held["claim_id"]) == 32
    if sys.platform.startswith("linux"):
        assert (held["boot_id"], held["pid_namespace"]) == holder_mod.local_identity()
        assert held["start_ticks"] == holder_mod.process_start_ticks(os.getpid())
    assert all(not errs for _, errs in validate_ledger(tmp_path))


@needs_start
def test_unnamed_holder_records_no_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(holder_mod.ENV_HOLDER_PID, raising=False)
    assert holder_mod.holder_pid() is None
    op = claimed(tmp_path)
    assert op["holder"]["pid"] is None and op["holder"]["start_ticks"] is None
    monkeypatch.setenv(holder_mod.ENV_HOLDER_PID, "4242")
    assert holder_mod.holder_pid() == 4242
    assert holder_mod.holder_pid(7) == 7
    monkeypatch.setenv(holder_mod.ENV_HOLDER_PID, "-1")
    with pytest.raises(ValueError):
        holder_mod.holder_pid()


@needs_start
def test_claim_from_a_shell_that_ended_is_not_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Coding agents run each command in a new shell; the parent of start ends at once.
    monkeypatch.delenv(holder_mod.ENV_HOLDER_PID, raising=False)
    init_ledger(tmp_path, ["agent-a", "agent-b"])
    announce_operation(
        tmp_path, "agent-a", op_id=OP, kind="deploy", title="Example deployment",
        impact_scope="own_project", utc=_iso(NOW - 60), window_s=3600,
        rollback="Restore previous revision", backup_ready=True, status="ready",
    )
    write_heartbeat(tmp_path, "agent-a")
    after_window = NOW - 60 + 3600 + 10
    script = f"{sys.executable} -m coordledger --ledger {tmp_path} --as agent-a start {OP}; true"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
    env.pop(holder_mod.ENV_HOLDER_PID, None)
    assert subprocess.run(["bash", "-c", script], env=env, check=False).returncode == 0
    assert load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")["holder"]["pid"] is None
    # Judged after the window, so the age rule, not a process check, decides.
    [entry] = find_stale(tmp_path, now=after_window)
    assert entry["verdict"] == "recent" and "no holding process was named" in entry["reason"], entry
    with pytest.raises(LedgerOperationError, match="holder is recent"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a", now=after_window)


@needs_start
def test_bad_holder_env_refuses_the_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(holder_mod.ENV_HOLDER_PID, "abc")
    with pytest.raises(LedgerOperationError):
        claimed(tmp_path)
    assert load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")["status"] == "ready"


@needs_start
def test_holder_is_validated_and_matches_the_schema(tmp_path: Path) -> None:
    op = claimed(tmp_path, pid=os.getpid())
    op["holder"]["boot_id"] = "ccaf0edb-bb7a-4bec-9726-581d0e07116c"
    op["holder"]["pid_namespace"] = "pid:[4026531836]"
    op["holder"]["start_ticks"] = 12345
    validator = Draft202012Validator(load_schema("operation"))
    assert validate_operation(op) == [] and validator.is_valid(op)
    bad_values = {
        "claim_id": "XYZ",
        "participant": "agent-b",
        "pid": 0,
        "start_ticks": -5,
        "host": "",
        "boot_id": "not-a-boot-id",
        "pid_namespace": "net:[1]",
        "extra": 1,
    }
    for key, value in bad_values.items():
        broken = json.loads(json.dumps(op))
        broken["holder"][key] = value
        assert validate_operation(broken), key
        if key != "participant":  # the owner match is a runtime check beyond the schema
            assert not validator.is_valid(broken), key
    missing = json.loads(json.dumps(op))
    del missing["holder"]["claim_id"]
    assert validate_operation(missing) and not validator.is_valid(missing)
    orphan = json.loads(json.dumps(op))
    orphan["holder"]["pid"] = None
    assert validate_operation(orphan)  # start_ticks without a pid


@needs_start
def test_holder_is_not_part_of_the_reviewed_plan_and_gate_is_unchanged(tmp_path: Path) -> None:
    op = claimed(tmp_path, pid=os.getpid(), shared=True)
    with_holder = check_gate(tmp_path, OP, participant="agent-a")
    path = tmp_path / "ops" / "agent-a" / f"{OP}.json"
    without = dict(op)
    del without["holder"]
    path.write_text(json.dumps(without))
    assert check_gate(tmp_path, OP, participant="agent-a") == with_holder


@needs_start
def test_pending_and_review_show_the_holder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    op = claimed(tmp_path, pid=os.getpid(), shared=True)
    [item] = find_pending(tmp_path, "agent-b")
    assert item["holder"] == op["holder"]
    claim = op["holder"]["claim_id"]
    assert main(["--ledger", str(tmp_path), "pending", "agent-b"]) == 0
    assert f"holder={op['holder']['host']}:{os.getpid()} claim={claim}" in capsys.readouterr().out
    assert main(["--ledger", str(tmp_path), "--as", "agent-b", "review"]) == 0
    assert f"claim={claim}" in capsys.readouterr().out
    assert main(["--ledger", str(tmp_path), "pending", "agent-b", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pending"][0]["holder"]["claim_id"] == claim


# ---- assess ---------------------------------------------------------------------------------------


def op_with(holder: dict[str, Any] | None, updated: float = NOW, window_end: float = NOW - 3600) -> dict:
    op: dict[str, Any] = {
        "id": OP, "owner": "agent-a", "status": "started", "updated_at": _iso(updated),
        "planned": {"utc": _iso(window_end - 600), "window_s": 600},
    }
    if holder is not None:
        op["holder"] = holder
    return op


BOOT = "ccaf0edb-bb7a-4bec-9726-581d0e07116c"
NS = "pid:[4026531836]"
HELD = {
    "participant": "agent-a", "host": HOST, "boot_id": BOOT, "pid_namespace": NS,
    "pid": 4242, "start_ticks": 1000, "claim_id": "a" * 32,
}


def judge(
    op: dict[str, Any], *, state: str = "exists", ticks: int | None = 1000,
    identity: tuple[str | None, str | None] = (BOOT, NS), **kw: Any,
) -> dict:
    return holder_mod.assess(
        op, now=NOW, identity=identity, probe=lambda pid: state, start_ticks=lambda pid: ticks, **kw
    )


def test_live_holder_is_never_stale_even_when_old() -> None:
    assert judge(op_with(HELD, updated=NOW - 10**6))["verdict"] == "live"


def test_dead_process_is_stale() -> None:
    result = judge(op_with(HELD), state="gone")
    assert result["verdict"] == "stale" and "4242" in result["reason"]


def test_reused_pid_is_stale_and_same_ticks_are_live() -> None:
    assert judge(op_with(HELD), ticks=5000)["verdict"] == "stale"
    assert judge(op_with(HELD), ticks=1000)["verdict"] == "live"


def test_a_corrected_wall_clock_does_not_change_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Start ticks since boot are compared, not a time computed from btime, which moves with the clock.
    if not sys.platform.startswith("linux"):
        pytest.skip("start ticks are read from /proc")
    ticks = holder_mod.process_start_ticks(os.getpid())
    assert ticks is not None
    held = {**HELD, "pid": os.getpid(), "start_ticks": ticks}
    identity = holder_mod.local_identity()
    held["boot_id"], held["pid_namespace"] = identity
    later = holder_mod.assess(op_with(held), now=NOW + 5, identity=identity)
    assert later["verdict"] == "live"


@pytest.mark.parametrize(
    "identity",
    [("00000000-0000-4000-8000-000000000000", NS), (BOOT, "pid:[1]"), (None, NS), (BOOT, None)],
)
def test_another_boot_or_namespace_uses_the_age_rule(identity: tuple[str | None, str | None]) -> None:
    # Same host name, other machine or container: the missing process proves nothing there.
    recent = judge(op_with(HELD, updated=NOW - 100), state="gone", identity=identity, max_age_s=3600)
    assert recent["verdict"] == "recent"
    old = judge(op_with(HELD, updated=NOW - 7200), state="gone", identity=identity, max_age_s=3600)
    assert old["verdict"] == "stale" and "may still run" in old["reason"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"state": "unknown"},
        {"ticks": None},
        {"held": {**HELD, "start_ticks": None}},
    ],
)
def test_undecidable_same_host_is_unknown(kwargs: dict[str, Any]) -> None:
    held = kwargs.pop("held", HELD)
    assert judge(op_with(held), **kwargs)["verdict"] == "unknown"


def test_age_rule_uses_heartbeat_and_status_change() -> None:
    unnamed = {**HELD, "pid": None, "start_ticks": None}
    assert judge(op_with(unnamed, updated=NOW - 100), max_age_s=3600)["verdict"] == "recent"
    assert judge(op_with(unnamed, updated=NOW - 7200), max_age_s=3600)["verdict"] == "stale"
    fresh = judge(op_with(unnamed, updated=NOW - 7200), max_age_s=3600, heartbeat_at=NOW - 60)
    assert fresh["verdict"] == "recent"


def test_never_stale_by_age_while_the_window_is_open() -> None:
    unnamed = {**HELD, "pid": None, "start_ticks": None}
    open_window = op_with(unnamed, updated=NOW - 10**5, window_end=NOW + 3600)
    result = judge(open_window, max_age_s=60)
    assert result["verdict"] == "recent" and "window is still open" in result["reason"]
    assert judge(op_with(None, updated=NOW - 10**5, window_end=NOW + 60), max_age_s=60)["verdict"] == "recent"


def test_old_records_without_holder_use_the_age_limit() -> None:
    assert judge(op_with(None, updated=NOW - 100), max_age_s=3600)["verdict"] == "recent"
    assert judge(op_with(None, updated=NOW - 7200), max_age_s=3600)["verdict"] == "stale"
    no_time = op_with(None)
    no_time["updated_at"] = "garbage"
    assert judge(no_time)["verdict"] == "unknown"


def test_unreadable_heartbeat_is_unknown_not_stale() -> None:
    result = judge(op_with(None, updated=NOW - 10**6), heartbeat_problem="not valid JSON")
    assert result["verdict"] == "unknown"


def test_probe_and_start_ticks_on_this_host() -> None:
    # Windows has no way to ask without a signal, so the answer there is "unknown".
    known = os.name == "posix"
    assert holder_mod.probe_process(os.getpid()) == ("exists" if known else "unknown")
    assert holder_mod.probe_process(dead_pid()) == ("gone" if known else "unknown")
    if sys.platform.startswith("linux"):
        first = holder_mod.process_start_ticks(os.getpid())
        assert first is not None and first == holder_mod.process_start_ticks(os.getpid())


# ---- stale and release-stale on a ledger -----------------------------------------------------------


@needs_process_check
def test_stale_lists_only_provably_gone_claims(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    claimed(tmp_path, pid=os.getpid())
    [entry] = find_stale(tmp_path)
    assert entry["verdict"] == "live"
    assert main(["--ledger", str(tmp_path), "stale"]) == 0
    assert "no stale or undecided claims" in capsys.readouterr().out

    path = tmp_path / "ops" / "agent-a" / f"{OP}.json"
    op = load_json(path)
    op["holder"]["pid"] = dead_pid()
    path.write_text(json.dumps(op))
    [entry] = find_stale(tmp_path)
    assert entry["verdict"] == "stale"
    assert main(["--ledger", str(tmp_path), "stale"]) == 0
    assert capsys.readouterr().out.startswith(f"STALE {OP} owner=agent-a")
    assert main(["--ledger", str(tmp_path), "stale", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["claims"][0]["verdict"] == "stale"


@needs_process_check
def test_release_refuses_a_live_holder(tmp_path: Path) -> None:
    claimed(tmp_path, pid=os.getpid())
    with pytest.raises(LedgerOperationError, match="holder is live"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a")
    assert load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")["status"] == "started"
    assert not (tmp_path / "evidence" / f"{OP}.json").exists()


def make_stale(root: Path) -> dict[str, Any]:
    op = claimed(root, pid=os.getpid())
    path = root / "ops" / "agent-a" / f"{OP}.json"
    op["holder"]["pid"] = dead_pid()
    path.write_text(json.dumps(op))
    return op


@needs_process_check
def test_release_refuses_when_the_state_changed(tmp_path: Path) -> None:
    op = make_stale(tmp_path)
    with pytest.raises(LedgerOperationError, match="another claim"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a", claim_id="b" * 32)
    with pytest.raises(LedgerOperationError, match="does not own"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-b")
    (tmp_path / "evidence").mkdir(exist_ok=True)
    (tmp_path / "evidence" / f"{OP}.json").write_text("{}")
    with pytest.raises(LedgerOperationError, match="already exists"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a")
    (tmp_path / "evidence" / f"{OP}.json").unlink()
    set_operation_status(tmp_path, "agent-a", OP, "done")
    with pytest.raises(LedgerOperationError, match="not an active claim"):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a", claim_id=op["holder"]["claim_id"])


@needs_process_check
def test_release_cancels_and_records_evidence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    op = make_stale(tmp_path)
    code = main([
        "--ledger", str(tmp_path), "--as", "agent-a", "release-stale", OP, "--by", "ops-lead",
        "--claim-id", op["holder"]["claim_id"], "--note", "agent crashed overnight",
    ])
    assert code == 0, capsys.readouterr().err
    assert f"released {OP}" in capsys.readouterr().out
    after = load_json(tmp_path / "ops" / "agent-a" / f"{OP}.json")
    assert after["status"] == "cancelled" and after["holder"] == op["holder"]
    evidence = load_json(tmp_path / "evidence" / f"{OP}.json")
    assert evidence["result"] == "failed" and evidence["recovery_verified"] is False
    assert "released by ops-lead as agent-a" in evidence["notes"]
    assert op["holder"]["claim_id"] in evidence["notes"] and "agent crashed overnight" in evidence["notes"]
    assert all(not errs for _, errs in validate_ledger(tmp_path))
    assert find_stale(tmp_path) == []
    # A second release finds nothing to do.
    assert main(["--ledger", str(tmp_path), "--as", "agent-a", "release-stale", OP, "--by", "x"]) == 1


@needs_process_check
def test_release_needs_by_and_a_valid_age(tmp_path: Path) -> None:
    make_stale(tmp_path)
    with pytest.raises(LedgerOperationError):
        release_stale(tmp_path, OP, by=" ", participant="agent-a")
    with pytest.raises(LedgerOperationError):
        release_stale(tmp_path, OP, by="ops-lead", participant="agent-a", max_age_s=-1)
    with pytest.raises(LedgerOperationError):
        find_stale(tmp_path, max_age_s=-1)
