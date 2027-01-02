"""Ledger validation, heartbeat-backed freshness lookup, gate evaluation, and pending queries.

This module bridges a ledger directory on disk to the pure rules in :mod:`coordledger.check`.
When ``synced_at`` is omitted during gate evaluation, freshness and sync health are loaded from
``status/<participant>.json`` (failing closed if the heartbeat is missing, malformed, stale, or
reports ``sync_ok: false``).
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

from coordledger.check import (
    ACTIVE_STATUSES,
    PARTICIPANT_RE,
    LedgerConfig,
    _approval_plan_error,
    _extract_conflicts_with,
    _is_overrunning,
    _planned_window,
    _required_ackers,
    _shared_pair_conflict,
    evaluate_gate,
    load_config,
    load_json,
    parse_timestamp,
    plan_digest,
    valid_operation_id,
    validate_ack,
    validate_auth,
    validate_evidence,
    validate_heartbeat,
    validate_operation,
)
from coordledger.gitinfo import GitCheckError, commit_in_history

TERMINAL_STATUSES = frozenset({"done", "cancelled", "failed"})
_IGNORED_MARKER_FILES = frozenset({".gitkeep"})
# Errors about files that cannot be operation records at all. The gate reports these as warnings
# instead of refusing every operation; ``validate`` still fails on them.
_STRAY_OP_ERRORS = frozenset({"unexpected file directly under ops/", "unexpected non-JSON file"})


def _is_stray_op_error(errors: list[str]) -> bool:
    return bool(errors) and all(
        err in _STRAY_OP_ERRORS or err.startswith("unexpected subdirectory inside ops/")
        for err in errors
    )


def parse_time_arg(raw: str) -> float:
    """Parse a CLI time value given as either UTC epoch seconds or an ISO-8601 timestamp."""
    text = raw.strip()
    if not text:
        raise ValueError("time value must not be empty")
    ts = parse_timestamp(text)
    if ts is not None:
        return ts
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(
            f"invalid time {raw!r}: expected UTC epoch seconds or ISO-8601 timestamp with timezone"
        ) from exc
    if not math.isfinite(value):
        raise ValueError(f"invalid non-finite epoch time: {raw!r}")
    return value


def _ensure_within_root(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def _check_ledger_path(root: Path, target: Path) -> str | None:
    """Return an error string if ``target`` traverses a symlink inside ``root`` or escapes ``root``."""
    try:
        rel = target.relative_to(root)
    except ValueError:
        return "path escapes ledger root"

    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return f"symlink not allowed inside ledger: {cur.relative_to(root).as_posix()}"
        except OSError as exc:
            return f"unreadable path {cur.relative_to(root).as_posix()}: {exc}"

    if not _ensure_within_root(root, target):
        return f"resolved path escapes ledger root: {rel.as_posix()}"
    return None


def _scan_dir(path: Path) -> tuple[list[os.DirEntry[str]], str | None]:
    """List directory entries sorted by name, returning an error string on ``OSError``."""
    try:
        with os.scandir(path) as it:
            entries = sorted(list(it), key=lambda e: e.name)
    except OSError as exc:
        return [], f"unreadable directory: {exc}"
    return entries, None


def load_sync_from_heartbeat(
    ledger_root: str | Path,
    participant: str,
    config: LedgerConfig,
) -> dict[str, Any]:
    """Read sync health and fetch timestamp from ``status/<participant>.json``.

    Returns ``{"ok": True, "fetched_at": float, "participant": str, "source": str}`` on success
    (plus ``commit`` when the heartbeat records one), or ``{"ok": False, "reason": str,
    "source": str}`` on any missing, invalid, symlinked, or failed heartbeat. A heartbeat that
    reports ``sync_ok: false`` also sets ``sync_failed: True``.

    When the heartbeat records a ``commit`` and the ledger is inside a Git work tree, that commit
    must be ``HEAD`` or one of its ancestors. A clone that was reset behind the commit it
    reported, or never had it, fails closed. Outside Git, or without Git installed, the commit is
    not checked.
    """
    root = Path(ledger_root)
    if not isinstance(participant, str) or not PARTICIPANT_RE.fullmatch(participant):
        return {"ok": False, "reason": f"invalid participant for heartbeat lookup: {participant!r}"}
    if participant not in config.participants:
        return {
            "ok": False,
            "reason": f"heartbeat participant {participant!r} is not in configured participants",
        }

    rel = f"status/{participant}.json"
    path = root / "status" / f"{participant}.json"
    path_err = _check_ledger_path(root, path)
    if path_err is not None:
        return {"ok": False, "reason": f"heartbeat invalid ({rel}): {path_err}", "source": rel}

    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
    except OSError as exc:
        return {"ok": False, "reason": f"heartbeat unreadable ({rel}): {exc}", "source": rel}

    if not exists:
        return {"ok": False, "reason": f"heartbeat missing: {rel}", "source": rel}
    if not is_file:
        return {"ok": False, "reason": f"heartbeat unreadable ({rel}): not a regular file", "source": rel}

    try:
        hb = load_json(path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return {"ok": False, "reason": f"heartbeat unreadable ({rel}): {exc}", "source": rel}

    errs = validate_heartbeat(hb, config=config)
    if errs:
        return {
            "ok": False,
            "reason": f"heartbeat invalid ({rel}): {'; '.join(errs)}",
            "source": rel,
        }

    if hb.get("participant") != participant:
        return {
            "ok": False,
            "reason": f"heartbeat participant mismatch in {rel}: found {hb.get('participant')!r}",
            "source": rel,
        }

    if hb.get("sync_ok") is not True:
        note = hb.get("note")
        detail = f" ({note})" if isinstance(note, str) and note.strip() else ""
        state = "reports sync_ok=false" if hb.get("sync_ok") is False else "does not record sync_ok=true"
        return {
            "ok": False,
            "reason": f"heartbeat {rel} {state}{detail}",
            "source": rel,
            "sync_failed": hb.get("sync_ok") is False,
        }

    fetched_at = parse_timestamp(hb.get("at"))
    if fetched_at is None:
        return {
            "ok": False,
            "reason": f"heartbeat {rel} has invalid 'at' timestamp",
            "source": rel,
        }

    commit = hb.get("commit")
    if isinstance(commit, str):
        try:
            in_history = commit_in_history(root, commit)
        except GitCheckError as exc:
            return {
                "ok": False,
                "reason": (
                    f"heartbeat {rel} records commit {commit}, but Git could not check it "
                    f"against this clone's history: {exc}"
                ),
                "source": rel,
            }
        if in_history is False:
            return {
                "ok": False,
                "reason": (
                    f"heartbeat {rel} records commit {commit}, which is not in this clone's "
                    "history; sync and write the heartbeat again"
                ),
                "source": rel,
            }

    result: dict[str, Any] = {
        "ok": True,
        "fetched_at": fetched_at,
        "participant": participant,
        "source": rel,
    }
    if isinstance(commit, str):
        result["commit"] = commit
    return result


def load_operation(
    ledger_root: str | Path,
    op_id: str,
    config: LedgerConfig,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load a single operation by ID from ``ops/<owner>/<op_id>.json``.

    Returns ``(operation_dict, None)`` when found uniquely and readable, ``(None, None)`` when
    not found, or ``(None, error_message)`` if the ID is invalid, symlinked, duplicated across
    directories, unreadable, or mismatched with its file path.
    """
    if not isinstance(op_id, str) or not valid_operation_id(op_id):
        return None, f"invalid operation id {op_id!r}"

    root = Path(ledger_root)
    ops_dir = root / "ops"
    ops_err = _check_ledger_path(root, ops_dir)
    if ops_err is not None:
        return None, ops_err

    try:
        ops_exists = ops_dir.exists()
    except OSError as exc:
        return None, f"unreadable ops directory: {exc}"
    if not ops_exists:
        return None, None
    if not ops_dir.is_dir():
        return None, "ops is not a directory"

    entries, scan_err = _scan_dir(ops_dir)
    if scan_err is not None:
        return None, f"ops: {scan_err}"

    matches: list[tuple[str, Path]] = []
    for entry in entries:
        if entry.is_symlink():
            return None, f"ops/{entry.name}: symlink not allowed inside ledger"
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            return None, f"ops/{entry.name}: unreadable ({exc})"
        if not is_dir:
            continue

        candidate = Path(entry.path) / f"{op_id}.json"
        cand_err = _check_ledger_path(root, candidate)
        if cand_err is not None:
            return None, cand_err
        try:
            exists = candidate.exists()
            is_file = candidate.is_file() if exists else False
        except OSError as exc:
            return None, f"unreadable operation directory ops/{entry.name}: {exc}"
        if exists and not is_file:
            return None, f"operation ops/{entry.name}/{op_id}.json is not a regular file"
        if is_file:
            matches.append((entry.name, candidate))

    if not matches:
        return None, None
    if len(matches) > 1:
        rels = ", ".join(f"ops/{owner}/{op_id}.json" for owner, _ in matches)
        return None, f"duplicate operation id {op_id!r} in multiple directories: {rels}"

    dir_owner, path = matches[0]
    if dir_owner not in config.participants:
        return None, f"operation directory owner {dir_owner!r} is not in configured participants"

    try:
        obj = load_json(path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return None, f"unreadable operation ops/{dir_owner}/{op_id}.json: {exc}"

    if not isinstance(obj, dict):
        return None, f"operation ops/{dir_owner}/{op_id}.json is not a JSON object"
    if obj.get("owner") != dir_owner:
        return (
            None,
            f"operation owner mismatch in ops/{dir_owner}/{op_id}.json: owner={obj.get('owner')!r}",
        )
    if obj.get("id") != op_id:
        return (
            None,
            f"operation id mismatch in ops/{dir_owner}/{op_id}.json: id={obj.get('id')!r}",
        )

    return obj, None


def _is_other_op_ack_filename(name: str, op_id: str) -> bool:
    if not name.endswith(".json"):
        return False
    stem = name[:-5]
    parts = stem.split(".")
    if len(parts) != 2:
        return False
    file_op_id, file_acker = parts
    return (
        file_op_id != op_id
        and bool(valid_operation_id(file_op_id))
        and bool(PARTICIPANT_RE.fullmatch(file_acker))
    )


def load_acks(
    ledger_root: str | Path,
    op_id: str,
    config: LedgerConfig,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load all acknowledgment records targeting ``op_id``.

    Returns ``(acks, errors)``. Any symlink, unreadable, schema-invalid, or filename-mismatched
    ack file that could affect ``op_id`` is recorded in ``errors`` so the gate fails closed.
    """
    root = Path(ledger_root)
    ack_dir = root / "ack"
    acks: list[dict[str, Any]] = []
    errors: list[str] = []

    ack_dir_err = _check_ledger_path(root, ack_dir)
    if ack_dir_err is not None:
        return acks, [ack_dir_err]

    try:
        exists = ack_dir.exists()
    except OSError as exc:
        return acks, [f"ack: unreadable ({exc})"]
    if not exists:
        return acks, errors
    if not ack_dir.is_dir():
        return acks, ["ack: not a directory"]

    entries, scan_err = _scan_dir(ack_dir)
    if scan_err is not None:
        return acks, [f"ack: {scan_err}"]

    prefix = f"{op_id}."
    for entry in entries:
        rel = f"ack/{entry.name}"
        if entry.is_symlink():
            errors.append(f"{rel}: symlink not allowed inside ledger")
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            errors.append(f"{rel}: unreadable ({exc})")
            continue
        if is_dir:
            errors.append(f"{rel}: unexpected subdirectory inside ack/")
            continue
        if entry.name in _IGNORED_MARKER_FILES or not entry.name.endswith(".json"):
            continue

        path = Path(entry.path)
        path_err = _check_ledger_path(root, path)
        if path_err is not None:
            errors.append(f"{rel}: {path_err}")
            continue

        matches_filename = entry.name.startswith(prefix)
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            if matches_filename or not _is_other_op_ack_filename(entry.name, op_id):
                errors.append(f"{rel}: unreadable ({exc})")
            continue

        if not isinstance(obj, dict):
            if matches_filename or not _is_other_op_ack_filename(entry.name, op_id):
                errors.append(f"{rel}: not a JSON object")
            continue

        targets_op = matches_filename or obj.get("operation_id") == op_id
        if not targets_op:
            continue

        stem_parts = path.stem.split(".")
        if len(stem_parts) != 2:
            errors.append(f"{rel}: filename must be <operation-id>.<acker>.json")
            continue
        file_op_id, file_acker = stem_parts

        rec_errs = validate_ack(obj, config=config)
        if file_op_id != obj.get("operation_id"):
            rec_errs.append(f"filename operation_id {file_op_id!r} != {obj.get('operation_id')!r}")
        if file_acker != obj.get("acker"):
            rec_errs.append(f"filename acker {file_acker!r} != {obj.get('acker')!r}")

        if rec_errs:
            errors.append(f"{rel}: {'; '.join(rec_errs)}")
        else:
            acks.append(obj)

    return acks, errors


def _load_acks_by_op(ledger_root: Path, config: LedgerConfig) -> dict[str, list[dict[str, Any]]]:
    """Load and index all valid ack files in a single ``O(N_acks)`` pass keyed by ``operation_id``."""
    by_op: dict[str, list[dict[str, Any]]] = {}
    ack_dir = ledger_root / "ack"
    if _check_ledger_path(ledger_root, ack_dir) is not None or not ack_dir.is_dir():
        return by_op

    entries, scan_err = _scan_dir(ack_dir)
    if scan_err is not None:
        return by_op

    for entry in entries:
        if entry.is_symlink() or not entry.name.endswith(".json"):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        path = Path(entry.path)
        if _check_ledger_path(ledger_root, path) is not None:
            continue
        parts = path.stem.split(".")
        if len(parts) != 2:
            continue
        file_op_id, file_acker = parts
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if validate_ack(obj, config=config):
            continue
        if obj.get("operation_id") != file_op_id or obj.get("acker") != file_acker:
            continue
        by_op.setdefault(file_op_id, []).append(obj)

    return by_op


def load_auth(
    ledger_root: str | Path,
    op_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load ``auth/<op_id>.json`` if present.

    Returns ``(auth_dict, None)`` if present and valid JSON, ``(None, None)`` if absent, or
    ``(None, error)`` if symlinked, unreadable, or non-object.
    """
    root = Path(ledger_root)
    auth_dir = root / "auth"
    auth_dir_err = _check_ledger_path(root, auth_dir)
    if auth_dir_err is not None:
        return None, auth_dir_err

    try:
        dir_exists = auth_dir.exists()
    except OSError as exc:
        return None, f"auth unreadable: {exc}"
    if not dir_exists:
        return None, None
    if not auth_dir.is_dir():
        return None, "auth is not a directory"

    path = auth_dir / f"{op_id}.json"
    path_err = _check_ledger_path(root, path)
    if path_err is not None:
        return None, f"auth/{op_id}.json: {path_err}"

    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
    except OSError as exc:
        return None, f"auth/{op_id}.json unreadable: {exc}"
    if not exists:
        return None, None
    if not is_file:
        return None, f"auth/{op_id}.json is not a regular file"

    try:
        obj = load_json(path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return None, f"auth/{op_id}.json unreadable: {exc}"
    if not isinstance(obj, dict):
        return None, f"auth/{op_id}.json is not a JSON object"
    return obj, None


def _load_all_ops(
    ledger_root: Path,
) -> tuple[list[tuple[str, str, dict[str, Any]]], list[tuple[str, list[str]]]]:
    """Load all operation records under ``ops/<owner>/*.json``, returning ``(entries, errors)``."""
    entries: list[tuple[str, str, dict[str, Any]]] = []
    errors: list[tuple[str, list[str]]] = []
    ops_dir = ledger_root / "ops"

    ops_err = _check_ledger_path(ledger_root, ops_dir)
    if ops_err is not None:
        return entries, [("ops", [ops_err])]

    try:
        exists = ops_dir.exists()
    except OSError as exc:
        return entries, [("ops", [f"unreadable ({exc})"])]
    if not exists:
        return entries, errors
    if not ops_dir.is_dir():
        return entries, [("ops", ["not a directory"])]

    top_entries, scan_err = _scan_dir(ops_dir)
    if scan_err is not None:
        return entries, [("ops", [scan_err])]

    for owner_entry in top_entries:
        owner_rel = f"ops/{owner_entry.name}"
        if owner_entry.is_symlink():
            errors.append((owner_rel, ["symlink not allowed inside ledger"]))
            continue
        try:
            is_dir = owner_entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            errors.append((owner_rel, [f"unreadable ({exc})"]))
            continue
        if not is_dir:
            if owner_entry.name not in _IGNORED_MARKER_FILES:
                errors.append((owner_rel, ["unexpected file directly under ops/"]))
            continue

        child_entries, child_err = _scan_dir(Path(owner_entry.path))
        if child_err is not None:
            errors.append((owner_rel, [f"{child_err}"]))
            continue

        for child in child_entries:
            rel = f"{owner_rel}/{child.name}"
            if child.is_symlink():
                errors.append((rel, ["symlink not allowed inside ledger"]))
                continue
            try:
                child_is_dir = child.is_dir(follow_symlinks=False)
                child_is_file = child.is_file(follow_symlinks=False)
            except OSError as exc:
                errors.append((rel, [f"unreadable ({exc})"]))
                continue
            if child_is_dir:
                errors.append((rel, [f"unexpected subdirectory inside {owner_rel}/"]))
                continue
            if child.name in _IGNORED_MARKER_FILES:
                continue
            if not child.name.endswith(".json"):
                errors.append((rel, ["unexpected non-JSON file"]))
                continue

            if not child_is_file:
                errors.append((rel, ["not a regular file"]))
                continue

            path = Path(child.path)
            path_err = _check_ledger_path(ledger_root, path)
            if path_err is not None:
                errors.append((rel, [f"{path_err}"]))
                continue
            try:
                obj = load_json(path)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                errors.append((rel, [f"unreadable ({exc})"]))
                continue
            if not isinstance(obj, dict):
                errors.append((rel, ["not a JSON object"]))
                continue
            entries.append((owner_entry.name, path.stem, obj))

    return entries, errors


def _validate_ops(
    root: Path, config: LedgerConfig,
) -> tuple[list[tuple[str, str, dict[str, Any]]], list[tuple[str, list[str]]]]:
    entries, results = _load_all_ops(root)
    by_id: dict[str, list[str]] = {}
    by_path: dict[str, list[str]] = {}
    for owner, stem, obj in entries:
        rel = f"ops/{owner}/{stem}.json"
        errors = validate_operation(obj, config=config)
        if owner not in config.participants:
            errors.append(f"directory owner {owner!r} is not in configured participants")
        if obj.get("owner") != owner:
            errors.append(f"owner {obj.get('owner')!r} does not match directory {owner!r}")
        if obj.get("id") != stem:
            errors.append(f"id {obj.get('id')!r} does not match filename {stem!r}")
        # Check both naming domains, even when a record's ID and filename disagree.
        for key in {stem, obj["id"]} if isinstance(obj.get("id"), str) else {stem}:
            by_id.setdefault(key, []).append(rel)
        by_path[rel] = errors
        results.append((rel, errors))

    for op_id, paths in by_id.items():
        if len(paths) > 1:
            for path in paths:
                by_path[path].append(f"duplicate operation id {op_id!r} also found in {', '.join(paths)}")
    return entries, results


def validate_ledger(
    ledger_root: str | Path,
    *,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
    now: float | None = None,
) -> list[tuple[str, list[str]]]:
    """Validate every record in a ledger directory against schemas, config, and path ownership.

    Rejects symlinks inside the ledger root, unreadable directories, stray files or unexpected
    subdirectories, duplicate operation IDs, self-acknowledgments, and orphan ack/auth/evidence
    records. Returns a sorted list of ``(relative_path, errors)`` pairs; an empty ``errors``
    list means that record passed all checks.

    ``now`` (UTC epoch seconds, by default the current time) decides which active operations
    have run past their planned window.
    """
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    entries, results = _validate_ops(root, cfg)
    invalid = {path for path, errs in results if errs}
    op_owners = {
        stem: owner for owner, stem, _ in entries
        if f"ops/{owner}/{stem}.json" not in invalid
    }
    _report_active_overlaps(entries, invalid, results, time.time() if now is None else now, cfg)

    def _iter_flat_dir(dirname: str) -> list[tuple[str, Path]]:
        subdir = root / dirname
        dir_err = _check_ledger_path(root, subdir)
        if dir_err is not None:
            results.append((dirname, [dir_err]))
            return []
        if not subdir.exists():
            return []
        if not subdir.is_dir():
            results.append((dirname, ["not a directory"]))
            return []
        dir_entries, scan_err = _scan_dir(subdir)
        if scan_err is not None:
            results.append((dirname, [scan_err]))
            return []
        files: list[tuple[str, Path]] = []
        for entry in dir_entries:
            rel = f"{dirname}/{entry.name}"
            if entry.is_symlink():
                results.append((rel, ["symlink not allowed inside ledger"]))
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                results.append((rel, [f"unreadable: {exc}"]))
                continue
            if is_dir:
                results.append((rel, [f"unexpected subdirectory inside {dirname}/"]))
                continue
            if entry.name in _IGNORED_MARKER_FILES:
                continue
            if not entry.name.endswith(".json"):
                results.append((rel, [f"unexpected non-JSON file inside {dirname}/"]))
                continue
            path = Path(entry.path)
            path_err = _check_ledger_path(root, path)
            if path_err is not None:
                results.append((rel, [path_err]))
                continue
            files.append((rel, path))
        return files

    for rel, path in _iter_flat_dir("ack"):
        errs = []
        parts = path.stem.split(".")
        if len(parts) != 2:
            errs.append("filename must match <operation-id>.<acker>.json")
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errs.append(f"unreadable: {exc}")
            results.append((rel, errs))
            continue
        errs.extend(validate_ack(obj, config=cfg))
        if isinstance(obj, dict) and len(parts) == 2:
            file_op_id, file_acker = parts
            if obj.get("operation_id") != file_op_id:
                errs.append(
                    f"operation_id {obj.get('operation_id')!r} does not match filename {file_op_id!r}"
                )
            if obj.get("acker") != file_acker:
                errs.append(
                    f"acker {obj.get('acker')!r} does not match filename {file_acker!r}"
                )
            target_op_id = obj.get("operation_id")
            if isinstance(target_op_id, str):
                if target_op_id not in op_owners:
                    errs.append(f"orphan acknowledgment: operation {target_op_id!r} not found in ops/")
                elif obj.get("acker") == op_owners[target_op_id]:
                    errs.append(
                        f"self-acknowledgment not allowed: {obj.get('acker')!r} owns {target_op_id!r}"
                    )
        results.append((rel, errs))

    for rel, path in _iter_flat_dir("auth"):
        errs = []
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errs.append(f"unreadable: {exc}")
            results.append((rel, errs))
            continue
        errs.extend(validate_auth(obj))
        if isinstance(obj, dict):
            if obj.get("operation_id") != path.stem:
                errs.append(
                    f"operation_id {obj.get('operation_id')!r} does not match filename {path.stem!r}"
                )
            target_op_id = obj.get("operation_id")
            if isinstance(target_op_id, str) and target_op_id not in op_owners:
                errs.append(f"orphan authorization: operation {target_op_id!r} not found in ops/")
        results.append((rel, errs))

    for rel, path in _iter_flat_dir("status"):
        errs = []
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errs.append(f"unreadable: {exc}")
            results.append((rel, errs))
            continue
        errs.extend(validate_heartbeat(obj, config=cfg))
        if isinstance(obj, dict) and obj.get("participant") != path.stem:
            errs.append(
                f"participant {obj.get('participant')!r} does not match filename {path.stem!r}"
            )
        results.append((rel, errs))

    for rel, path in _iter_flat_dir("evidence"):
        errs = []
        try:
            obj = load_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errs.append(f"unreadable: {exc}")
            results.append((rel, errs))
            continue
        errs.extend(validate_evidence(obj))
        if isinstance(obj, dict):
            if obj.get("operation_id") != path.stem:
                errs.append(
                    f"operation_id {obj.get('operation_id')!r} does not match filename {path.stem!r}"
                )
            target_op_id = obj.get("operation_id")
            if isinstance(target_op_id, str) and target_op_id not in op_owners:
                errs.append(f"orphan evidence: operation {target_op_id!r} not found in ops/")
        results.append((rel, errs))

    return results


def _report_active_overlaps(
    entries: list[tuple[str, str, dict[str, Any]]],
    invalid: set[str],
    results: list[tuple[str, list[str]]],
    now: float,
    config: LedgerConfig | None = None,
) -> None:
    """Flag pairs of active operations by different owners that should not run together.

    ``start`` claims an operation under a lock on the local machine only, so two clones can each
    start an operation before either one is pushed. Once both records reach the shared ledger,
    this check reports the pair: a declared ``conflicts_with`` in either direction, or a
    ``shared`` operation whose window overlaps the other's (or cannot be read). With
    ``compare_shared_services`` on, a shared operation stops only work on a service that both
    operations name. The window of an active operation stays open until ``now`` when it runs
    longer than planned.
    """
    errors_by_rel = {rel: errs for rel, errs in results}
    active = [
        (f"ops/{owner}/{stem}.json", obj)
        for owner, stem, obj in entries
        if f"ops/{owner}/{stem}.json" not in invalid and obj.get("status") in ACTIVE_STATUSES
    ]
    for i, (rel_a, op_a) in enumerate(active):
        for rel_b, op_b in active[i + 1:]:
            if op_a.get("owner") == op_b.get("owner"):
                continue
            declared_a, _ = _extract_conflicts_with(op_a)
            declared_b, _ = _extract_conflicts_with(op_b)
            if op_b.get("id") in declared_a or op_a.get("id") in declared_b:
                why = "declared as conflicting"
            elif "shared" in (op_a.get("impact_scope"), op_b.get("impact_scope")):
                conflict, service = _shared_pair_conflict(op_a, op_b, now, config)
                if not conflict:
                    continue
                why = (
                    f"shared impact on service {service} with overlapping planned windows"
                    if service
                    else "shared impact with overlapping planned windows"
                )
                overrunning = [rel for rel, op in ((rel_a, op_a), (rel_b, op_b)) if _is_overrunning(op, now)]
                if overrunning:
                    prefix = f"shared impact on service {service}; " if service else "shared impact; "
                    why = f"{prefix}past its planned window: {', '.join(overrunning)}"
            else:
                continue
            for rel, other in ((rel_a, rel_b), (rel_b, rel_a)):
                errors_by_rel[rel].append(
                    f"active at the same time as {other} ({why}); two clones may each have "
                    "started one before the other was pushed"
                )


def check_gate(
    ledger_root: str | Path,
    op_id: str,
    *,
    now: float | None = None,
    synced_at: float | None = None,
    participant: str | None = None,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
    max_sync_age_s: int | None = None,
    now_overridden: bool = False,
    require_ack: bool | None = None,
    require_auth: bool | None = None,
) -> dict[str, Any]:
    """Evaluate the fail-closed execution gate for ``op_id`` against a ledger directory.

    When ``synced_at`` is omitted, sync health and freshness are loaded from
    ``status/<participant>.json`` where ``participant`` defaults to the explicit argument,
    then ``config.default_participant``, then the operation's ``owner``. An explicit
    ``synced_at`` stands in for a missing heartbeat but cannot override one that reports a failed
    sync. Files under ``ops/`` that cannot be operation records (non-JSON files, extra
    subdirectories) are listed under ``warnings`` instead of failing the gate; broken or invalid
    operation records still fail it, because they could hide a conflicting operation.
    """
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    effective_now = time.time() if now is None else now

    if not isinstance(op_id, str) or not valid_operation_id(op_id):
        return {
            "ok": False,
            "checks": {"operation_found": False},
            "reasons": [f"operation_found: invalid operation id {op_id!r}"],
            "sync_source": None,
        }
    entries, op_results = _validate_ops(root, cfg)
    op_errors: list[str] = []
    warnings: list[str] = []
    for path, errors in op_results:
        if not errors:
            continue
        if _is_stray_op_error(errors):
            warnings.append(f"{path}: {'; '.join(errors)} (ignored by the gate; see validate)")
        else:
            op_errors.append(f"{path}: {'; '.join(errors)}")
    matches = [obj for _, stem, obj in entries if stem == op_id]
    if len(matches) != 1:
        return {
            "ok": False,
            "checks": {"operation_found": False},
            "reasons": [f"operation_found: expected one operation {op_id!r}", *op_errors],
            "sync_source": None,
        }
    op = matches[0]

    hb_participant = participant or cfg.default_participant or op.get("owner")
    if synced_at is not None:
        sync: dict[str, Any] = {"ok": True, "fetched_at": synced_at, "source": "cli:--synced-at"}
        sync_source: str | None = "cli:--synced-at"
        if isinstance(hb_participant, str):
            # An explicit sync time replaces a missing heartbeat, never a failed one.
            recorded = load_sync_from_heartbeat(root, hb_participant, cfg)
            if recorded.get("sync_failed"):
                sync = {
                    "ok": False,
                    "reason": f"--synced-at cannot override a failed sync: {recorded['reason']}",
                    "source": recorded.get("source"),
                }
                sync_source = recorded.get("source")
    else:
        if not isinstance(hb_participant, str):
            sync = {"ok": False, "reason": "no participant available for heartbeat lookup"}
            sync_source = None
        else:
            sync = load_sync_from_heartbeat(root, hb_participant, cfg)
            sync_source = sync.get("source")

    acks, ack_errors = load_acks(root, op_id, cfg)
    auth, auth_err = load_auth(root, op_id)

    other_ops = [obj for _, _, obj in entries]
    result = evaluate_gate(
        op,
        acks,
        auth,
        effective_now,
        sync,
        config=cfg,
        require_ack=require_ack,
        require_auth=require_auth,
        max_sync_age_s=max_sync_age_s,
        now_overridden=now_overridden,
        other_ops=other_ops,
        invalid_ack_errors=ack_errors or None,
        invalid_op_errors=op_errors or None,
        auth_error=auth_err,
    )
    result["sync_source"] = sync_source
    if warnings:
        result["warnings"] = warnings
    return result


def find_pending(
    ledger_root: str | Path,
    participant: str,
    *,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
    include_terminal: bool = False,
) -> list[dict[str, Any]]:
    """Return operations that require ``participant``'s acknowledgment.

    Includes both ``shared`` operations and ``own_project`` operations that explicitly list
    ``participant`` in ``requires_ack_from``. Ignores forged or path-mismatched operation files
    and scans ``ack/*.json`` once in linear time.
    """
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if participant not in cfg.participants:
        raise ValueError(f"participant {participant!r} is not in configured participants")

    op_entries, op_results = _validate_ops(root, cfg)
    invalid = {path for path, errors in op_results if errors}
    acks_by_op = _load_acks_by_op(root, cfg)

    pending: list[dict[str, Any]] = []
    for dir_owner, file_stem, op in op_entries:
        if f"ops/{dir_owner}/{file_stem}.json" in invalid:
            continue
        if not include_terminal and op.get("status") in TERMINAL_STATUSES:
            continue

        owner = op["owner"]
        needed = _required_ackers(op, cfg) or []
        if participant not in needed:
            continue

        op_id = op["id"]
        acks = acks_by_op.get(op_id, [])
        my_ack = next((a for a in acks if a.get("acker") == participant), None)
        conflict_text = my_ack.get("conflict") if my_ack is not None else None
        has_conflict = isinstance(conflict_text, str) and bool(conflict_text.strip())
        is_approved = (
            my_ack is not None
            and my_ack.get("ack") is True
            and not has_conflict
            and _approval_plan_error(my_ack, plan_digest(op)) is None
        )
        entry = {
                "id": op_id,
                "owner": owner,
                "kind": op.get("kind"),
                "title": op.get("title"),
                "status": op.get("status"),
                "planned_utc": (op.get("planned") or {}).get("utc"),
                "acked": is_approved,
                "ack": my_ack.get("ack") if my_ack is not None else None,
                "conflict": conflict_text,
        }
        if isinstance(op.get("holder"), dict):
            entry["holder"] = op["holder"]
        pending.append(entry)

    return pending


# Statuses whose planned window no longer holds: listed only on request, never overlapping.
_NOT_PLANNED_STATUSES = frozenset(TERMINAL_STATUSES | {"postponed"})


def _iso_utc(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def list_windows(
    ledger_root: str | Path,
    *,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
    now: float | None = None,
    start: float | None = None,
    end: float | None = None,
    include_terminal: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, list[str]]]]:
    """List announced and started operations by planned start and mark overlapping windows.

    Returns ``(windows, invalid)``. Each window names the operation, its owner, kind, title,
    impact scope, status, planned start and end, and ``overlaps``: the IDs of other operations
    that the gate would not let run at the same time because one of the two has ``shared``
    impact and their windows overlap. That is the gate's own rule applied ahead of time to every
    operation whose window still holds (not ``done``, ``cancelled``, ``failed`` or
    ``postponed``), between different owners. ``conflicts`` lists the planned operations that
    this one names in ``conflicts_with``, or that name it, in either direction and whatever the
    windows, scopes or owners: the gate refuses each of these pairs while the other one is
    active. ``unknown_conflicts`` lists the IDs it names that no valid operation in the ledger
    has. ``start`` and ``end`` (UTC epoch seconds) keep only windows that touch that range.
    Terminal and postponed operations are left out unless ``include_terminal`` is true, and
    then they never overlap or conflict with anything. Invalid operation records are skipped and returned in
    ``invalid``. Nothing is written: the gate's answer does not change.
    """
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    when = time.time() if now is None else now
    entries, results = _validate_ops(root, cfg)
    invalid = [(rel, errs) for rel, errs in results if errs]
    bad = {rel for rel, _ in invalid}
    valid: list[tuple[dict[str, Any], tuple[float, float]]] = []
    for owner, stem, op in entries:
        win = _planned_window(op)
        if f"ops/{owner}/{stem}.json" not in bad and win is not None:
            valid.append((op, win))
    planned = [op for op, _ in valid if op.get("status") not in _NOT_PLANNED_STATUSES]

    overlaps: dict[str, list[str]] = {op["id"]: [] for op in planned}
    for i, op_a in enumerate(planned):
        for op_b in planned[i + 1:]:
            if op_a.get("owner") == op_b.get("owner"):
                continue
            if "shared" not in (op_a.get("impact_scope"), op_b.get("impact_scope")):
                continue
            conflict, _service = _shared_pair_conflict(op_a, op_b, when, cfg)
            if conflict:
                overlaps[op_a["id"]].append(op_b["id"])
                overlaps[op_b["id"]].append(op_a["id"])

    known_ids = {op["id"] for op, _ in valid}
    declared = {op["id"]: _extract_conflicts_with(op)[0] for op in planned}
    conflicts: dict[str, set[str]] = {op["id"]: set() for op in planned}
    for op_id, names in declared.items():
        for other_id in names:
            if other_id in conflicts and other_id != op_id:
                conflicts[op_id].add(other_id)
                conflicts[other_id].add(op_id)

    windows: list[dict[str, Any]] = []
    for op, win in valid:
        status = op.get("status")
        if not include_terminal and status in _NOT_PLANNED_STATUSES:
            continue
        overrunning = _is_overrunning(op, when)
        shown_end = when if overrunning else win[1]
        if start is not None and shown_end < start:
            continue
        if end is not None and win[0] > end:
            continue
        windows.append(
            {
                "id": op["id"],
                "owner": op.get("owner"),
                "kind": op.get("kind"),
                "title": op.get("title"),
                "impact_scope": op.get("impact_scope"),
                "status": status,
                "start": _iso_utc(win[0]),
                "end": _iso_utc(win[1]),
                "window_s": op["planned"]["window_s"],
                "overrunning": overrunning,
                "overlaps": sorted(overlaps.get(op["id"], [])),
                "conflicts": sorted(conflicts.get(op["id"], set())),
                "unknown_conflicts": sorted(declared.get(op["id"], set()) - known_ids),
            }
        )
    windows.sort(key=lambda w: (w["start"], w["end"], w["id"]))
    return windows, invalid
