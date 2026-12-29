"""Tests for guards in the config and for the hook that asks the gate before a shell command."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from coordledger import hook
from coordledger.check import ConfigError, Guard, LedgerConfig, load_config, parse_config, parse_timestamp
from coordledger.cli import main
from coordledger.hook import Decision, claude_code, decide
from coordledger.ops import (
    announce_operation,
    init_ledger,
    now_iso,
    start_operation,
    write_ack,
    write_heartbeat,
)

GUARDS = r"""
[[guard]]
kind = "service_restart"
pattern = '(^|[;&|(])\s*(sudo\s+)?(reboot|shutdown)\b'

[[guard]]
kind = "deploy"
pattern = '\bkubectl\s+apply\b'

[[guard]]
kind = "deploy"
pattern = '\bdeploy\.sh\b'
"""
START = "2026-10-13T07:30:00Z"
OPEN = parse_timestamp("2026-10-13T07:35:00Z")
OP = "agent-a-20261013-web-deploy"


@pytest.fixture(autouse=True)
def _no_participant_from_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDLEDGER_AS", raising=False)


def make_ledger(root: Path, guards: str = GUARDS) -> Path:
    init_ledger(root, participants=["agent-a", "agent-b"])
    with (root / "coordledger.toml").open("a", encoding="utf-8") as handle:
        handle.write(guards)
    write_heartbeat(root, "agent-a", at="2026-10-13T07:30:00Z")
    return root


def announce(root: Path, op_id: str = OP, owner: str = "agent-a", **changes: Any) -> str:
    fields: dict[str, Any] = {
        "kind": "deploy",
        "title": "Deploy the web server",
        "services": ["web"],
        "impact_scope": "own_project",
        "utc": START,
        "window_s": 900,
        "rollback": "Deploy the version before",
        "backup_ready": True,
        "backup_detail": "Old image kept",
        "status": "ready",
    }
    announce_operation(root, owner, op_id=op_id, **(fields | changes))
    return op_id


def mark_started(root: Path, op_id: str, owner: str = "agent-a") -> None:
    """Write what ``start`` writes, which only works at the real time."""
    path = root / "ops" / owner / f"{op_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(record | {"status": "started"}), encoding="utf-8")


def ask(root: Path, command: str, participant: str = "agent-a", now: float | None = OPEN) -> Decision:
    return decide(root, command, participant=participant, now=now)


# Guards in the config


def test_guards_are_read_in_order(tmp_path: Path) -> None:
    config = load_config(make_ledger(tmp_path))
    assert [guard.kind for guard in config.guards] == ["service_restart", "deploy", "deploy"]
    assert LedgerConfig(participants=("a",)).guards == ()


@pytest.mark.parametrize(
    ("guard", "message"),
    [
        ("deploy", "guard must be a list of tables"),
        ({"kind": "deploy", "pattern": "x"}, "guard must be a list of tables"),
        (["deploy"], "guard 1: must be a table"),
        ([{"kind": "deploy"}], "guard 1: missing pattern"),
        ([{}], "guard 1: missing kind and pattern"),
        ([{"kind": "deploy", "pattern": "x", "name": "y"}], "guard 1: unknown key.s.: name"),
        ([{"kind": "party", "pattern": "x"}], "guard 1: kind 'party' is not in kinds"),
        ([{"kind": 1, "pattern": "x"}], "guard 1: kind must be a string"),
        ([{"kind": "deploy", "pattern": 1}], "guard 1: pattern must be a string"),
        (
            [{"kind": "deploy", "pattern": "x"}, {"kind": "deploy", "pattern": "("}],
            "guard 2: pattern .* is not a regular expression",
        ),
        ([{"kind": "deploy", "pattern": ""}], "guard 1: .*would guard every command"),
        ([{"kind": "deploy", "pattern": "reboot|"}], "guard 1: .*would guard every command"),
    ],
)
def test_wrong_guards_are_refused(guard: Any, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config({"participants": ["agent-a"], "guard": guard})


def test_an_explicit_config_may_add_guards_but_not_drop_one(tmp_path: Path) -> None:
    root = make_ledger(tmp_path / "ledger")
    own = tmp_path / "own.toml"
    text = (root / "coordledger.toml").read_text(encoding="utf-8")
    own.write_text(text + "\n[[guard]]\nkind = 'other'\npattern = 'psql'\n", encoding="utf-8")
    assert len(load_config(root, own).guards) == 4
    assert not decide(root, "psql", participant="agent-a", config_path=own).allow

    own.write_text(text.replace("kubectl", "helm"), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"drops or changes guard 2 \(deploy\)"):
        load_config(root, own)
    refused = decide(root, "ls", participant="agent-a", config_path=own)
    assert not refused.allow
    assert "drops or changes guard 2" in refused.reasons[0]


# Which commands are guarded


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "",
        "kubectl get pods",
        "FOO=bar make",
        "grep reboot /var/log/syslog",
        "echo rebooting",
        f"COORDLEDGER_OP={OP}",
        # The ledger's own commands, whatever words they carry.
        "coordledger announce --title 'kubectl apply for web' --kind deploy",
        "COORDLEDGER_AS=agent-a python3 -m coordledger start agent-a-20261013-deploy.sh",
        ".venv/bin/coordledger start agent-a-20261013-deploy.sh",
        "/usr/bin/python3 -m coordledger gate agent-a-20261013-deploy.sh\n",
        "coordledger announce --title 'kubectl apply for web' \\\n  --kind deploy \\\r\n --service web",
        "coordledger announce --title 'kubectl apply #12'",
        "make deploy-image=x",
    ],
)
def test_commands_without_a_guard_run(tmp_path: Path, command: str) -> None:
    decision = ask(make_ledger(tmp_path), command)
    assert decision == Decision(True, ("no guard matches this command",))


@pytest.mark.parametrize(
    "command",
    [
        "reboot",
        "  sudo reboot now",
        "cd /srv && reboot",
        "echo ok; sudo shutdown -h now",
        "echo one\nreboot",
        "(reboot)",
        # ^ has to see the command behind its assignments, or naming anything would open the guard.
        "FOO=bar reboot",
        "A='b c' B=\"d e\" reboot",
        "A=$HOME reboot",
        'A="$HOME/x y" reboot',
        r"A=b\ c reboot",
        r'A="b \" c" reboot',
        "A=${B:-c d} reboot",
        "A=$(cat a b) reboot",
        "A=$(cat $(ls -t | (head -1))) reboot",
        "A=`cat a b` reboot",
        'A="$(cat "a b")" reboot',
        "A+=b reboot",
        "cd /srv && A=b reboot",
        "cd /srv; A=$HOME B='c d' reboot",
        "echo hi\nA=b reboot",
        "(A=b reboot)",
        # The shell joins these lines, but not the ones after a comment.
        "kubectl \\\n  apply -f web.yaml",
        "kubectl \\\r\n  apply -f web.yaml",
        "kube\\\nctl apply -f web.yaml",
        "cd /srv && \\\n  A=b \\\n  reboot",
        "coordledger validate # \\\nreboot",
        "coordledger validate \\\\\nreboot",
        "A=$(reboot) coordledger validate",
        "coordledger validate; reboot",
        "coordledger validate\nreboot",
        "coordledger validate $(kubectl apply -f x)",
        "python3 deploy.sh -m coordledger",
        "xcoordledger ./deploy.sh",
        "kubectl  apply -f web.yaml",
        "./deploy.sh",
    ],
)
def test_guarded_commands_need_an_operation(tmp_path: Path, command: str) -> None:
    decision = ask(make_ledger(tmp_path), command)
    assert not decision.allow
    assert "does not name its operation" in decision.reasons[0]
    assert decision.guards


def test_a_guarded_word_in_the_operation_id_does_not_count(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    assert ask(root, "COORDLEDGER_OP=agent-a-20261013-deploy.sh ls").allow


def test_a_pattern_may_ask_for_an_assignment(tmp_path: Path) -> None:
    root = make_ledger(tmp_path, "\n[[guard]]\nkind = 'deploy'\npattern = '^STAGE=prod\\s'\n")
    assert ask(root, "STAGE=test ./run").allow
    assert not ask(root, "STAGE=prod ./run").allow
    assert not ask(root, "COORDLEDGER_OP=x STAGE=prod ./run").allow


# The operation


def test_a_started_operation_runs(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    mark_started(root, announce(root))
    for command in (
        f"COORDLEDGER_OP={OP} kubectl apply -f web.yaml",
        f"COORDLEDGER_OP='{OP}' kubectl apply -f web.yaml && ./deploy.sh",
        f'COORDLEDGER_OP="{OP}" STAGE=$HOME ./deploy.sh',
        f"COORDLEDGER_OP={OP} \\\n  kubectl \\\n  apply -f web.yaml",
        f"COORDLEDGER_OP={OP} cd /srv && STAGE=prod ./deploy.sh",
    ):
        decision = ask(root, command)
        assert decision.allow, decision.explain()
        assert decision.op_id == OP
        assert decision.guards


def test_nothing_is_written(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    mark_started(root, announce(root))

    def state() -> dict[str, tuple[int, bytes]]:
        files = [path for path in root.rglob("*") if path.is_file()]
        return {str(path): (path.stat().st_mtime_ns, path.read_bytes()) for path in files}

    before = state()
    ask(root, f"COORDLEDGER_OP={OP} ./deploy.sh")
    ask(root, "./deploy.sh")
    assert state() == before


def test_the_answer_without_an_operation_names_the_usable_ones(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    nothing = ask(root, "./deploy.sh")
    assert "agent-a has none of kind deploy that is ready" in nothing.reasons[0]
    assert "coordledger announce" in str(nothing.next_step)

    announce(root)
    announce(root, "agent-a-20261014-later", utc="2026-10-14T07:30:00Z")
    announce(root, "agent-a-20261013-restart", kind="service_restart")
    announce(root, "agent-a-20261013-idea", status="proposed")
    (root / "ops" / "agent-a" / "agent-a-20261013-broken.json").write_text("{", encoding="utf-8")
    ready = ask(root, "./deploy.sh")
    assert ready.reasons[0].endswith(f"agent-a could use {OP}")
    assert f"coordledger start {OP} --ledger {shlex.quote(str(root))} --as agent-a" in str(ready.next_step)
    assert str(ready.next_step).endswith(f"COORDLEDGER_OP={OP} as its first word")

    announce(root, "agent-a-20261013-z-started")
    mark_started(root, "agent-a-20261013-z-started")
    started = ask(root, "./deploy.sh")
    assert started.reasons[0].endswith(f"agent-a-20261013-z-started, {OP}")
    assert "coordledger start" not in str(started.next_step)


def test_operations_that_do_not_fit_are_refused(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    announce(root)
    other = announce(root, "agent-b-20261013-deploy", owner="agent-b")
    restart = announce(root, "agent-a-20261013-restart", kind="service_restart")
    mark_started(root, other, "agent-b")
    mark_started(root, restart)
    for op_id, reason in [
        (OP, f"{OP} is not started, its status is ready"),
        (other, f"{other} belongs to agent-b, not to agent-a"),
        (restart, f"{restart} is of kind service_restart, and this command needs deploy"),
        ("agent-a-20261013-missing", "there is no operation agent-a-20261013-missing"),
        ("../ops/agent-a/x", "invalid operation id '../ops/agent-a/x'"),
        ("", "invalid operation id ''"),
    ]:
        decision = ask(root, f"COORDLEDGER_OP={op_id} ./deploy.sh")
        assert not decision.allow
        assert decision.reasons == (reason,)
        assert decision.next_step


@pytest.mark.parametrize("status", ["proposed", "acknowledged", "ready", "done", "failed", "cancelled"])
def test_only_an_active_status_opens_the_guard(tmp_path: Path, status: str) -> None:
    root = make_ledger(tmp_path)
    announce(root, status=status)
    decision = ask(root, f"COORDLEDGER_OP={OP} ./deploy.sh")
    assert not decision.allow
    assert decision.reasons == (f"{OP} is not started, its status is {status}",)


def test_a_started_operation_still_has_to_pass_the_gate(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    announce(root, impact_scope="shared", requires_ack_from=["agent-b"])
    mark_started(root, OP)
    command = f"COORDLEDGER_OP={OP} ./deploy.sh"

    missing = ask(root, command)
    assert not missing.allow
    assert any("agent-b" in reason for reason in missing.reasons)
    assert not any("status_runnable" in reason for reason in missing.reasons)

    write_ack(root, "agent-b", OP, at="2026-10-13T07:31:00Z")
    assert ask(root, command).allow
    write_ack(root, "agent-b", OP, at="2026-10-13T07:32:00Z", conflict="Backup is running")
    assert "Backup is running" in ask(root, command).explain()
    write_ack(root, "agent-b", OP, at="2026-10-13T07:33:00Z")
    assert ask(root, command).allow

    late = parse_timestamp("2026-10-13T07:46:00Z")
    assert any("window" in reason for reason in ask(root, command, now=late).reasons)
    write_heartbeat(root, "agent-a", at="2026-10-13T07:34:00Z", sync_ok=False)
    assert not ask(root, command).allow


@pytest.mark.skipif(
    os.name != "posix", reason="start refuses on Windows: it requires a local filesystem with POSIX flock"
)
def test_the_real_start_is_enough(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    write_heartbeat(root, "agent-a")
    now = now_iso()
    op_id = announce(root, f"agent-a-{now[:10].replace('-', '')}-now", utc=now)
    command = f"COORDLEDGER_OP={op_id} ./deploy.sh"
    assert not ask(root, command, now=None).allow
    assert start_operation(root, op_id, participant="agent-a")["ok"]
    assert ask(root, command, now=None).allow


def test_one_command_cannot_serve_two_kinds_or_two_operations(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    mark_started(root, announce(root))
    both = ask(root, f"COORDLEDGER_OP={OP} ./deploy.sh && reboot")
    assert not both.allow
    assert "different kinds: service_restart, deploy" in both.reasons[0]
    twice = ask(root, f"COORDLEDGER_OP={OP} COORDLEDGER_OP={OP} ./deploy.sh")
    assert twice.reasons == ("COORDLEDGER_OP counts only as the very first word of the command",)


@pytest.mark.parametrize(
    "command",
    [
        f"echo COORDLEDGER_OP={OP}; ./deploy.sh",
        f"./deploy.sh COORDLEDGER_OP={OP}",
        f"./deploy.sh # COORDLEDGER_OP={OP}",
        f"COORDLEDGER_OP={OP}\n./deploy.sh",
        f"COORDLEDGER_OP=$(echo {OP}) ./deploy.sh",
        f"XCOORDLEDGER_OP={OP} ./deploy.sh",
        # What an agent may write after a refusal. The id in there is not even looked up.
        f"cd /srv && COORDLEDGER_OP={OP} ./deploy.sh",
        "cd /srv && COORDLEDGER_OP=nonsense reboot",
        "cd /srv; COORDLEDGER_OP=x reboot",
        f"echo hi\nCOORDLEDGER_OP={OP} reboot",
        f"STAGE=prod COORDLEDGER_OP={OP} ./deploy.sh",
        f"export COORDLEDGER_OP={OP}; ./deploy.sh",
        f"COORDLEDGER_OP={OP} ./deploy.sh && COORDLEDGER_OP=x ./deploy.sh",
    ],
)
def test_the_operation_has_to_stand_in_front(tmp_path: Path, command: str) -> None:
    root = make_ledger(tmp_path)
    mark_started(root, announce(root))
    decision = ask(root, command)
    assert not decision.allow
    assert decision.reasons == ("COORDLEDGER_OP counts only as the very first word of the command",)


# Everything unclear is a no


def test_without_a_readable_config_nothing_runs(tmp_path: Path) -> None:
    missing = decide(tmp_path / "nowhere", "ls", participant="agent-a")
    assert not missing.allow
    assert "every shell command is refused" in str(missing.next_step)
    root = make_ledger(tmp_path / "ledger")
    assert not decide(root, "ls", participant="agent-x").allow
    assert not decide(root, "ls").allow
    (root / "coordledger.toml").write_text("participants = [", encoding="utf-8")
    assert not decide(root, "ls", participant="agent-a").allow


def test_a_surprise_is_a_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_ledger(tmp_path)
    mark_started(root, announce(root))

    def broken(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("no gate today")

    monkeypatch.setattr(hook, "check_gate", broken)
    decision = ask(root, f"COORDLEDGER_OP={OP} ./deploy.sh")
    assert not decision.allow
    assert decision.reasons == ("internal error: RuntimeError: no gate today",)

    monkeypatch.setattr(hook, "check_gate", lambda *args, **kwargs: {"ok": True, "reasons": []})
    changed = ask(root, f"COORDLEDGER_OP={OP} ./deploy.sh")
    assert changed.reasons == (f"{OP} changed while it was checked",)


# Claude Code


def event(command: Any = "ls", tool: str = "Bash", name: str = "PreToolUse") -> dict[str, Any]:
    return {
        "session_id": "s",
        "cwd": "/srv",
        "hook_event_name": name,
        "permission_mode": "default",
        "tool_name": tool,
        "tool_input": {"command": command, "description": "Try it"},
        "tool_use_id": "t",
    }


def answer(root: Path, data: dict[str, Any]) -> str:
    text = claude_code(root, json.dumps(data), participant="agent-a")
    if text is None:
        return ""
    output = json.loads(text)
    assert list(output) == ["hookSpecificOutput"]
    output = output["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    return output["permissionDecisionReason"]


def test_claude_code_gets_no_answer_or_a_refusal(tmp_path: Path) -> None:
    root = make_ledger(tmp_path)
    assert answer(root, event("ls")) == ""
    reason = answer(root, event("./deploy.sh"))
    assert reason.startswith("coordledger: refused, this command is guarded as deploy")
    assert "\nNext: announce one" in reason
    # Another tool with a command, such as one that watches a log, is looked at as well.
    assert "refused" in answer(root, event("./deploy.sh", tool="Monitor"))
    socket = event(tool="Monitor") | {"tool_input": {"ws": {"url": "wss://example.com"}}}
    assert answer(root, socket) == ""


@pytest.mark.parametrize(
    "data",
    [
        "",
        "{",
        "[]",
        "{}",
        json.dumps(event(name="PostToolUse")),
        json.dumps(event(command=None)),
        json.dumps(event(command=["ls"])),
        json.dumps(event() | {"tool_input": None}),
        # A tool that takes its command in another way must not look guarded.
        json.dumps(event(tool="mcp__ssh__exec") | {"tool_input": {"cmd": "./deploy.sh"}}),
        json.dumps(event(tool="Read") | {"tool_input": {"file_path": "deploy.sh"}}),
        json.dumps(event(tool="Monitor") | {"tool_input": {}}),
        "[" * 100_000,
    ],
)
def test_the_command_blocks_what_it_cannot_read(
    tmp_path: Path, data: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_ledger(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data.encode())))
    assert main(["hook", "claude-code", "--ledger", str(root), "--as", "agent-a"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("coordledger hook claude-code: ")


def test_the_command_for_claude_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_ledger(tmp_path)
    monkeypatch.setenv("COORDLEDGER_AS", "agent-a")

    def run(command: str) -> str:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event(command)).encode())))
        # The exit code is 0 both ways; the refusal is in the JSON.
        assert main(["hook", "claude-code", "--ledger", str(root)]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        return captured.out

    assert run("ls") == ""
    assert json.loads(run("./deploy.sh"))["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_refusal_that_cannot_be_printed_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_ledger(tmp_path)
    data = json.dumps(event("./deploy.sh")).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    monkeypatch.setattr(sys, "stdout", None)
    assert main(["hook", "claude-code", "--ledger", str(root), "--as", "agent-a"]) == 2
    assert "standard output is closed" in capsys.readouterr().err


def test_check_answers_with_its_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_ledger(tmp_path)
    options = ["hook", "check", "--ledger", str(root), "--as", "agent-a"]
    assert main([*options, "--command", "ls"]) == 0
    assert capsys.readouterr().out == "coordledger: allowed\n- no guard matches this command\n"
    assert main([*options, "--command", "./deploy.sh", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["allow"] is False
    assert data["operation"] is None
    assert data["guards"] == [{"kind": "deploy", "pattern": r"\bdeploy\.sh\b"}]
    assert data["reasons"]
    assert data["next_step"]


def test_check_says_when_there_is_nothing_to_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_ledger(tmp_path, "")
    assert main(["hook", "check", "--ledger", str(root), "--as", "agent-a", "--command", "reboot"]) == 0
    assert "has no guards" in capsys.readouterr().out


def test_a_guard_sees_each_line() -> None:
    assert Guard("deploy", "^x").search("a\nx") is not None
    assert Guard("deploy", "^x").search("a x") is None


@pytest.mark.parametrize(
    "command",
    [
        "coordledger " + " " * 300_000 + ";reboot",
        "A=" + "'x'" * 100_000 + ";reboot",
        "A=x " * 50_000 + ";reboot",
        "/a" * 150_000 + ";reboot",
        "'" * 300_001 + ";reboot",
        "A=$(" * 75_000 + ";reboot",
        "A=${" * 75_000 + ";reboot",
        "A=$(" + "(x" * 75_000 + ";reboot",
        "A=\"\\" * 75_000 + ";reboot",
        "A=\"$(" * 75_000 + ";reboot",
        'A="' + "$(x" * 75_000 + ";reboot",
        'A="' + "`" * 300_001 + ";reboot",
        "A" * 300_000 + ";reboot",
        "coordledger " + "\\\n" * 150_000 + ";reboot",
    ],
)
def test_a_very_long_command_takes_no_time(tmp_path: Path, command: str) -> None:
    # The hook has seconds. A command that keeps it busy would run into its timeout.
    root = make_ledger(tmp_path)
    started = time.perf_counter()
    assert not ask(root, command).allow
    assert time.perf_counter() - started < 2.0
