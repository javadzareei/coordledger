"""Command-line interface for coordledger.

Provides subcommands for initializing a ledger, recording heartbeats, announcing
operations, writing peer acknowledgments and human authorizations, updating status,
recording evidence, reviewing pending work, validating all records, and running the
fail-closed execution gate.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from coordledger import __version__
from coordledger.check import (
    DEFAULT_MAX_SYNC_AGE_S,
    EVIDENCE_RESULTS,
    SCOPES,
    STATUSES,
    ConfigError,
    load_config,
)
from coordledger.gate import check_gate, find_pending, parse_time_arg, validate_ledger
from coordledger.ops import (
    ENV_PARTICIPANT,
    LedgerOperationError,
    announce_operation,
    init_ledger,
    parse_prereq_assignment,
    resolve_participant,
    review_ledger,
    set_operation_status,
    start_operation,
    write_ack,
    write_authorization,
    write_evidence,
    write_heartbeat,
)


def _split_csv_list(items: list[str] | None) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for item in items:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out


def _parse_init_prereqs(items: list[str] | None) -> dict[str, dict[str, Any]]:
    prereqs: dict[str, dict[str, Any]] = {}
    for raw in items or []:
        if ":" not in raw:
            raise LedgerOperationError(
                f"init --prereq must use KIND:KEY=VALUE format, got {raw!r}"
            )
        kind, rest = raw.split(":", 1)
        kind = kind.strip()
        if not kind:
            raise LedgerOperationError(f"empty kind in --prereq {raw!r}")
        key, val = parse_prereq_assignment(rest)
        prereqs.setdefault(kind, {})[key] = val
    return prereqs


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--version", action="version", version=f"coordledger {__version__}")
    common.add_argument(
        "--ledger",
        default=argparse.SUPPRESS,
        help="Path to the coordination ledger directory (default: current directory)",
    )
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Explicit path to coordledger.toml or coordledger.json",
    )
    common.add_argument(
        "--as",
        dest="participant",
        default=argparse.SUPPRESS,
        help="Acting participant name (overrides COORDLEDGER_AS and default_participant)",
    )

    parser = argparse.ArgumentParser(
        prog="coordledger",
        description="Git-native, fail-closed coordination ledger for multiple agents.",
    )
    parser.add_argument("--version", action="version", version=f"coordledger {__version__}")
    parser.add_argument(
        "--ledger",
        default=".",
        help="Path to the coordination ledger directory (default: current directory)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Explicit path to coordledger.toml or coordledger.json",
    )
    parser.add_argument(
        "--as",
        dest="participant",
        default=None,
        help="Acting participant name (overrides COORDLEDGER_AS and default_participant)",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize a new coordination ledger")
    p_init.add_argument("--ack-policy", choices=("all", "listed"), default="all")
    p_init.add_argument("ledger_dir", nargs="?", default=None, help="Target ledger directory")
    p_init.add_argument(
        "--participants",
        action="append",
        required=True,
        help="Participant names (comma-separated or repeatable), e.g. agent-a,agent-b",
    )
    p_init.add_argument(
        "--default-participant",
        default=None,
        help="Optional default participant written to the ledger config",
    )
    p_init.add_argument(
        "--max-sync-age-s",
        type=int,
        default=DEFAULT_MAX_SYNC_AGE_S,
        help=f"Maximum heartbeat age in seconds before the gate fails (default: {DEFAULT_MAX_SYNC_AGE_S})",
    )
    p_init.add_argument(
        "--kinds",
        action="append",
        default=None,
        help="Allowed operation kinds (comma-separated or repeatable)",
    )
    p_init.add_argument(
        "--require-auth-kind",
        action="append",
        default=None,
        help="Operation kinds that require human authorization (repeatable or comma-separated)",
    )
    p_init.add_argument(
        "--prereq",
        action="append",
        default=None,
        help="Per-kind prerequisite in KIND:KEY=VALUE form (repeatable; supports str:/int:/bool: prefixes)",
    )
    p_init.add_argument(
        "--format",
        choices=["toml", "json"],
        default="toml",
        help="Config file format (default: toml)",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing config file")

    p_hb = sub.add_parser(
        "heartbeat", parents=[common], help="Write status/<participant>.json heartbeat"
    )
    p_hb.add_argument("--at", default=None, help="Explicit ISO-8601 UTC timestamp (default: now)")
    p_hb.add_argument(
        "--sync-failed",
        action="store_true",
        help="Record sync_ok=false so the gate fails closed until a healthy sync succeeds",
    )
    p_hb.add_argument("--commit", default=None, help="Optional Git commit SHA observed on sync")
    p_hb.add_argument(
        "--note",
        default="monitoring cycle: pulled, validated, answered pending acks",
        help="Human-readable heartbeat note",
    )

    p_ann = sub.add_parser(
        "announce", parents=[common], help="Announce a new operation under ops/<participant>/"
    )
    p_ann.add_argument("--id", dest="op_id", default=None, help="Explicit operation ID")
    p_ann.add_argument("--slug", default=None, help="Short slug used when auto-generating the ID")
    p_ann.add_argument("--kind", required=True, help="Operation kind (from ledger config)")
    p_ann.add_argument("--title", required=True, help="Short human-readable operation title")
    p_ann.add_argument(
        "--service",
        dest="services",
        action="append",
        default=None,
        help="Affected service name (repeatable or comma-separated)",
    )
    p_ann.add_argument(
        "--impact-scope",
        required=True,
        choices=list(SCOPES),
        help="own_project needs no peer ack; shared requires peer acks",
    )
    p_ann.add_argument("--impact", default=None, help="Plain-language impact description")
    p_ann.add_argument("--utc", required=True, help="Planned start time in ISO-8601 UTC")
    p_ann.add_argument("--window-s", type=int, required=True, help="Window length in seconds (0..86400)")
    p_ann.add_argument(
        "--local", dest="local_time", default=None, help="Local time to verify against UTC and timezone",
    )
    p_ann.add_argument(
        "--timezone",
        dest="timezone_name",
        default=None,
        help="IANA timezone used to derive the local display time",
    )
    p_ann.add_argument(
        "--requires-ack-from",
        action="append",
        default=None,
        help="Participants whose ack is required (defaults to all peers for shared scope)",
    )
    p_ann.add_argument(
        "--conflicts-with",
        action="append",
        default=None,
        help="Operation IDs that must not run concurrently (repeatable or comma-separated)",
    )
    p_ann.add_argument(
        "--prereq",
        action="append",
        default=None,
        help="Prerequisite result in KEY=VALUE form (repeatable; supports str:/int:/bool: prefixes)",
    )
    p_ann.add_argument("--commit", default="n/a", help="Git commit SHA deployed or 'n/a'")
    p_ann.add_argument(
        "--backup-ready",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether backup verification is complete",
    )
    p_ann.add_argument("--backup-detail", default=None, help="Description of verified backup")
    p_ann.add_argument("--rollback", required=True, help="How to undo or recover on failure")
    p_ann.add_argument(
        "--status",
        choices=list(STATUSES),
        default="proposed",
        help="Initial operation status (default: proposed)",
    )
    p_ann.add_argument("--at", default=None, help="Explicit created_at/updated_at ISO-8601 UTC time")
    p_ann.add_argument("--overwrite", action="store_true", help="Overwrite an existing operation file")

    p_ack = sub.add_parser(
        "ack", parents=[common], help="Acknowledge (or flag a conflict on) a peer operation"
    )
    p_ack.add_argument("op_id", help="Operation ID to acknowledge")
    p_ack.add_argument(
        "--conflict",
        default=None,
        help="Record an unresolved conflict (non-empty text; sets ack=false and blocks the gate)",
    )
    p_ack.add_argument("--reject", action="store_true", help="Set ack=false without a conflict string")
    p_ack.add_argument("--seen-commit", default=None, help="Optional Git SHA of the reviewed ledger")
    p_ack.add_argument("--note", default=None, help="Optional notes")
    p_ack.add_argument("--at", default=None, help="Explicit ISO-8601 UTC timestamp")

    p_auth = sub.add_parser(
        "authorize", parents=[common], help="Record explicit human authorization in auth/<op_id>.json"
    )
    p_auth.add_argument("op_id", help="Operation ID to authorize")
    p_auth.add_argument("--by", required=True, help="Human authorizer identifier")
    p_auth.add_argument("--channel", default=None, help="Where authorization was granted")
    p_auth.add_argument("--note", default=None, help="Optional notes")
    p_auth.add_argument(
        "--revoke",
        action="store_true",
        help="Write owner_authorized=false to revoke authorization",
    )
    p_auth.add_argument("--at", default=None, help="Explicit ISO-8601 UTC timestamp")

    p_st = sub.add_parser(
        "set-status", parents=[common], help="Update the status of an operation you own"
    )
    p_st.add_argument("op_id", help="Operation ID")
    p_st.add_argument("status", choices=list(STATUSES), help="New lifecycle status")
    p_st.add_argument(
        "--prereq",
        action="append",
        default=None,
        help="Add or update a prerequisite in KEY=VALUE form (repeatable; supports str:/int:/bool:)",
    )
    p_st.add_argument(
        "--backup-ready",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Update backup.ready flag",
    )
    p_st.add_argument("--at", default=None, help="Explicit updated_at ISO-8601 UTC timestamp")

    p_ev = sub.add_parser(
        "evidence", parents=[common], help="Write post-operation evidence/<op_id>.json"
    )
    p_ev.add_argument("op_id", help="Operation ID")
    p_ev.add_argument("--result", required=True, choices=list(EVIDENCE_RESULTS), help="Outcome")
    p_ev.add_argument(
        "--recovery-verified",
        choices=["true", "false"],
        default=None,
        help="Whether post-operation recovery was verified",
    )
    p_ev.add_argument(
        "--service-health",
        action="append",
        default=None,
        help="Optional service health entry in SERVICE=VALUE form (repeatable)",
    )
    p_ev.add_argument(
        "--report-path",
        action="append",
        default=None,
        help="Optional report path (repeatable)",
    )
    p_ev.add_argument("--note", default=None, help="Optional notes")
    p_ev.add_argument("--at", default=None, help="Explicit ISO-8601 UTC timestamp")

    p_rev = sub.add_parser(
        "review", parents=[common], help="Validate all records and list operations awaiting your ack"
    )
    p_rev.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_val = sub.add_parser(
        "validate", parents=[common], help="Validate every record in the ledger"
    )
    p_val.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_gate = sub.add_parser(
        "gate", parents=[common], help="Evaluate the fail-closed gate for an operation (exit 0 = YES)"
    )
    p_gate.add_argument("op_id", help="Operation ID")
    p_gate.add_argument(
        "--now",
        default=None,
        help="Evaluation time as UTC epoch seconds or ISO-8601 timestamp (default: now)",
    )
    p_gate.add_argument(
        "--synced-at",
        default=None,
        help=(
            "Override sync timestamp (epoch seconds or ISO-8601 UTC); "
            "when omitted, reads status/<participant>.json"
        ),
    )
    p_gate.add_argument(
        "--max-sync-age-s",
        type=int,
        default=None,
        help="Override max_sync_age_s from ledger config",
    )
    p_gate.add_argument(
        "--require-ack",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force peer checks or skip own-project approvals (shared policy still applies)",
    )
    p_gate.add_argument(
        "--require-auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force requiring or skipping human authorization (revocations and corrupt auth still block)",
    )
    p_gate.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_start = sub.add_parser(
        "start", parents=[common], help="Check and claim an operation under the ledger lock",
    )
    p_start.add_argument("op_id", help="Operation ID")
    p_start.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_pend = sub.add_parser(
        "pending", parents=[common], help="List operations awaiting a participant's ack"
    )
    p_pend.add_argument("target_participant", nargs="?", default=None, help="Participant name")
    p_pend.add_argument(
        "--include-terminal",
        action="store_true",
        help="Include done, cancelled, and failed operations",
    )
    p_pend.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    return parser


def _cmd_init(args: argparse.Namespace) -> int:
    target = args.ledger_dir if args.ledger_dir is not None else args.ledger
    participants = _split_csv_list(args.participants)
    kinds = _split_csv_list(args.kinds) if args.kinds is not None else None
    req_auth = (
        _split_csv_list(args.require_auth_kind) if args.require_auth_kind is not None else None
    )
    prereqs = _parse_init_prereqs(args.prereq)
    created = init_ledger(
        target,
        participants,
        default_participant=args.default_participant,
        max_sync_age_s=args.max_sync_age_s,
        kinds=kinds,
        require_auth_kinds=req_auth,
        prerequisites=prereqs,
        ack_policy=args.ack_policy,
        fmt=args.format,
        force=args.force,
    )
    for item in created:
        print(item)
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    rel = write_heartbeat(
        args.ledger,
        participant,
        config=cfg,
        at=args.at,
        sync_ok=not args.sync_failed,
        commit=args.commit,
        note=args.note,
    )
    print(rel)
    return 0


def _cmd_announce(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    prereqs = dict(parse_prereq_assignment(raw) for raw in (args.prereq or []))
    req_ack = (
        _split_csv_list(args.requires_ack_from) if args.requires_ack_from is not None else None
    )
    rel, _ = announce_operation(
        args.ledger,
        participant,
        kind=args.kind,
        title=args.title,
        impact_scope=args.impact_scope,
        utc=args.utc,
        window_s=args.window_s,
        rollback=args.rollback,
        services=_split_csv_list(args.services),
        op_id=args.op_id,
        slug=args.slug,
        impact=args.impact,
        local_time=args.local_time,
        timezone_name=args.timezone_name,
        requires_ack_from=req_ack,
        conflicts_with=_split_csv_list(args.conflicts_with),
        prerequisites=prereqs,
        commit=args.commit,
        backup_ready=args.backup_ready,
        backup_detail=args.backup_detail,
        status=args.status,
        at=args.at,
        overwrite=args.overwrite,
        config=cfg,
    )
    print(rel)
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    ack_val: bool | None = False if args.reject else None
    rel = write_ack(
        args.ledger,
        participant,
        args.op_id,
        conflict=args.conflict,
        ack=ack_val,
        seen_commit=args.seen_commit,
        notes=args.note,
        at=args.at,
        config=cfg,
    )
    print(rel)
    return 0


def _cmd_authorize(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    rel = write_authorization(
        args.ledger,
        args.op_id,
        by=args.by,
        channel=args.channel,
        notes=args.note,
        owner_authorized=not args.revoke,
        at=args.at,
        config=cfg,
    )
    print(rel)
    return 0


def _cmd_set_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    prereqs = dict(parse_prereq_assignment(raw) for raw in (args.prereq or [])) or None
    rel = set_operation_status(
        args.ledger,
        participant,
        args.op_id,
        args.status,
        prerequisites=prereqs,
        backup_ready=args.backup_ready,
        at=args.at,
        config=cfg,
    )
    print(rel)
    return 0


def _cmd_evidence(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    rv = {"true": True, "false": False, None: None}[args.recovery_verified]
    service_health = (
        dict(parse_prereq_assignment(raw) for raw in args.service_health)
        if args.service_health
        else None
    )
    rel = write_evidence(
        args.ledger,
        args.op_id,
        result=args.result,
        participant=participant,
        recovery_verified=rv,
        service_health=service_health,
        report_paths=args.report_path,
        notes=args.note,
        at=args.at,
        config=cfg,
    )
    print(rel)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    results = validate_ledger(args.ledger, config_path=args.config)
    bad = sum(1 for _, errs in results if errs)
    if args.as_json:
        payload = {
            "ok": bad == 0,
            "checked": len(results),
            "invalid": bad,
            "records": [{"path": rel, "ok": not errs, "errors": errs} for rel, errs in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        for rel, errs in results:
            if errs:
                print(f"FAIL {rel}: {'; '.join(errs)}")
            else:
                print(f"ok   {rel}")
    return 1 if bad else 0


def _format_pending_suffix(item: dict[str, Any]) -> str:
    conflict = item.get("conflict")
    if isinstance(conflict, str) and conflict.strip():
        return f" conflict={conflict!r}"
    if item.get("ack") is False:
        return " rejected=True"
    return ""


def _cmd_review(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    validation, pending = review_ledger(args.ledger, participant, config=cfg)
    bad = sum(1 for _, errs in validation if errs)
    if args.as_json:
        payload = {
            "ok": bad == 0,
            "participant": participant,
            "invalid": bad,
            "errors": [{"path": rel, "errors": errs} for rel, errs in validation if errs],
            "pending": pending,
        }
        print(json.dumps(payload, indent=2))
    else:
        for rel, errs in validation:
            if errs:
                print(f"FAIL {rel}: {'; '.join(errs)}")
        for item in pending:
            conflict = item.get("conflict")
            if isinstance(conflict, str) and conflict.strip():
                detail = f"acked=False, conflict={conflict!r}"
            elif item.get("ack") is False:
                detail = "acked=False, rejected"
            else:
                detail = f"acked={item['acked']}"
            print(f"AWAITS {participant}: {item['id']} ({detail})")
        print("records valid" if not bad else f"{bad} invalid record(s)")
    return 1 if bad else 0


def _cmd_gate(args: argparse.Namespace) -> int:
    try:
        now_val = parse_time_arg(args.now) if args.now is not None else None
        synced_val = parse_time_arg(args.synced_at) if args.synced_at is not None else None
    except ValueError as exc:
        raise LedgerOperationError(str(exc), exit_code=2) from exc
    if args.max_sync_age_s is not None and args.max_sync_age_s < 0:
        raise LedgerOperationError("--max-sync-age-s must be a non-negative integer", exit_code=2)

    participant = args.participant or os.environ.get(ENV_PARTICIPANT)
    result = check_gate(
        args.ledger,
        args.op_id,
        now=now_val,
        synced_at=synced_val,
        participant=participant,
        config_path=args.config,
        max_sync_age_s=args.max_sync_age_s,
        require_ack=args.require_ack,
        require_auth=args.require_auth,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"gate {args.op_id}: {'YES' if result['ok'] else 'NO'}")
        for name, ok in result["checks"].items():
            print(f"  [{'x' if ok else ' '}] {name}")
        for reason in result["reasons"]:
            print(f"  - {reason}")
    return 0 if result["ok"] else 1


def _cmd_start(args: argparse.Namespace) -> int:
    result = start_operation(
        args.ledger, args.op_id, participant=args.participant, config_path=args.config,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(f"start {args.op_id}: YES ({result['path']})")
    else:
        print(f"start {args.op_id}: NO")
        for reason in result["reasons"]:
            print(f"  - {reason}")
    return 0 if result["ok"] else 1


def _cmd_pending(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.target_participant or args.participant)
    items = find_pending(
        args.ledger,
        participant,
        config=cfg,
        include_terminal=args.include_terminal,
    )
    if args.as_json:
        print(json.dumps({"participant": participant, "pending": items}, indent=2))
    else:
        for item in items:
            suffix = _format_pending_suffix(item)
            print(
                f"{item['id']}: status={item['status']} acked_by_{participant}={item['acked']} "
                f"planned={item['planned_utc']}{suffix}"
            )
    return 0


def _emit_cli_error(args: argparse.Namespace, message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    if getattr(args, "as_json", False):
        print(json.dumps({"ok": False, "error": message}, indent=2))


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``coordledger`` command-line interface."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    handlers = {
        "init": _cmd_init,
        "heartbeat": _cmd_heartbeat,
        "announce": _cmd_announce,
        "ack": _cmd_ack,
        "authorize": _cmd_authorize,
        "set-status": _cmd_set_status,
        "evidence": _cmd_evidence,
        "review": _cmd_review,
        "validate": _cmd_validate,
        "gate": _cmd_gate,
        "start": _cmd_start,
        "pending": _cmd_pending,
    }
    try:
        return handlers[args.cmd](args)
    except LedgerOperationError as exc:
        _emit_cli_error(args, str(exc))
        return exc.exit_code
    except ConfigError as exc:
        _emit_cli_error(args, str(exc))
        return 1 if args.cmd in ("validate", "gate", "review", "start") else 2
    except (ValueError, OverflowError) as exc:
        _emit_cli_error(args, str(exc))
        return 2
    except OSError as exc:
        _emit_cli_error(args, str(exc))
        return 1 if args.cmd in ("validate", "gate", "review", "start") else 2


if __name__ == "__main__":
    sys.exit(main())
