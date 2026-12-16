"""Writer operations for a coordledger directory.

Every writer helper enforces the one-file-per-writer layout, refuses to follow symlinks inside
the ledger root, and validates records before writing atomically to disk. Callers commit and
push changes with Git.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import stat
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterator
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from coordledger import gitclaim
from coordledger.check import (
    ACTIVE_STATUSES,
    DEFAULT_KINDS,
    DEFAULT_MAX_SYNC_AGE_S,
    DEFAULT_REQUIRE_AUTH_KINDS,
    ID_RE,
    PARTICIPANT_RE,
    PLAN_DIGEST_VERSION,
    SCHEMA_VERSION,
    STATUSES,
    TERMINAL_STATUSES,
    ConfigError,
    LedgerConfig,
    _local_datetime,
    _parse_timestamp_datetime,
    load_config,
    parse_timestamp,
    plan_digest,
    validate_ack,
    validate_auth,
    validate_evidence,
    validate_heartbeat,
    validate_operation,
)
from coordledger.gate import check_gate, find_pending, load_operation, validate_ledger

ENV_PARTICIPANT = "COORDLEDGER_AS"
_TOML_BARE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_INT_LITERAL_RE = re.compile(r"\A(?:0|-?[1-9][0-9]*)\Z")

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


class LedgerOperationError(ValueError):
    """Raised when a ledger write operation violates protocol rules or ownership."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def now_iso() -> str:
    """Return the current UTC instant formatted as an ISO-8601 ``...Z`` string."""
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_participant(config: LedgerConfig, explicit: str | None = None) -> str:
    """Resolve the acting participant from ``--as``, ``COORDLEDGER_AS``, or ``default_participant``."""
    candidate = explicit or os.environ.get(ENV_PARTICIPANT) or config.default_participant
    if not candidate:
        raise LedgerOperationError(
            "no participant specified: pass --as, set COORDLEDGER_AS, or configure default_participant"
        )
    if candidate not in config.participants:
        raise LedgerOperationError(
            f"participant {candidate!r} is not in configured participants ({', '.join(config.participants)})"
        )
    return candidate


def _resolve_safe_write_target(ledger_root: Path, rel: str) -> Path:
    """Return the literal target path under ``ledger_root``, rejecting traversal and symlinks."""
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise LedgerOperationError(f"refusing to write outside ledger root: {rel}")

    cur = ledger_root
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            raise LedgerOperationError(
                f"refusing to follow symlink inside ledger: {cur.relative_to(ledger_root).as_posix()}"
            )

    root_resolved = ledger_root.resolve()
    try:
        cur.resolve().relative_to(root_resolved)
    except ValueError as exc:
        raise LedgerOperationError(f"refusing to write outside ledger root: {rel}") from exc
    return cur


def _ensure_safe_dir(ledger_root: Path, rel: str) -> Path:
    """Create directory ``ledger_root / rel`` while refusing any symlink component."""
    target = _resolve_safe_write_target(ledger_root, rel)
    if target.exists() and not target.is_dir():
        raise LedgerOperationError(f"expected directory at {rel}, found non-directory")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _raw_status(path: Path) -> str | None:
    """Return the ``status`` string of a JSON record that failed validation, if readable."""
    try:
        if path.is_symlink():
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    status = obj.get("status") if isinstance(obj, dict) else None
    return status if isinstance(status, str) and status in STATUSES else None


_DIR_FD_WRITES = (
    os.name == "posix"
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.rename in os.supports_dir_fd  # os.replace takes the same dir_fd arguments
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
)


def _open_parent_nofollow(ledger_root: Path, rel: str) -> int:
    """Open the parent directory of ``rel`` one component at a time without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(ledger_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in Path(rel).parts[:-1]:
            try:
                next_fd = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise LedgerOperationError(
                    f"refusing to write through a changed or symlinked directory: {rel}"
                ) from exc
            os.close(fd)
            fd = next_fd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_text_via_dir_fd(ledger_root: Path, rel: str, payload: str) -> None:
    name = Path(rel).name
    dir_fd = _open_parent_nofollow(ledger_root, rel)
    try:
        tmp_name = f".coordledger-{os.urandom(8).hex()}.tmp"
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISLNK(st.st_mode):
                raise LedgerOperationError(f"refusing to follow symlink inside ledger: {rel}")
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _write_text_atomic(ledger_root: Path, rel: str, payload: str) -> str:
    target = _resolve_safe_write_target(ledger_root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Re-verify parent and target are not symlinks before creating temp file and replacing.
    _resolve_safe_write_target(ledger_root, rel)
    if _DIR_FD_WRITES:
        # Walk the parent directories by handle so a directory swapped for a symlink after the
        # checks above is refused instead of followed.
        _write_text_via_dir_fd(ledger_root, rel, payload)
        return rel
    fd, tmp_name = tempfile.mkstemp(prefix=".coordledger-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if target.is_symlink():
            raise LedgerOperationError(f"refusing to follow symlink inside ledger: {rel}")
        os.replace(tmp_name, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    _fsync_dir(target.parent)
    return rel


def _fsync_dir(path: Path) -> None:
    """Flush a directory entry so a rename survives a crash (POSIX only, best effort)."""
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _write_bytes_atomic(ledger_root: Path, rel: str, payload: bytes) -> str:
    return _write_text_atomic(ledger_root, rel, payload.decode("utf-8"))


def _write_json_atomic(ledger_root: Path, rel: str, obj: dict[str, Any]) -> str:
    payload = json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    return _write_text_atomic(ledger_root, rel, payload)


@contextlib.contextmanager
def _lock_ledger(root: Path, *, require_process_lock: bool = False) -> Iterator[None]:
    """Serialize cooperating ledger writers using the local directory inode."""
    if fcntl is None and require_process_lock:
        raise LedgerOperationError("start requires a local filesystem with POSIX flock")
    key = root.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.setdefault(key, threading.Lock())
    with lock, contextlib.ExitStack() as cleanup:
        if fcntl is not None and (require_process_lock or root.is_dir()):
            fd = os.open(key, os.O_RDONLY | os.O_DIRECTORY)
            cleanup.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _ledger_writer(
    writer: Callable[Concatenate[str | Path, _P], _R],
) -> Callable[Concatenate[str | Path, _P], _R]:
    @wraps(writer)
    def wrapped(ledger_root: str | Path, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _lock_ledger(Path(ledger_root)):
            return writer(ledger_root, *args, **kwargs)

    return wrapped


def _toml_string(value: str) -> str:
    # Escape DEL (0x7f), which json.dumps emits raw but TOML forbids in basic strings.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise LedgerOperationError(f"unsupported TOML value: {value!r}")


def _render_config_toml(config: LedgerConfig) -> str:
    lines: list[str] = [
        f"schema_version = {SCHEMA_VERSION}",
        f"participants = {_toml_value(list(config.participants))}",
    ]
    if config.default_participant is not None:
        lines.append(f"default_participant = {_toml_value(config.default_participant)}")
    lines.append(f"max_sync_age_s = {config.max_sync_age_s}")
    lines.append(f"ack_policy = {_toml_string(config.ack_policy)}")
    lines.append(f"kinds = {_toml_value(list(config.kinds))}")
    lines.append(f"require_auth_kinds = {_toml_value(list(config.require_auth_kinds))}")
    if config.claim_push:
        lines.append("claim_push = true")
    if config.claim_remote != "origin":
        lines.append(f"claim_remote = {_toml_string(config.claim_remote)}")
    for kind, reqs in sorted(config.prerequisites.items()):
        if not reqs:
            continue
        lines.append("")
        lines.append(f"[prerequisites.{kind}]")
        for key, val in sorted(reqs.items()):
            if val is None:
                raise LedgerOperationError(
                    f"TOML format cannot represent null prerequisite '{kind}.{key}'; use --format json"
                )
            key_repr = key if _TOML_BARE_KEY_RE.fullmatch(key) else _toml_string(key)
            lines.append(f"{key_repr} = {_toml_value(val)}")
    text = "\n".join(lines) + "\n"
    # Verify round-trip parseability before returning.
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise LedgerOperationError(f"failed to render valid TOML config: {exc}") from exc
    return text


def _render_config_json(config: LedgerConfig) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "participants": list(config.participants),
        "max_sync_age_s": config.max_sync_age_s,
        "ack_policy": config.ack_policy,
        "kinds": list(config.kinds),
        "require_auth_kinds": list(config.require_auth_kinds),
        "prerequisites": config.prerequisites,
    }
    if config.default_participant is not None:
        data["default_participant"] = config.default_participant
    if config.claim_push:
        data["claim_push"] = True
    if config.claim_remote != "origin":
        data["claim_remote"] = config.claim_remote
    return data


def init_ledger(
    ledger_root: str | Path,
    participants: list[str],
    *,
    default_participant: str | None = None,
    max_sync_age_s: int = DEFAULT_MAX_SYNC_AGE_S,
    kinds: list[str] | None = None,
    require_auth_kinds: list[str] | None = None,
    prerequisites: dict[str, dict[str, Any]] | None = None,
    ack_policy: str = "all",
    claim_push: bool = False,
    claim_remote: str = "origin",
    fmt: str = "toml",
    force: bool = False,
) -> list[str]:
    """Initialize a coordination ledger directory with config and one-file-per-writer folders.

    Returns the list of created relative paths.
    """
    if fmt not in ("toml", "json"):
        raise LedgerOperationError(f"unsupported config format {fmt!r}; use 'toml' or 'json'")

    effective_kinds = tuple(kinds) if kinds is not None else DEFAULT_KINDS
    effective_req_auth = (
        tuple(require_auth_kinds)
        if require_auth_kinds is not None
        else tuple(k for k in DEFAULT_REQUIRE_AUTH_KINDS if k in effective_kinds)
    )
    config = LedgerConfig(
        participants=tuple(participants),
        default_participant=default_participant,
        max_sync_age_s=max_sync_age_s,
        kinds=effective_kinds,
        require_auth_kinds=effective_req_auth,
        prerequisites=prerequisites or {},
        ack_policy=ack_policy,
        claim_push=claim_push,
        claim_remote=claim_remote,
    )

    # Render and validate the new config completely before mutating any file on disk.
    toml_payload = _render_config_toml(config) if fmt == "toml" else None
    json_payload = _render_config_json(config) if fmt == "json" else None

    root = Path(ledger_root)
    toml_path = root / "coordledger.toml"
    json_path = root / "coordledger.json"

    root.mkdir(parents=True, exist_ok=True)
    with _lock_ledger(root):
        for candidate in (toml_path, json_path):
            if candidate.is_symlink():
                raise LedgerOperationError(
                    f"refusing to follow symlink inside ledger: {candidate.name}"
                )

        if not force and (toml_path.exists() or json_path.exists()):
            raise LedgerOperationError(
                f"ledger config already exists in {root}; pass --force to overwrite"
            )

        created: list[str] = []

        if fmt == "toml":
            assert toml_payload is not None
            _write_text_atomic(root, "coordledger.toml", toml_payload)
            if force and json_path.exists():
                if json_path.is_symlink():
                    raise LedgerOperationError("refusing to unlink symlink coordledger.json")
                json_path.unlink()
            created.append("coordledger.toml")
        else:
            assert json_payload is not None
            _write_json_atomic(root, "coordledger.json", json_payload)
            if force and toml_path.exists():
                if toml_path.is_symlink():
                    raise LedgerOperationError("refusing to unlink symlink coordledger.toml")
                toml_path.unlink()
            created.append("coordledger.json")

        for participant in config.participants:
            _ensure_safe_dir(root, f"ops/{participant}")
            created.append(f"ops/{participant}/")

        for subdir in ("ack", "auth", "evidence", "status"):
            _ensure_safe_dir(root, subdir)
            created.append(f"{subdir}/")

        return created


def make_operation_id(owner: str, utc: str, slug_source: str) -> str:
    """Build a valid ``<prefix>-<YYYYMMDD>-<slug>`` operation ID from owner, UTC time, and slug."""
    planned = _parse_timestamp_datetime(utc)
    if planned is None:
        raise LedgerOperationError(f"invalid UTC timestamp for operation id: {utc!r}")
    try:
        day = planned.astimezone(dt.UTC).date()
    except (OverflowError, ValueError) as exc:
        raise LedgerOperationError(f"UTC timestamp out of range for operation id: {utc!r}") from exc
    date_part = f"{day.year:04d}{day.month:02d}{day.day:02d}"

    prefix = re.sub(r"[^a-z0-9-]+", "-", owner.lower()).strip("-")[:32]
    if len(prefix) < 2:
        prefix = f"op-{prefix or 'p'}"

    slug = re.sub(r"[^a-z0-9-]+", "-", slug_source.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip("-")
    if len(slug) < 2:
        slug = "op"

    op_id = f"{prefix}-{date_part}-{slug}"
    if not ID_RE.fullmatch(op_id):
        raise LedgerOperationError(f"could not construct a valid operation id from {op_id!r}")
    return op_id


def parse_prereq_assignment(raw: str) -> tuple[str, Any]:
    """Parse a ``KEY=VALUE`` CLI prerequisite string into ``(key, typed_value)``.

    Coerces ``true``/``false`` to booleans, ``null`` to ``None``, and base-10 integer literals
    (e.g. ``1``, ``0``, ``-3``) to ``int``. Explicit prefixes ``str:``, ``int:``, and ``bool:``
    force the corresponding type (for example ``str:1`` or ``str:true``).
    """
    if "=" not in raw:
        raise LedgerOperationError(f"prerequisite must use KEY=VALUE format, got {raw!r}")
    key, value = raw.split("=", 1)
    key = key.strip()
    if not key:
        raise LedgerOperationError(f"prerequisite key must not be empty in {raw!r}")

    if value.startswith("str:"):
        return key, value[4:]
    if value.startswith("int:"):
        num_str = value[4:]
        if not _INT_LITERAL_RE.fullmatch(num_str):
            raise LedgerOperationError(f"invalid int prerequisite value in {raw!r}")
        return key, int(num_str)
    if value.startswith("bool:"):
        bool_str = value[5:]
        if bool_str == "true":
            return key, True
        if bool_str == "false":
            return key, False
        raise LedgerOperationError(f"invalid bool prerequisite value in {raw!r} (use true or false)")

    if value == "true":
        parsed: Any = True
    elif value == "false":
        parsed = False
    elif value == "null":
        parsed = None
    elif _INT_LITERAL_RE.fullmatch(value):
        parsed = int(value)
    else:
        parsed = value
    return key, parsed


@_ledger_writer
def write_heartbeat(
    ledger_root: str | Path,
    participant: str,
    *,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
    at: str | None = None,
    sync_ok: bool = True,
    commit: str | None = None,
    note: str = "monitoring cycle: pulled, validated, answered pending acks",
) -> str:
    """Write ``status/<participant>.json`` recording the participant's sync cycle."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if not PARTICIPANT_RE.fullmatch(participant) or participant not in cfg.participants:
        raise LedgerOperationError(f"participant {participant!r} is not configured")

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "participant": participant,
        "at": now_iso() if at is None else at,
        "sync_ok": sync_ok,
    }
    if commit is not None:
        record["commit"] = commit
    if note:
        record["note"] = note

    errs = validate_heartbeat(record, config=cfg)
    if errs:
        raise LedgerOperationError(f"invalid heartbeat record: {'; '.join(errs)}")

    return _write_json_atomic(root, f"status/{participant}.json", record)


def _find_other_owner_conflict(root: Path, participant: str, op_id: str) -> str | None:
    """Return an error string if ``op_id`` exists in any other participant's ``ops/`` directory."""
    ops_dir = root / "ops"
    if ops_dir.is_symlink():
        return "refusing to follow symlink inside ledger: ops"
    if not ops_dir.exists() or not ops_dir.is_dir():
        return None
    try:
        entries = sorted(os.scandir(ops_dir), key=lambda e: e.name)
    except OSError as exc:
        return f"unreadable ops directory: {exc}"
    for entry in entries:
        if entry.name == participant:
            continue
        if entry.is_symlink():
            return f"refusing to follow symlink inside ledger: ops/{entry.name}"
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            return f"unreadable ops/{entry.name}: {exc}"
        if not is_dir:
            continue
        other_path = Path(entry.path) / f"{op_id}.json"
        if other_path.is_symlink() or other_path.exists():
            return f"operation {op_id!r} already exists under another owner ({entry.name!r})"
    return None


@_ledger_writer
def announce_operation(
    ledger_root: str | Path,
    participant: str,
    *,
    kind: str,
    title: str,
    impact_scope: str,
    utc: str,
    window_s: int,
    rollback: str,
    services: list[str] | None = None,
    op_id: str | None = None,
    slug: str | None = None,
    impact: str | None = None,
    local_time: str | None = None,
    timezone_name: str | None = None,
    requires_ack_from: list[str] | None = None,
    conflicts_with: list[str] | None = None,
    prerequisites: dict[str, Any] | None = None,
    commit: str = "n/a",
    backup_ready: bool = False,
    backup_detail: str | None = None,
    status: str = "proposed",
    at: str | None = None,
    overwrite: bool = False,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Create a validated operation file under ``ops/<participant>/<id>.json``.

    Returns ``(relative_path, operation_dict)``. When ``overwrite=True``, preserves the
    original ``created_at`` timestamp if the existing file is readable. An existing file that
    fails validation can be replaced only when its raw JSON still shows a status that is
    neither active nor finished; a file whose status cannot be read is refused.
    """
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if participant not in cfg.participants:
        raise LedgerOperationError(f"participant {participant!r} is not configured")

    resolved_id = op_id or make_operation_id(participant, utc, slug or title)
    if not ID_RE.fullmatch(resolved_id):
        raise LedgerOperationError(f"invalid operation id {resolved_id!r}")

    rel = f"ops/{participant}/{resolved_id}.json"
    own_path = _resolve_safe_write_target(root, rel)

    other_err = _find_other_owner_conflict(root, participant, resolved_id)
    if other_err is not None:
        raise LedgerOperationError(other_err)

    preserved_created_at: str | None = None
    if own_path.exists():
        if not overwrite:
            raise LedgerOperationError(
                f"operation {rel} already exists; pass --overwrite to replace it"
            )
        existing_op, _ = load_operation(root, resolved_id, cfg)
        if existing_op is None:
            existing_status = _raw_status(own_path)
            if existing_status is None:
                raise LedgerOperationError(
                    f"cannot read the status of existing operation {rel}; fix or remove the file "
                    "by hand (the change shows in the ledger history), then announce again"
                )
            if existing_status in ACTIVE_STATUSES:
                raise LedgerOperationError(f"cannot overwrite active operation {resolved_id!r}")
            if existing_status in TERMINAL_STATUSES:
                raise LedgerOperationError(
                    f"cannot overwrite finished operation {resolved_id!r} "
                    f"(status {existing_status}); announce it under a new id"
                )
        if existing_op is not None and existing_op.get("status") in ("started", "in_progress"):
            raise LedgerOperationError(f"cannot overwrite active operation {resolved_id!r}")
        if existing_op is not None and existing_op.get("status") in TERMINAL_STATUSES:
            raise LedgerOperationError(
                f"cannot overwrite finished operation {resolved_id!r} "
                f"(status {existing_op.get('status')}); announce it under a new id"
            )
        if (
            existing_op is not None
            and isinstance(existing_op.get("created_at"), str)
            and parse_timestamp(existing_op["created_at"]) is not None
        ):
            preserved_created_at = existing_op["created_at"]

    planned: dict[str, Any] = {"utc": utc, "window_s": window_s}
    if timezone_name is not None:
        planned["timezone"] = timezone_name
        if parse_timestamp(utc) is None:
            raise LedgerOperationError(f"invalid UTC timestamp: {utc!r}")
        try:
            canonical_local = _local_datetime(utc, ZoneInfo(timezone_name)).isoformat()
        except (ZoneInfoNotFoundError, ValueError, OverflowError, OSError) as exc:
            raise LedgerOperationError(f"cannot derive local time for {timezone_name!r}: {exc}") from exc
        planned["local"] = canonical_local if local_time is None else local_time
    elif local_time is not None:
        raise LedgerOperationError("--local requires --timezone")

    if requires_ack_from is not None:
        req_ack = list(requires_ack_from)
    elif impact_scope == "shared":
        req_ack = [p for p in cfg.participants if p != participant]
    else:
        req_ack = []

    backup: dict[str, Any] = {"ready": bool(backup_ready)}
    if backup_detail is not None:
        backup["detail"] = backup_detail

    timestamp = now_iso() if at is None else at
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": resolved_id,
        "owner": participant,
        "kind": kind,
        "title": title,
        "services": list(services) if services is not None else [],
        "impact_scope": impact_scope,
        "planned": planned,
        "requires_ack_from": req_ack,
        "prerequisites": dict(prerequisites) if prerequisites is not None else {},
        "commit": commit,
        "backup": backup,
        "rollback": rollback,
        "status": status,
        "created_at": preserved_created_at if preserved_created_at is not None else timestamp,
        "updated_at": timestamp,
    }
    if impact is not None:
        record["impact"] = impact
    if conflicts_with:
        record["conflicts_with"] = list(conflicts_with)

    errs = validate_operation(record, config=cfg)
    if errs:
        raise LedgerOperationError(f"invalid operation record: {'; '.join(errs)}")

    if status in ACTIVE_STATUSES:
        raise LedgerOperationError("use start to claim an operation")
    if timezone_name is not None:
        planned["local"] = canonical_local

    _write_json_atomic(root, rel, record)
    return rel, record


@_ledger_writer
def write_ack(
    ledger_root: str | Path,
    participant: str,
    op_id: str,
    *,
    conflict: str | None = None,
    ack: bool | None = None,
    seen_commit: str | None = None,
    notes: str | None = None,
    at: str | None = None,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> str:
    """Write ``ack/<op_id>.<participant>.json`` answering an existing valid operation."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if participant not in cfg.participants:
        raise LedgerOperationError(f"participant {participant!r} is not configured")

    if conflict is not None and (not isinstance(conflict, str) or not conflict.strip()):
        raise LedgerOperationError(
            "conflict description must not be empty or whitespace-only",
            exit_code=2,
        )

    op, op_err = load_operation(root, op_id, cfg)
    if op_err is not None:
        raise LedgerOperationError(op_err, exit_code=2)
    if op is None:
        raise LedgerOperationError(f"no operation {op_id}", exit_code=2)
    if op.get("owner") == participant:
        raise LedgerOperationError(
            f"participant {participant!r} owns {op_id} and cannot acknowledge its own operation",
            exit_code=2,
        )

    op_errs = validate_operation(op, config=cfg)
    if op_errs:
        raise LedgerOperationError(
            f"refusing to ack an invalid operation: {'; '.join(op_errs)}",
            exit_code=3,
        )

    has_conflict = conflict is not None and bool(conflict.strip())
    effective_ack = (not has_conflict) if ack is None else bool(ack)
    if has_conflict and effective_ack:
        effective_ack = False

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "operation_id": op_id,
        "acker": participant,
        "ack": effective_ack,
        "plan_digest": plan_digest(op),
        "plan_digest_version": PLAN_DIGEST_VERSION,
        "conflict": conflict,
        "at": now_iso() if at is None else at,
    }
    if seen_commit is not None:
        record["seen_commit"] = seen_commit
    if notes is not None:
        record["notes"] = notes

    errs = validate_ack(record, config=cfg)
    if errs:
        raise LedgerOperationError(f"invalid ack record: {'; '.join(errs)}")

    return _write_json_atomic(root, f"ack/{op_id}.{participant}.json", record)


@_ledger_writer
def write_authorization(
    ledger_root: str | Path,
    op_id: str,
    *,
    by: str,
    channel: str | None = None,
    notes: str | None = None,
    owner_authorized: bool = True,
    at: str | None = None,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> str:
    """Write ``auth/<op_id>.json`` recording explicit human authorization (or revocation)."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)

    op, op_err = load_operation(root, op_id, cfg)
    if op_err is not None:
        raise LedgerOperationError(op_err, exit_code=2)
    if op is None:
        raise LedgerOperationError(f"no operation {op_id}", exit_code=2)

    op_errs = validate_operation(op, config=cfg)
    if op_errs:
        raise LedgerOperationError(
            f"refusing to authorize an invalid operation: {'; '.join(op_errs)}",
            exit_code=3,
        )

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "operation_id": op_id,
        "owner_authorized": bool(owner_authorized),
        "plan_digest": plan_digest(op),
        "plan_digest_version": PLAN_DIGEST_VERSION,
        "by": by,
        "at": now_iso() if at is None else at,
    }
    if channel is not None:
        record["channel"] = channel
    if notes is not None:
        record["notes"] = notes

    errs = validate_auth(record)
    if errs:
        raise LedgerOperationError(f"invalid auth record: {'; '.join(errs)}")

    return _write_json_atomic(root, f"auth/{op_id}.json", record)


@_ledger_writer
def set_operation_status(
    ledger_root: str | Path,
    participant: str,
    op_id: str,
    status: str,
    *,
    prerequisites: dict[str, Any] | None = None,
    backup_ready: bool | None = None,
    at: str | None = None,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> str:
    """Update the status (and optional prerequisites/backup flag) of an operation owned by ``participant``."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if participant not in cfg.participants:
        raise LedgerOperationError(f"participant {participant!r} is not configured")
    if status not in STATUSES:
        raise LedgerOperationError(f"invalid status {status!r}; expected one of {', '.join(STATUSES)}")
    if not isinstance(op_id, str) or not ID_RE.fullmatch(op_id):
        raise LedgerOperationError(f"invalid operation id {op_id!r}", exit_code=2)

    rel = f"ops/{participant}/{op_id}.json"
    op, op_err = load_operation(root, op_id, cfg)
    if op_err is not None:
        raise LedgerOperationError(op_err, exit_code=2)
    if op is None or op.get("owner") != participant:
        raise LedgerOperationError(f"{participant} does not own {op_id}", exit_code=2)

    if status == "started":
        raise LedgerOperationError("use start to claim an operation")
    current = op.get("status")
    if current in TERMINAL_STATUSES and status != current:
        raise LedgerOperationError(
            f"{op_id} is already {current}; announce a new operation instead of reopening it"
        )
    if status == "in_progress" and current not in ACTIVE_STATUSES:
        raise LedgerOperationError("use start to claim an operation before marking it in_progress")
    if op.get("status") in ACTIVE_STATUSES and status in ("proposed", "acknowledged", "ready"):
        raise LedgerOperationError("finish the active operation before rescheduling it")
    updated = dict(op)
    updated["status"] = status
    updated["updated_at"] = now_iso() if at is None else at
    if prerequisites:
        existing_prereqs = updated.get("prerequisites")
        if existing_prereqs is None:
            merged_prereqs: dict[str, Any] = {}
        elif isinstance(existing_prereqs, dict):
            merged_prereqs = dict(existing_prereqs)
        else:
            raise LedgerOperationError(
                "existing operation prerequisites is not an object",
                exit_code=3,
            )
        merged_prereqs.update(prerequisites)
        updated["prerequisites"] = merged_prereqs
    if backup_ready is not None:
        existing_backup = updated.get("backup")
        if existing_backup is None:
            merged_backup: dict[str, Any] = {}
        elif isinstance(existing_backup, dict):
            merged_backup = dict(existing_backup)
        else:
            raise LedgerOperationError(
                "existing operation backup is not an object",
                exit_code=3,
            )
        merged_backup["ready"] = bool(backup_ready)
        updated["backup"] = merged_backup

    errs = validate_operation(updated, config=cfg)
    if errs:
        raise LedgerOperationError(f"updated operation is invalid: {'; '.join(errs)}")

    return _write_json_atomic(root, rel, updated)


def start_operation(
    ledger_root: str | Path,
    op_id: str,
    *,
    participant: str | None = None,
    config_path: str | Path | None = None,
    push: bool = False,
) -> dict[str, Any]:
    """Check and claim a ready operation under the local ledger writer lock.

    When the ledger sets ``claim_push = true`` (or ``push`` is passed), the ``started`` record is
    also committed and pushed to ``claim_remote``. An unverified timeout returns NO and retains
    the local claim so the operator can reconcile it before retrying.
    """
    root = Path(ledger_root)
    with _lock_ledger(root, require_process_lock=True):
        config = load_config(root, config_path=config_path)
        actor = resolve_participant(config, participant)
        op, error = load_operation(root, op_id, config)
        if error is not None:
            raise LedgerOperationError(error, exit_code=1)
        if op is None or op.get("owner") != actor:
            raise LedgerOperationError(f"{actor} does not own {op_id}", exit_code=1)
        result = check_gate(root, op_id, config=config, participant=actor)
        if op.get("status") in ACTIVE_STATUSES:
            result["checks"]["unclaimed"] = False
            result["reasons"].append(f"unclaimed: operation already has status {op['status']}")
            result["ok"] = False
        want_push = config.claim_push or push
        target = None
        if want_push and result["ok"]:
            target, problem = gitclaim.prepare(root, config.claim_remote)
            if problem is not None:
                _refuse_claim(result, problem)
        if result["ok"]:
            rel = f"ops/{actor}/{op_id}.json"
            original = (root / rel).read_bytes()
            op["status"] = "started"
            op["updated_at"] = now_iso()
            result["path"] = _write_json_atomic(root, rel, op)
            if target is not None:
                pushed = gitclaim.commit_and_push(target, root / rel, f"coordledger: start {op_id}")
                problem = pushed.problem
                if pushed.recovered:
                    # The original window, heartbeat, or approvals may have expired while
                    # waiting. The single expected refusal is the status this call just wrote.
                    fresh = check_gate(root, op_id, config=config, participant=actor)
                    expected = "status_runnable: status=started"
                    if fresh["reasons"] != [expected]:
                        problem = (
                            f"claim {pushed.commit} reached {target.remote}/{target.branch}, "
                            "but the gate no longer passes; do not run. "
                            "Inspect and cancel the abandoned claim before retrying"
                        )
                        result["checks"].update(
                            {
                                name: passed for name, passed in fresh["checks"].items()
                                if name != "status_runnable"
                            }
                        )
                        result["reasons"].extend(reason for reason in fresh["reasons"] if reason != expected)
                if problem is None:
                    result["checks"]["claim_pushed"] = True
                    result["claim"] = {
                        "remote": target.remote, "branch": target.branch, "commit": pushed.commit,
                    }
                else:
                    if pushed.rollback_commit:
                        gitclaim.undo_commit(target, root / rel)
                    if not pushed.retain_record:
                        _write_bytes_atomic(root, rel, original)
                    result.pop("path", None)
                    _refuse_claim(result, problem)
        return result


def _refuse_claim(result: dict[str, Any], problem: str) -> None:
    result["checks"]["claim_pushed"] = False
    result["reasons"].append(f"claim_pushed: {problem}")
    result["ok"] = False


@_ledger_writer
def write_evidence(
    ledger_root: str | Path,
    op_id: str,
    *,
    result: str,
    participant: str | None = None,
    recovery_verified: bool | None = None,
    service_health: dict[str, Any] | None = None,
    report_paths: list[str] | None = None,
    notes: str | None = None,
    at: str | None = None,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> str:
    """Write ``evidence/<op_id>.json`` recording post-operation results."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)

    participant = resolve_participant(cfg, participant)

    op, op_err = load_operation(root, op_id, cfg)
    if op_err is not None:
        raise LedgerOperationError(op_err, exit_code=2)
    if op is None:
        raise LedgerOperationError(f"no operation {op_id}", exit_code=2)
    if op.get("owner") != participant:
        raise LedgerOperationError(
            f"{participant} does not own {op_id} (owned by {op.get('owner')})",
            exit_code=2,
        )

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "operation_id": op_id,
        "at": now_iso() if at is None else at,
        "result": result,
    }
    if recovery_verified is not None:
        record["recovery_verified"] = recovery_verified
    if service_health is not None:
        record["service_health"] = service_health
    if report_paths:
        record["report_paths"] = list(report_paths)
    if notes is not None:
        record["notes"] = notes

    errs = validate_evidence(record)
    if errs:
        raise LedgerOperationError(f"invalid evidence record: {'; '.join(errs)}")

    return _write_json_atomic(root, f"evidence/{op_id}.json", record)


def review_ledger(
    ledger_root: str | Path,
    participant: str,
    *,
    config: LedgerConfig | None = None,
    config_path: str | Path | None = None,
) -> tuple[list[tuple[str, list[str]]], list[dict[str, Any]]]:
    """Validate all records in the ledger and list operations awaiting ``participant``'s ack."""
    root = Path(ledger_root)
    cfg = config if config is not None else load_config(root, config_path=config_path)
    if participant not in cfg.participants:
        raise ConfigError(f"participant {participant!r} is not in configured participants")
    validation = validate_ledger(root, config=cfg)
    pending = find_pending(root, participant, config=cfg)
    return validation, pending
