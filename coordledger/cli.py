"""Command-line interface for coordledger.

Provides subcommands for initializing a ledger, recording heartbeats, announcing
operations, writing peer acknowledgments and human authorizations, updating status,
recording evidence, reviewing pending work, listing planned windows, validating all records, running the
fail-closed execution gate, and answering the hooks of coding agents.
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
from coordledger.gate import (
    check_gate,
    find_pending,
    list_windows,
    parse_time_arg,
    validate_ledger,
)
from coordledger.gitinfo import GitCheckError, head_commit
from coordledger.holder import DEFAULT_MAX_AGE_S, ENV_HOLDER_PID
from coordledger.hook import ENV_OPERATION, claude_code, decide
from coordledger.ops import (
    ENV_PARTICIPANT,
    LedgerOperationError,
    announce_operation,
    find_stale,
    init_ledger,
    parse_prereq_assignment,
    release_stale,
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
    p_init.add_argument(
        "--claim-push",
        action="store_true",
        help="Make every 'start' commit and push its claim; a failed push means NO",
    )
    p_init.add_argument(
        "--claim-remote", default="origin", help="Git remote that claims are pushed to (default origin)"
    )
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
    p_hb.add_argument(
        "--commit",
        default=None,
        help="Git commit SHA observed on sync (default: the ledger's HEAD when it is a Git clone)",
    )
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
    p_start.add_argument(
        "--push",
        action="store_true",
        help="Commit and push the claim to the ledger's claim_remote; a failed push means NO "
        "(always on when the ledger sets claim_push = true)",
    )
    p_start.add_argument(
        "--holder-pid",
        type=int,
        default=None,
        help=f"Process that holds the claim, such as the agent (default: ${ENV_HOLDER_PID}, else none)",
    )
    p_start.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    max_age_help = (
        "Seconds without a heartbeat or status change after which a claim held on another host, or "
        f"recorded without holder details, counts as stale (default: {DEFAULT_MAX_AGE_S})"
    )
    p_stale = sub.add_parser(
        "stale",
        parents=[common],
        help="List active claims and say whether their holder is gone (reads only)",
    )
    p_stale.add_argument("--max-age-s", type=int, default=DEFAULT_MAX_AGE_S, help=max_age_help)
    p_stale.add_argument(
        "--all", dest="show_all", action="store_true", help="Also list claims whose holder is there",
    )
    p_stale.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_rel = sub.add_parser(
        "release-stale",
        parents=[common],
        help="Cancel your active claim whose holder is provably gone, and record why",
    )
    p_rel.add_argument("op_id", help="Operation ID")
    p_rel.add_argument("--by", required=True, help="Who releases the claim (person or agent)")
    p_rel.add_argument(
        "--claim-id", default=None, help="Release only while the claim still has this claim id (from stale)",
    )
    p_rel.add_argument("--note", default=None, help="Why, in your words (recorded in the evidence)")
    p_rel.add_argument("--max-age-s", type=int, default=DEFAULT_MAX_AGE_S, help=max_age_help)
    p_rel.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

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

    p_win = sub.add_parser(
        "windows",
        parents=[common],
        help="List planned windows by start time and mark the ones that overlap (reads only)",
    )
    p_win.add_argument(
        "--from", dest="range_from", default=None,
        help="Only windows that end at or after this time (epoch seconds or ISO-8601 UTC)",
    )
    p_win.add_argument(
        "--to", dest="range_to", default=None,
        help="Only windows that start at or before this time (epoch seconds or ISO-8601 UTC)",
    )
    p_win.add_argument(
        "--now", default=None,
        help="Time that decides which active operations run past their window (default: now)",
    )
    p_win.add_argument(
        "--include-terminal",
        action="store_true",
        help="Also list done, cancelled, failed and postponed operations (they never overlap)",
    )
    p_win.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    p_hook = sub.add_parser(
        "hook", help="Say whether a guarded shell command may run, for hooks of coding agents"
    )
    hooks = p_hook.add_subparsers(dest="hook_cmd", required=True)
    hooks.add_parser(
        "claude-code",
        parents=[common],
        help="Answer a PreToolUse event of Claude Code from standard input",
    )
    p_check = hooks.add_parser(
        "check",
        parents=[common],
        help="Answer for one command (exit 0 = allowed, 1 = refused)",
        description="Answer for one command. A guarded command names its started operation with a "
        f"leading {ENV_OPERATION}=<operation id>.",
    )
    p_check.add_argument(
        "--command", dest="shell_command", required=True, help="The shell command, as one argument"
    )
    p_check.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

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
        claim_push=args.claim_push,
        claim_remote=args.claim_remote,
        fmt=args.format,
        force=args.force,
    )
    for item in created:
        print(item)
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.participant)
    commit = args.commit
    if commit is None:
        try:
            commit = head_commit(args.ledger)
        except GitCheckError as exc:
            # A failed sync must stay reportable, and the gate refuses it with or without a commit.
            if not args.sync_failed:
                raise LedgerOperationError(
                    f"Git could not read the ledger's clone: {exc}; the gate would refuse it too, "
                    "so fix that first, or report the failed sync with --sync-failed"
                ) from exc
    rel = write_heartbeat(
        args.ledger,
        participant,
        config=cfg,
        at=args.at,
        sync_ok=not args.sync_failed,
        commit=commit,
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
    _warn_about_overlaps(args.ledger, rel, cfg)
    return 0


def _warn_about_overlaps(ledger: str, rel: str, cfg: Any) -> None:
    """Name the operations whose windows clash with a new one; a warning, never a refusal."""
    op_id = rel.rsplit("/", 1)[-1].removesuffix(".json")
    try:
        windows, invalid = list_windows(ledger, config=cfg)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"warning: could not compare windows: {exc}", file=sys.stderr)
        return
    if invalid:
        count = len(invalid)
        print(
            f"warning: {count} invalid operation record{'s' if count != 1 else ''} "
            f"{'were' if count != 1 else 'was'} not compared; run validate",
            file=sys.stderr,
        )
    by_id = {w["id"]: w for w in windows}
    for other_id in by_id.get(op_id, {}).get("overlaps", []):
        other = by_id[other_id]
        print(
            f"warning: the window overlaps {other_id} (owner {other['owner']}, "
            f"{other['impact_scope']}, {other['status']}, {other['start']} to {other['end']}); "
            "the gate will not run the two at the same time",
            file=sys.stderr,
        )
    for other_id in by_id.get(op_id, {}).get("conflicts", []):
        other = by_id[other_id]
        print(
            f"warning: declared conflict with {other_id} (owner {other['owner']}, "
            f"{other['status']}, {other['start']} to {other['end']}); "
            "the gate will not start one while the other is active",
            file=sys.stderr,
        )
    for other_id in by_id.get(op_id, {}).get("unknown_conflicts", []):
        print(
            f"warning: conflicts_with names {other_id}, which is not in the ledger",
            file=sys.stderr,
        )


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
            print(f"AWAITS {participant}: {item['id']} ({detail}){_holder_text(item.get('holder'))}")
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
        now_overridden=args.now is not None,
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
        for waiver in result.get("waivers", []):
            print(f"  ! {waiver}")
        for warning in result.get("warnings", []):
            print(f"  warning: {warning}")
        for note in result.get("same_owner_active", []):
            print(
                f"  note: same owner also has {note['id']} active ({note['status']}); "
                f"planned {note['planned_utc']} +{note['window_s']}s"
            )
    return 0 if result["ok"] else 1


def _cmd_start(args: argparse.Namespace) -> int:
    if args.holder_pid is not None and args.holder_pid < 1:
        raise LedgerOperationError("--holder-pid must be a positive process id", exit_code=2)
    result = start_operation(
        args.ledger, args.op_id, participant=args.participant, config_path=args.config,
        push=args.push, holder_pid=args.holder_pid,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        claim = result.get("claim")
        pushed = f", pushed to {claim['remote']}/{claim['branch']}" if claim else ""
        print(f"start {args.op_id}: YES ({result['path']}{pushed})")
    else:
        print(f"start {args.op_id}: NO")
        for reason in result["reasons"]:
            print(f"  - {reason}")
    return 0 if result["ok"] else 1


def _holder_text(holder: Any) -> str:
    if not isinstance(holder, dict):
        return ""
    return f" holder={holder.get('host')}:{holder.get('pid')} claim={holder.get('claim_id')}"


def _cmd_stale(args: argparse.Namespace) -> int:
    items = find_stale(args.ledger, config_path=args.config, max_age_s=args.max_age_s)
    if args.as_json:
        print(json.dumps({"claims": items}, indent=2))
        return 0
    shown = [item for item in items if args.show_all or item["verdict"] in ("stale", "unknown")]
    for item in shown:
        print(
            f"{item['verdict'].upper()} {item['id']} owner={item['owner']}"
            f"{_holder_text(item.get('holder'))}: {item['reason']}"
        )
    if not shown:
        print("no stale or undecided claims" if items else "no active claims")
    return 0


def _cmd_release_stale(args: argparse.Namespace) -> int:
    result = release_stale(
        args.ledger, args.op_id, by=args.by, participant=args.participant, claim_id=args.claim_id,
        note=args.note, config_path=args.config, max_age_s=args.max_age_s,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"released {args.op_id}: {result['reason']} ({', '.join(result['paths'])})")
    return 0


def _cmd_pending(args: argparse.Namespace) -> int:
    cfg = load_config(args.ledger, config_path=args.config)
    participant = resolve_participant(cfg, args.target_participant or args.participant)
    items = find_pending(
        args.ledger,
        participant,
        config=cfg,
        include_terminal=args.include_terminal,
    )
    errors = [
        {"path": path, "errors": problems}
        for path, problems in validate_ledger(args.ledger, config=cfg)
        if problems and (path == "ack" or path.startswith("ack/"))
    ]
    if args.as_json:
        payload = {"participant": participant, "pending": items}
        if errors:
            payload["errors"] = errors
        print(json.dumps(payload, indent=2))
    else:
        for entry in errors:
            print(f"FAIL {entry['path']}: {'; '.join(entry['errors'])}")
        for item in items:
            suffix = _format_pending_suffix(item)
            print(
                f"{item['id']}: status={item['status']} acked_by_{participant}={item['acked']} "
                f"planned={item['planned_utc']}{suffix}{_holder_text(item.get('holder'))}"
            )
    return 1 if errors else 0


def _cmd_windows(args: argparse.Namespace) -> int:
    try:
        now_val = parse_time_arg(args.now) if args.now is not None else None
        start = parse_time_arg(args.range_from) if args.range_from is not None else None
        end = parse_time_arg(args.range_to) if args.range_to is not None else None
    except ValueError as exc:
        raise LedgerOperationError(str(exc), exit_code=2) from exc
    if start is not None and end is not None and end < start:
        raise LedgerOperationError("--to is earlier than --from", exit_code=2)
    cfg = load_config(args.ledger, config_path=args.config)
    windows, invalid = list_windows(
        args.ledger,
        config=cfg,
        now=now_val,
        start=start,
        end=end,
        include_terminal=args.include_terminal,
    )
    if args.as_json:
        payload: dict[str, Any] = {
            "windows": windows,
            "overlapping": sum(1 for w in windows if w["overlaps"]),
            "conflicting": sum(1 for w in windows if w["conflicts"] or w["unknown_conflicts"]),
        }
        if invalid:
            payload["errors"] = [{"path": rel, "errors": errs} for rel, errs in invalid]
        print(json.dumps(payload, indent=2))
    else:
        for rel, errs in invalid:
            print(f"FAIL {rel}: {'; '.join(errs)}")
        for w in windows:
            late = " (running past its window)" if w["overrunning"] else ""
            line = (
                f"{w['start']}  {w['end']}  {w['impact_scope']:<11}  {w['status']:<12}  "
                f"{w['owner']}  {w['kind']}  {w['id']}{late}"
            )
            if w["overlaps"]:
                line += f"  OVERLAPS {', '.join(w['overlaps'])}"
            named = w["conflicts"] + [f"{other} (unknown)" for other in w["unknown_conflicts"]]
            if named:
                line += f"  CONFLICTS {', '.join(named)}"
            print(line)
        if not windows:
            print("no planned windows")
    return 1 if invalid else 0


def _cmd_hook(args: argparse.Namespace) -> int:
    if args.hook_cmd == "check":
        decision = decide(
            args.ledger, args.shell_command, participant=args.participant, config_path=args.config
        )
        print(json.dumps(decision.to_dict(), indent=2) if args.as_json else decision.explain())
        return 0 if decision.allow else 1
    # Claude Code blocks a call on exit code 2 and goes on after any other failure.
    try:
        answer = claude_code(
            args.ledger,
            sys.stdin.buffer.read(),
            participant=args.participant,
            config_path=args.config,
        )
        if answer is not None:
            if sys.stdout is None:  # print() would say nothing, and nobody would see the refusal
                raise OSError("standard output is closed")
            print(answer, flush=True)
    except Exception as exc:
        print(f"coordledger hook claude-code: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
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
        "stale": _cmd_stale,
        "release-stale": _cmd_release_stale,
        "pending": _cmd_pending,
        "windows": _cmd_windows,
        "hook": _cmd_hook,
    }
    try:
        return handlers[args.cmd](args)
    except LedgerOperationError as exc:
        _emit_cli_error(args, str(exc))
        return exc.exit_code
    except ConfigError as exc:
        _emit_cli_error(args, str(exc))
        return 1 if args.cmd in ("validate", "gate", "review", "start", "release-stale") else 2
    except (ValueError, OverflowError) as exc:
        _emit_cli_error(args, str(exc))
        return 2
    except OSError as exc:
        _emit_cli_error(args, str(exc))
        return 1 if args.cmd in ("validate", "gate", "review", "start") else 2


if __name__ == "__main__":
    sys.exit(main())
