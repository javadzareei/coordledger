"""compare_shared_services: an opt-in that lets a shared operation stop only same-service work."""

from __future__ import annotations

import pytest

from coordledger.check import (
    ConfigError,
    LedgerConfig,
    _shared_pair_conflict,
    config_weakens,
    parse_config,
    parse_timestamp,
)
from coordledger.gate import check_gate, list_windows, validate_ledger
from coordledger.ops import (
    announce_operation,
    init_ledger,
    write_ack,
    write_authorization,
)

NOW = parse_timestamp("2026-10-13T07:35:00Z")
assert NOW is not None


def _config(compare_shared_services: bool = False) -> LedgerConfig:
    return LedgerConfig(
        participants=("agent-a", "agent-b"),
        compare_shared_services=compare_shared_services,
    )


def _announce_pair(ledger, services_a, services_b, active="both") -> tuple[str, str]:
    """Announce two overlapping shared operations and mark them ``in_progress``.

    ``active`` names which operation becomes active: ``"a"``, ``"b"`` or ``"both"``. The records
    are edited directly so the tests do not depend on the gate letting a second ``start``
    through.
    """
    import json as _json

    op_a = "agent-a-20261013-release"
    op_b = "agent-b-20261013-release"
    for participant, op_id, services in (
        ("agent-a", op_a, services_a),
        ("agent-b", op_b, services_b),
    ):
        announce_operation(
            ledger,
            participant,
            op_id=op_id,
            kind="hard_reset",
            title="Planned work",
            services=services,
            impact_scope="shared",
            utc="2026-10-13T07:30:00Z",
            window_s=900,
            rollback="Undo",
            backup_ready=True,
            backup_detail="Snapshot",
            status="ready",
        )
        write_ack(
            ledger, "agent-b" if participant == "agent-a" else "agent-a", op_id, at="2026-10-13T07:00:00Z"
        )
        write_authorization(ledger, op_id, by="ops-lead", channel="ticket-9", at="2026-10-13T07:00:00Z")
        mark_active = (
            active == "both"
            or (active == "a" and op_id == op_a)
            or (active == "b" and op_id == op_b)
        )
        if mark_active:
            rel = ledger / "ops" / participant / f"{op_id}.json"
            record = _json.loads(rel.read_text(encoding="utf-8"))
            record["status"] = "in_progress"
            rel.write_text(_json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return op_a, op_b


def _ledger_with_pair(tmp_path, services_a, services_b, compare: bool, active="both"):
    init_ledger(tmp_path, participants=["agent-a", "agent-b"])
    op_a, op_b = _announce_pair(tmp_path, services_a, services_b, active=active)
    if compare:
        toml = tmp_path / "coordledger.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8") + "\ncompare_shared_services = true\n", encoding="utf-8"
        )
    return tmp_path, op_a, op_b


# --- configuration ---------------------------------------------------------


def test_setting_is_off_by_default() -> None:
    config = parse_config({"participants": ["agent-a", "agent-b"]})
    assert config.compare_shared_services is False


def test_setting_must_be_a_bool() -> None:
    with pytest.raises(ConfigError):
        parse_config({"participants": ["agent-a"], "compare_shared_services": "yes"})


def test_turning_the_setting_on_weakens_an_override_config() -> None:
    ledger = _config(False)
    problems = config_weakens(ledger, _config(True))
    assert any("compare_shared_services" in p for p in problems)
    assert config_weakens(ledger, _config(False)) == []


# --- the shared comparison function ---------------------------------------


def _op(services, owner="x") -> dict:
    return {
        "id": f"{owner}-op",
        "owner": owner,
        "impact_scope": "shared",
        "services": services,
        "planned": {"utc": "2026-10-13T07:30:00Z", "window_s": 900},
        "status": "in_progress",
    }


def test_without_the_setting_everything_stops() -> None:
    assert _shared_pair_conflict(_op(["web"]), _op(["db"], "y"), NOW, _config(False)) == (True, None)


def test_same_service_stops_and_the_reason_names_it() -> None:
    conflict, service = _shared_pair_conflict(_op(["web", "db"]), _op(["db"], "y"), NOW, _config(True))
    assert (conflict, service) == (True, "db")


def test_different_services_do_not_stop() -> None:
    assert _shared_pair_conflict(_op(["web"]), _op(["db"], "y"), NOW, _config(True)) == (False, None)


@pytest.mark.parametrize("services_a", [None, [], [""], ["  "]])
@pytest.mark.parametrize("services_b", [None, [], ["db"], [""]])
def test_empty_or_missing_services_stop_everything(services_a, services_b) -> None:
    assert _shared_pair_conflict(_op(services_a), _op(services_b, "y"), NOW, _config(True))[0] is True


def test_windows_that_do_not_overlap_never_conflict() -> None:
    other = _op(["web"], "y")
    other["planned"] = {"utc": "2026-10-13T09:30:00Z", "window_s": 900}
    assert _shared_pair_conflict(_op(["web"]), other, NOW, _config(True)) == (False, None)


# --- the gate and the ledger check ----------------------------------------


def test_gate_unchanged_without_the_setting(tmp_path) -> None:
    ledger, op_a, _op_b = _ledger_with_pair(tmp_path, ["web"], ["db"], compare=False, active="b")
    result = check_gate(ledger, op_a, now=NOW, synced_at=NOW)
    assert not result["ok"], result["reasons"]
    assert any("shared impact" in r for r in result["reasons"])


def test_gate_stops_only_on_the_same_service(tmp_path) -> None:
    ledger, op_a, _op_b = _ledger_with_pair(tmp_path, ["web"], ["db"], compare=True, active="b")
    ok = check_gate(ledger, op_a, now=NOW, synced_at=NOW)
    assert ok["ok"], ok["reasons"]

    # Give the second operation the same service -> the gate refuses and names it.
    record_path = ledger / "ops" / "agent-b" / f"{_op_b}.json"
    record = __import__("json").loads(record_path.read_text(encoding="utf-8"))
    record["services"] = ["web"]
    record_path.write_text(__import__("json").dumps(record, indent=2) + "\n", encoding="utf-8")
    blocked = check_gate(ledger, op_a, now=NOW, synced_at=NOW)
    assert not blocked["ok"], blocked["reasons"]
    assert any("service web" in r for r in blocked["reasons"])


def test_gate_still_stops_when_one_side_has_no_services(tmp_path) -> None:
    ledger, op_a, _op_b = _ledger_with_pair(tmp_path, ["web"], [], compare=True, active="b")
    blocked = check_gate(ledger, op_a, now=NOW, synced_at=NOW)
    assert not blocked["ok"], blocked["reasons"]


@pytest.mark.parametrize("blank", ["", "  "])
def test_gate_still_stops_when_a_service_name_is_blank(tmp_path, blank) -> None:
    # A blank name names no service, so the pair must stop everything (fail closed).
    ledger, op_a, _op_b = _ledger_with_pair(tmp_path, [blank], ["api"], compare=True, active="b")
    blocked = check_gate(ledger, op_a, now=NOW, synced_at=NOW)
    assert not blocked["ok"], blocked["reasons"]


def test_validate_ledger_reason_names_the_service(tmp_path) -> None:
    ledger, _op_a, _op_b = _ledger_with_pair(tmp_path, ["web"], ["web"], compare=True)
    errors = dict(validate_ledger(ledger, now=NOW))
    rel = "ops/agent-a/agent-a-20261013-release.json"
    assert any("shared impact on service web" in e for e in errors[rel])
    assert any("service web" in e for e in errors["ops/agent-b/agent-b-20261013-release.json"])


def test_validate_ledger_leaves_different_services_alone(tmp_path) -> None:
    ledger, _op_a, _op_b = _ledger_with_pair(tmp_path, ["web"], ["db"], compare=True)
    errors = dict(validate_ledger(ledger, now=NOW))
    assert errors["ops/agent-a/agent-a-20261013-release.json"] == []
    assert errors["ops/agent-b/agent-b-20261013-release.json"] == []


def test_planned_windows_respect_the_service_comparison(tmp_path) -> None:
    ledger, op_a, op_b = _ledger_with_pair(tmp_path, ["web"], ["db"], compare=True)
    windows, _invalid = list_windows(ledger, now=NOW)
    windows = {w["id"]: w for w in windows}
    assert windows[op_a]["overlaps"] == []
    assert windows[op_b]["overlaps"] == []

    record_path = ledger / "ops" / "agent-b" / f"{op_b}.json"
    record = __import__("json").loads(record_path.read_text(encoding="utf-8"))
    record["services"] = ["web"]
    record_path.write_text(__import__("json").dumps(record, indent=2) + "\n", encoding="utf-8")
    windows, _invalid = list_windows(ledger, now=NOW)
    windows = {w["id"]: w for w in windows}
    assert windows[op_a]["overlaps"] == [op_b]


def test_service_names_are_compared_without_blanks_or_case() -> None:
    conflict, service = _shared_pair_conflict(_op(["api"]), _op(["api "], "y"), NOW, _config(True))
    assert (conflict, service) == (True, "api")


def test_service_names_are_compared_without_upper_or_lower_case() -> None:
    conflict, service = _shared_pair_conflict(_op(["API"]), _op(["api"], "y"), NOW, _config(True))
    assert conflict is True
    assert service in ("API", "api")


def test_stripped_and_casefolded_names_still_differ_from_others() -> None:
    assert _shared_pair_conflict(_op(["api"]), _op(["db"], "y"), NOW, _config(True)) == (False, None)
