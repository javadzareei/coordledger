"""Tests for pure configuration parsing, schema validation, and gate evaluation."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from coordledger.check import (
    ConfigError,
    LedgerConfig,
    _record_check,
    evaluate_gate,
    is_strict_int,
    load_config,
    load_schema,
    parse_config,
    parse_timestamp,
    plan_digest,
    validate_ack,
    validate_auth,
    validate_evidence,
    validate_heartbeat,
    validate_operation,
)

T = parse_timestamp("2026-10-13T07:30:00Z")
assert T is not None


def default_config(**over: Any) -> LedgerConfig:
    params: dict[str, Any] = {
        "participants": ("agent-a", "agent-b"),
        "max_sync_age_s": 1800,
        "prerequisites": {
            "hard_reset": {
                "backup_verified": "pass",
                "smoke_test": "pass",
            }
        },
    }
    params.update(over)
    return LedgerConfig(**params)


def base_op(**over: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "schema_version": 1,
        "id": "agent-a-20261013-hard-reset",
        "owner": "agent-a",
        "kind": "hard_reset",
        "title": "Planned host reboot",
        "services": ["whole-host"],
        "impact_scope": "shared",
        "impact": "Host reboots during maintenance window",
        "planned": {
            "utc": "2026-10-13T07:30:00Z",
            "window_s": 900,
            "local": "2026-10-13T09:30:00",
            "timezone": "Europe/Berlin",
        },
        "requires_ack_from": ["agent-b"],
        "prerequisites": {"backup_verified": "pass", "smoke_test": "pass"},
        "commit": "n/a",
        "backup": {"ready": True, "detail": "Snapshots verified"},
        "rollback": "Boot previous kernel entry automatically",
        "status": "acknowledged",
        "created_at": "2026-10-11T05:00:00Z",
        "updated_at": "2026-10-11T05:00:00Z",
    }
    op.update(over)
    return op


def auth_ok(op_id: str = "agent-a-20261013-hard-reset", **over: Any) -> dict[str, Any]:
    auth: dict[str, Any] = {
        "schema_version": 1,
        "operation_id": op_id,
        "owner_authorized": True,
        "by": "ops-lead",
        "at": "2026-10-11T05:00:00Z",
    }
    auth.update(over)
    return auth


def ack_ok(op_id: str = "agent-a-20261013-hard-reset", **over: Any) -> dict[str, Any]:
    ack: dict[str, Any] = {
        "schema_version": 1,
        "operation_id": op_id,
        "acker": "agent-b",
        "ack": True,
        "at": "2026-10-11T06:00:00Z",
    }
    ack.update(over)
    return ack


def run_gate(
    op: dict[str, Any] | None = None,
    acks: list[dict[str, Any]] | None = None,
    auth: Any = "ok",
    now: float | None = None,
    synced_ago: float | None = 120,
    config: LedgerConfig | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    eval_now = T + 300 if now is None else now
    sync = None if synced_ago is None else {"ok": True, "fetched_at": eval_now - synced_ago}
    operation = base_op() if op is None else op
    digest = plan_digest(operation)
    resolved_auth = auth_ok(plan_digest=digest) if auth == "ok" else auth
    return evaluate_gate(
        operation,
        acks if acks is not None else [ack_ok(plan_digest=digest)],
        resolved_auth,
        eval_now,
        sync,
        config=config if config is not None else default_config(),
        **kwargs,
    )


def test_a_fully_satisfied_reset_passes() -> None:
    res = run_gate()
    assert res["ok"], res["reasons"]


def test_every_missing_condition_fails_the_gate() -> None:
    assert not run_gate(auth=None)["ok"]
    assert not run_gate(auth=auth_ok(owner_authorized=False))["ok"]
    assert not run_gate(acks=[])["ok"]
    assert not run_gate(acks=[ack_ok(ack=False)])["ok"]
    assert not run_gate(acks=[ack_ok(conflict="shares the recorder network")])["ok"]
    assert not run_gate(op=base_op(status="proposed"))["ok"]
    assert not run_gate(op=base_op(backup={"ready": False}))["ok"]
    assert not run_gate(
        op=base_op(prerequisites={"backup_verified": "pass", "smoke_test": "pending"})
    )["ok"]
    assert not run_gate(synced_ago=None)["ok"]
    assert not run_gate(synced_ago=5000)["ok"]
    assert not run_gate(synced_ago=-120)["ok"]
    assert not run_gate(now=T - 60)["ok"]
    assert not run_gate(now=T + 100000)["ok"]


def test_own_project_operations_need_no_ack_or_auth() -> None:
    op = base_op(
        kind="service_restart",
        impact_scope="own_project",
        requires_ack_from=[],
        prerequisites={},
    )
    res = evaluate_gate(
        op,
        [],
        None,
        T + 300,
        {"ok": True, "fetched_at": T + 180},
        config=default_config(),
    )
    assert res["ok"], res["reasons"]


def test_conflict_from_any_acker_blocks_even_if_not_required() -> None:
    op = base_op(kind="service_restart", impact_scope="own_project", requires_ack_from=[], prerequisites={})
    res = run_gate(op=op, acks=[ack_ok(conflict="deploy at the same minute")], auth=None)
    assert not res["ok"]
    assert any("no_conflict" in r for r in res["reasons"])


def test_shared_operation_with_empty_requires_ack_from_still_requires_peers() -> None:
    op = base_op(impact_scope="shared", requires_ack_from=[])
    res = run_gate(op=op, acks=[])
    assert not res["ok"]
    assert any("ack_agent-b" in r for r in res["reasons"])


def test_self_ack_cannot_satisfy_gate() -> None:
    op = base_op(requires_ack_from=["agent-b"])
    self_ack = ack_ok(acker="agent-a")
    res = run_gate(op=op, acks=[self_ack])
    assert not res["ok"]
    assert any("ack_agent-b" in r for r in res["reasons"])


def test_validate_rejects_bad_records() -> None:
    cfg = default_config()
    assert validate_operation(base_op(id="BAD ID"), config=cfg)
    assert validate_operation(base_op(owner="someone"), config=cfg)
    assert validate_operation(base_op(rollback="  "), config=cfg)
    assert validate_ack(
        {
            "schema_version": 1,
            "operation_id": "agent-a-20261013-hard-reset",
            "acker": "mars",
            "ack": True,
            "at": "2026-10-13T07:00:00Z",
        },
        config=cfg,
    )
    assert not validate_operation(base_op(), config=cfg)
    assert not validate_ack(ack_ok(), config=cfg)
    assert not validate_auth(auth_ok())


def test_regression_fix2_rejects_booleans_everywhere_integers_expected() -> None:
    """Fix 2 regression: bool is a subclass of int in Python and must be rejected everywhere."""
    cfg = default_config()
    assert not is_strict_int(True)
    assert not is_strict_int(False)
    assert is_strict_int(0)
    assert is_strict_int(900)

    # window_s as True or False fails both validation and gate
    for bad_window in (True, False):
        bad_op = base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": bad_window})
        errs = validate_operation(bad_op, config=cfg)
        assert any("window_s" in e for e in errs), errs
        res = run_gate(op=bad_op)
        assert not res["ok"]
        assert res["checks"]["within_window"] is False

    # schema_version=True (True == 1 in Python!) must be rejected across all record types
    assert validate_operation(base_op(schema_version=True), config=cfg)
    assert validate_ack(ack_ok(schema_version=True), config=cfg)
    assert validate_auth(auth_ok(schema_version=True))
    assert validate_heartbeat(
        {"schema_version": True, "participant": "agent-a", "at": "2026-10-13T07:30:00Z"},
        config=cfg,
    )
    assert validate_evidence(
        {
            "schema_version": True,
            "operation_id": "agent-a-20261013-hard-reset",
            "at": "2026-10-13T07:40:00Z",
            "result": "ok",
        }
    )

    # Config max_sync_age_s and schema_version reject booleans
    with pytest.raises(ConfigError):
        parse_config({"schema_version": True, "participants": ["agent-a"]})
    with pytest.raises(ConfigError):
        parse_config({"schema_version": 1, "participants": ["agent-a"], "max_sync_age_s": True})

    # evaluate_gate rejects boolean now, fetched_at, and max_sync_age_s
    assert not evaluate_gate(
        base_op(), [ack_ok()], auth_ok(), True, {"ok": True, "fetched_at": T}, config=cfg
    )["ok"]
    assert not evaluate_gate(
        base_op(), [ack_ok()], auth_ok(), T + 300, {"ok": True, "fetched_at": True}, config=cfg
    )["ok"]
    assert not evaluate_gate(
        base_op(),
        [ack_ok()],
        auth_ok(),
        T + 300,
        {"ok": True, "fetched_at": T + 200},
        config=cfg,
        max_sync_age_s=True,  # type: ignore[arg-type]
    )["ok"]

    # Prerequisite strict type match: True must not match 1 and False must not match 0
    int_cfg = default_config(prerequisites={"hard_reset": {"quorum": 1}})
    op_bool = base_op(prerequisites={"quorum": True})
    res_bool = run_gate(op=op_bool, config=int_cfg)
    assert not res_bool["ok"]
    assert res_bool["checks"]["prereq_quorum"] is False

    op_int = base_op(prerequisites={"quorum": 1})
    assert run_gate(op=op_int, config=int_cfg)["ok"]


def test_schema_parity_ranges_and_additional_properties() -> None:
    cfg = default_config()

    # window_s bounds
    assert validate_operation(base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": -1}), config=cfg)
    assert validate_operation(base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": 86401}), config=cfg)
    assert not validate_operation(base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": 0}), config=cfg)
    assert not validate_operation(
        base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": 86400}), config=cfg
    )

    # additionalProperties rejected on operation, planned, backup, ack, auth, heartbeat, evidence
    assert validate_operation({**base_op(), "unexpected": 1}, config=cfg)
    assert validate_operation(
        base_op(planned={"utc": "2026-10-13T07:30:00Z", "window_s": 900, "extra": "x"}), config=cfg
    )
    assert validate_operation(base_op(backup={"ready": True, "extra": 1}), config=cfg)
    assert validate_ack({**ack_ok(), "extra": 1}, config=cfg)
    assert validate_auth({**auth_ok(), "extra": 1})
    assert validate_heartbeat(
        {"schema_version": 1, "participant": "agent-a", "at": "2026-10-13T07:30:00Z", "extra": 1},
        config=cfg,
    )
    assert validate_evidence(
        {
            "schema_version": 1,
            "operation_id": "agent-a-20261013-hard-reset",
            "at": "2026-10-13T07:40:00Z",
            "result": "ok",
            "extra": 1,
        }
    )

    # Non-string services item rejected
    assert validate_operation(base_op(services=["ok", 123]), config=cfg)
    # Naive timestamp rejected
    assert validate_operation(base_op(created_at="2026-10-13T07:30:00"), config=cfg)
    # Owner in requires_ack_from rejected
    assert validate_operation(base_op(requires_ack_from=["agent-a"]), config=cfg)


def test_regression_fix3_configurable_participants_timezone_and_prerequisites(tmp_path: Path) -> None:
    """Fix 3 regression: participants, optional local/timezone, and prerequisites come from config."""
    # Custom participants and per-kind prerequisites in TOML
    (tmp_path / "coordledger.toml").write_text(
        """
schema_version = 1
participants = ["bot-alpha", "bot-beta", "bot-gamma"]
default_participant = "bot-alpha"
max_sync_age_s = 600
kinds = ["deploy", "maintenance"]
require_auth_kinds = ["maintenance"]

[prerequisites.deploy]
ci_green = "pass"
canary_ok = true
""".strip()
        + "\n",
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert cfg.participants == ("bot-alpha", "bot-beta", "bot-gamma")
    assert cfg.default_participant == "bot-alpha"
    assert cfg.max_sync_age_s == 600
    assert cfg.prerequisites == {"deploy": {"ci_green": "pass", "canary_ok": True}}

    # Planned without local/timezone is valid
    op = base_op(
        id="bot-alpha-20261013-api-rollout",
        owner="bot-alpha",
        kind="deploy",
        planned={"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        requires_ack_from=["bot-beta", "bot-gamma"],
        prerequisites={"ci_green": "pass", "canary_ok": True},
    )
    assert not validate_operation(op, config=cfg)

    # Planned with local requires timezone
    op_local_no_tz = base_op(
        id="bot-alpha-20261013-api-rollout",
        owner="bot-alpha",
        kind="deploy",
        planned={"utc": "2026-10-13T07:30:00Z", "window_s": 900, "local": "09:30"},
        requires_ack_from=["bot-beta"],
        prerequisites={"ci_green": "pass", "canary_ok": True},
    )
    assert any("timezone" in e for e in validate_operation(op_local_no_tz, config=cfg))

    # Gate checks custom deploy prerequisites and requires both peers (no human auth needed for deploy)
    acks = [
        ack_ok(op_id=op["id"], acker="bot-beta", plan_digest=plan_digest(op)),
        ack_ok(op_id=op["id"], acker="bot-gamma", plan_digest=plan_digest(op)),
    ]
    res = evaluate_gate(
        op,
        acks,
        None,
        T + 100,
        {"ok": True, "fetched_at": T + 50},
        config=cfg,
    )
    assert res["ok"], res["reasons"]

    # Failing a custom prerequisite blocks the deploy
    op_bad_prereq = {**op, "prerequisites": {"ci_green": "pass", "canary_ok": False}}
    res_bad = evaluate_gate(
        op_bad_prereq,
        acks,
        None,
        T + 100,
        {"ok": True, "fetched_at": T + 50},
        config=cfg,
    )
    assert not res_bad["ok"]
    assert res_bad["checks"]["prereq_canary_ok"] is False

    # JSON config also supported
    json_dir = tmp_path / "json_ledger"
    json_dir.mkdir()
    (json_dir / "coordledger.json").write_text(
        json.dumps({"schema_version": 1, "participants": ["svc-1", "svc-2"]}),
        encoding="utf-8",
    )
    cfg_json = load_config(json_dir)
    assert cfg_json.participants == ("svc-1", "svc-2")

    # Both TOML and JSON in same root raises ConfigError. An explicit config must not be weaker
    # than the ledger's own, and with two of those there is nothing to compare it with.
    (json_dir / "coordledger.toml").write_text(
        'schema_version = 1\nparticipants = ["svc-1", "svc-2"]\n', encoding="utf-8"
    )
    side = tmp_path / "side.toml"
    side.write_text('schema_version = 1\nparticipants = ["svc-1", "svc-2"]\n', encoding="utf-8")
    for explicit in (None, side, json_dir / "coordledger.toml"):
        with pytest.raises(ConfigError, match="keep only one, with or without --config$"):
            load_config(json_dir, explicit)
    (json_dir / "coordledger.json").unlink()
    assert load_config(json_dir, side).participants == ("svc-1", "svc-2")


def test_bundled_json_schemas_load_and_have_generic_ids() -> None:
    for name in ("operation", "ack", "auth", "heartbeat", "evidence"):
        schema = load_schema(name)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["$id"] == f"urn:coordledger:schema:v1:{name}"
        assert schema["additionalProperties"] is False
    with pytest.raises(ValueError):
        load_schema("does-not-exist")


def _other_shared_op(**over: Any) -> dict[str, Any]:
    other = base_op(
        id="agent-b-20261013-migration",
        owner="agent-b",
        kind="migration",
        title="Database migration",
        requires_ack_from=["agent-a"],
        status="started",
        planned={"utc": "2026-10-13T07:20:00Z", "window_s": 1800},
    )
    other.update(over)
    return other


def test_active_shared_op_of_another_participant_blocks_overlapping_window() -> None:
    res = run_gate(other_ops=[_other_shared_op()])
    assert not res["ok"]
    assert res["checks"]["no_shared_overlap"] is False
    assert any("agent-b-20261013-migration" in r for r in res["reasons"])


def test_shared_overlap_ignores_finished_same_owner_and_disjoint_ops() -> None:
    harmless = [
        _other_shared_op(id="agent-b-20261013-done", status="done"),
        _other_shared_op(id="agent-a-20261013-other", owner="agent-a"),
        _other_shared_op(
            id="agent-b-20261013-later",
            planned={"utc": "2026-10-13T09:00:00Z", "window_s": 600},
        ),
    ]
    res = run_gate(other_ops=harmless)
    assert res["ok"], res["reasons"]
    assert "no_shared_overlap" not in res["checks"]


def test_active_op_past_its_planned_window_still_blocks() -> None:
    # Planned 06:00 to 06:30 and still running when this operation asks at 07:35.
    late = {"utc": "2026-10-13T06:00:00Z", "window_s": 1800}
    for status in ("started", "in_progress"):
        res = run_gate(other_ops=[_other_shared_op(status=status, planned=late)])
        assert res["checks"]["no_shared_overlap"] is False
        reason = next(r for r in res["reasons"] if "past its planned window" in r)
        assert "agent-b-20261013-migration (owner agent-b)" in reason

    # An operation inside its window is not called late, and one that has ended does not block.
    res_on_time = run_gate(other_ops=[_other_shared_op()])
    assert not any("past its planned window" in r for r in res_on_time["reasons"])
    for status in ("done", "failed", "cancelled"):
        res = run_gate(other_ops=[_other_shared_op(status=status, planned=late)])
        assert res["ok"], res["reasons"]


def test_shared_op_is_blocked_by_another_participants_active_own_project_op() -> None:
    # validate flags an active pair when either side is shared, so the gate must refuse it too.
    res = run_gate(other_ops=[_other_shared_op(impact_scope="own_project")])
    assert not res["ok"]
    assert res["checks"]["no_shared_overlap"] is False
    assert any("agent-b-20261013-migration" in r for r in res["reasons"])


def test_own_project_ops_of_different_participants_do_not_overlap_block() -> None:
    op = base_op(impact_scope="own_project")
    res = run_gate(op=op, other_ops=[_other_shared_op(impact_scope="own_project")])
    assert res["ok"], res["reasons"]
    assert "no_shared_overlap" not in res["checks"]

    # Another participant's active shared operation still blocks an own_project one.
    res_shared = run_gate(op=op, other_ops=[_other_shared_op()])
    assert res_shared["checks"]["no_shared_overlap"] is False


def test_shared_overlap_fails_closed_on_unreadable_other_window() -> None:
    res = run_gate(other_ops=[_other_shared_op(planned={"utc": "not a time", "window_s": 60})])
    assert not res["ok"]
    assert res["checks"]["no_shared_overlap"] is False


def test_ack_operation_id_needs_a_calendar_date() -> None:
    for day in ("99999999", "20230229", "20260431", "00000101"):
        assert validate_ack(ack_ok(f"agent-b-{day}-demo"))
    assert not validate_ack(ack_ok("agent-b-20240229-demo"))


def test_operation_id_can_have_date_like_tokens_in_owner_or_slug() -> None:
    from coordledger.ops import make_operation_id

    for owner, slug in (
        ("agent-b", "report-20260431-qa"),
        ("agent-20260431", "report"),
        ("agent-20260431", "20260431-qa"),
    ):
        op_id = make_operation_id(owner, "2026-12-16T12:00:00Z", slug)
        assert op_id == f"{owner}-20261216-{slug}"
        assert not validate_ack(ack_ok(op_id))
    assert validate_ack(ack_ok("agent-20260431-20260229-demo"))


def test_ack_conflict_requires_nonblank_text() -> None:
    from coordledger.check import validate_ack

    ack = {
        "schema_version": 1,
        "operation_id": "ab-20260601-deploy",
        "acker": "agent-b",
        "ack": False,
        "at": "2026-06-01T12:00:00Z",
    }
    for text in (None, "overlapping deployment"):
        assert validate_ack({**ack, "conflict": text}) == []
    for blank in ("", "  \t"):
        assert "conflict must not be blank" in validate_ack({**ack, "conflict": blank})


def test_duplicate_check_does_not_overwrite_the_first_result() -> None:
    checks: dict[str, bool] = {}
    _record_check(checks, "sync_fresh", False)
    with pytest.raises(ValueError, match="duplicate check name: sync_fresh"):
        _record_check(checks, "sync_fresh", True)
    assert checks == {"sync_fresh": False}


@pytest.mark.parametrize(
    ("raw_config", "expected_message"),
    [
        # Root
        ([], "configuration root must be a table/object"),
        # Unknown key
        (
            {"participants": ["alice", "bob"], "colour": "red"},
            "unknown configuration key(s): colour",
        ),
        # participants
        (
            {"participants": []},
            "participants must be a non-empty list of participant names",
        ),
        (
            {"participants": ["alice", 3]},
            "every entry in participants must be a string",
        ),
        (
            {"participants": ["alice", "alice"]},
            "duplicate participant name: 'alice'",
        ),
        # default_participant
        (
            {"participants": ["alice", "bob"], "default_participant": 3},
            "default_participant must be a string",
        ),
        (
            {"participants": ["alice", "bob"], "default_participant": "carol"},
            "default_participant 'carol' is not in participants",
        ),
        # ack_policy
        (
            {"participants": ["alice", "bob"], "ack_policy": "some"},
            "ack_policy must be all or listed",
        ),
        # kinds
        (
            {"participants": ["alice", "bob"], "kinds": []},
            "kinds must be a non-empty list of strings",
        ),
        (
            {"participants": ["alice", "bob"], "kinds": ["start", "Bad Kind"]},
            "invalid operation kind: 'Bad Kind'",
        ),
        (
            {"participants": ["alice", "bob"], "kinds": ["start", "start"]},
            "duplicate operation kind: 'start'",
        ),
        # require_auth_kinds
        (
            {"participants": ["alice", "bob"], "require_auth_kinds": "start"},
            "require_auth_kinds must be a list of strings",
        ),
        (
            {
                "participants": ["alice", "bob"],
                "kinds": ["start"],
                "require_auth_kinds": ["deploy"],
            },
            "require_auth_kinds entry 'deploy' is not in kinds",
        ),
        # prerequisites
        (
            {"participants": ["alice", "bob"], "prerequisites": []},
            "prerequisites must be a mapping of kind -> prerequisite map",
        ),
        (
            {"participants": ["alice", "bob"], "prerequisites": {"start": 3}},
            "each prerequisites entry must map a kind name to a key/value object",
        ),
        (
            {
                "participants": ["alice", "bob"],
                "kinds": ["start"],
                "prerequisites": {"deploy": {}},
            },
            "prerequisites key 'deploy' is not in kinds",
        ),
        (
            {"participants": ["alice", "bob"], "kinds": ["start"], "prerequisites": {"start": {" ": 1}}},
            "prerequisites.start has an invalid key: ' '",
        ),
        (
            {"participants": ["alice", "bob"], "kinds": ["start"], "prerequisites": {"start": {"a": [1]}}},
            "prerequisites.start.a must be a string, integer, boolean, or null",
        ),
    ],
)
def test_parse_config_invalid_messages(raw_config, expected_message):
    with pytest.raises(ConfigError, match=re.escape(expected_message)):
        parse_config(raw_config)