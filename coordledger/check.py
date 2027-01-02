"""Pure, dependency-free configuration, schema validation, and gate rules for coordledger.

Nothing in this module touches the network or reads the wall clock. Callers pass
``now`` (UTC epoch seconds), ``sync`` (sync health and fetch timestamp), and
``LedgerConfig`` loaded from ``coordledger.toml`` or ``coordledger.json``.

Every unknown or malformed input fails closed: ``evaluate_gate`` returns
``ok=False`` whenever any check cannot be proven true.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import math
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA_VERSION = 1
DEFAULT_KINDS: tuple[str, ...] = (
    "deploy",
    "service_restart",
    "net_test",
    "recovery",
    "hard_reset",
    "other",
)
DEFAULT_REQUIRE_AUTH_KINDS: tuple[str, ...] = ("hard_reset",)
SCOPES: tuple[str, ...] = ("own_project", "shared")
STATUSES: tuple[str, ...] = (
    "proposed",
    "acknowledged",
    "ready",
    "in_progress",
    "started",
    "done",
    "cancelled",
    "postponed",
    "failed",
)
RUNNABLE_STATUS: tuple[str, ...] = ("acknowledged", "ready")
ACTIVE_STATUSES = ("in_progress", "started")
TERMINAL_STATUSES: tuple[str, ...] = ("done", "cancelled", "failed")
EVIDENCE_RESULTS: tuple[str, ...] = ("ok", "failed", "partial")
DEFAULT_MAX_SYNC_AGE_S = 1800
MAX_WINDOW_S = 86400

PARTICIPANT_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{1,31}-[0-9]{8}-[a-z0-9][a-z0-9-]{1,40}\Z")
COMMIT_RE = re.compile(r"\A(?:[0-9a-f]{7,40}|n/a)\Z")
PLAN_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
HEX_COMMIT_RE = re.compile(r"\A[0-9a-f]{7,40}\Z")
_RFC3339_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9])\Z"
)
_LOCAL_DATETIME_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9](?::[0-5][0-9])?)?\Z"
)

_OPERATION_FIELDS = frozenset(
    {
        "schema_version",
        "id",
        "owner",
        "kind",
        "title",
        "services",
        "impact_scope",
        "impact",
        "planned",
        "requires_ack_from",
        "conflicts_with",
        "prerequisites",
        "commit",
        "backup",
        "rollback",
        "status",
        "evidence",
        "holder",
        "created_at",
        "updated_at",
    }
)
_PLANNED_FIELDS = frozenset({"utc", "window_s", "local", "timezone"})
_BACKUP_FIELDS = frozenset({"ready", "detail"})
_EMBEDDED_EVIDENCE_FIELDS = frozenset(
    {"at", "result", "service_health", "recovery_verified", "report_paths", "notes"}
)
_ACK_FIELDS = frozenset(
    {
        "schema_version", "operation_id", "acker", "ack", "conflict", "seen_commit", "at", "notes",
        "plan_digest", "plan_digest_version",
    }
)
_AUTH_FIELDS = frozenset(
    {
        "schema_version", "operation_id", "owner_authorized", "by", "channel", "at", "notes",
        "plan_digest", "plan_digest_version",
    }
)
_HEARTBEAT_FIELDS = frozenset({"schema_version", "participant", "at", "sync_ok", "commit", "note"})
_EVIDENCE_FIELDS = frozenset(
    {
        "schema_version",
        "operation_id",
        "at",
        "result",
        "service_health",
        "recovery_verified",
        "report_paths",
        "notes",
    }
)
_CONFIG_FIELDS = frozenset(
    {
        "schema_version",
        "participants",
        "default_participant",
        "max_sync_age_s",
        "ack_policy",
        "kinds",
        "require_auth_kinds",
        "prerequisites",
        "claim_push",
        "claim_remote",
        "guard",
        "compare_shared_services",
    }
)
_GUARD_FIELDS = frozenset({"kind", "pattern"})
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_SCHEMA_NAMES = frozenset({"operation", "ack", "auth", "heartbeat", "evidence"})


class ConfigError(ValueError):
    """Raised when ledger configuration is missing, unreadable, or invalid."""


@dataclass(frozen=True)
class Guard:
    """Shell commands that match ``pattern`` need a started operation of ``kind`` (see ``hook.py``).

    The pattern is a Python regular expression that may match anywhere in the command. ``^`` and
    ``$`` also match at the lines of a command with several lines.
    """

    kind: str
    pattern: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str):
            raise ConfigError("kind must be a string")
        if not isinstance(self.pattern, str):
            raise ConfigError("pattern must be a string")
        try:
            matches_empty = self.search("") is not None
        except (re.error, OverflowError, RecursionError) as exc:
            raise ConfigError(f"pattern {self.pattern!r} is not a regular expression: {exc}") from exc
        if matches_empty:
            raise ConfigError(
                f"pattern {self.pattern!r} also matches an empty command, so it would guard every command"
            )

    def search(self, command: str) -> re.Match[str] | None:
        """Return the first match of the pattern in ``command``."""
        return re.search(self.pattern, command, re.MULTILINE)


@dataclass(frozen=True)
class LedgerConfig:
    """Configuration for a coordination ledger loaded from ``coordledger.toml`` or ``coordledger.json``."""

    participants: tuple[str, ...]
    default_participant: str | None = None
    max_sync_age_s: int = DEFAULT_MAX_SYNC_AGE_S
    kinds: tuple[str, ...] = DEFAULT_KINDS
    require_auth_kinds: tuple[str, ...] = DEFAULT_REQUIRE_AUTH_KINDS
    prerequisites: dict[str, dict[str, Any]] = field(default_factory=dict)
    ack_policy: str = "all"
    claim_push: bool = False
    claim_remote: str = "origin"
    guards: tuple[Guard, ...] = ()
    compare_shared_services: bool = False

    def __post_init__(self) -> None:
        if self.ack_policy not in ("all", "listed"):
            raise ConfigError("ack_policy must be all or listed")
        if not isinstance(self.claim_push, bool):
            raise ConfigError("claim_push must be true or false")
        if not isinstance(self.claim_remote, str) or not _REMOTE_RE.fullmatch(self.claim_remote):
            raise ConfigError(f"claim_remote must be a Git remote name, got {self.claim_remote!r}")
        if not isinstance(self.compare_shared_services, bool):
            raise ConfigError("compare_shared_services must be true or false")
        if not self.participants:
            raise ConfigError("participants must be a non-empty sequence")
        seen: set[str] = set()
        for participant in self.participants:
            if not isinstance(participant, str) or not PARTICIPANT_RE.fullmatch(participant):
                raise ConfigError(f"invalid participant name: {participant!r}")
            if participant in seen:
                raise ConfigError(f"duplicate participant name: {participant!r}")
            seen.add(participant)
        if self.default_participant is not None and self.default_participant not in seen:
            raise ConfigError(
                f"default_participant {self.default_participant!r} is not in participants"
            )
        if not is_strict_int(self.max_sync_age_s) or self.max_sync_age_s < 0:
            raise ConfigError("max_sync_age_s must be a non-negative integer")
        if not self.kinds:
            raise ConfigError("kinds must be a non-empty sequence")
        seen_kinds: set[str] = set()
        for kind in self.kinds:
            if not isinstance(kind, str) or not PARTICIPANT_RE.fullmatch(kind):
                raise ConfigError(f"invalid operation kind: {kind!r}")
            if kind in seen_kinds:
                raise ConfigError(f"duplicate operation kind: {kind!r}")
            seen_kinds.add(kind)
        seen_req_auth: set[str] = set()
        for kind in self.require_auth_kinds:
            if not isinstance(kind, str) or kind not in seen_kinds:
                raise ConfigError(f"require_auth_kinds entry {kind!r} is not in kinds")
            if kind in seen_req_auth:
                raise ConfigError(f"duplicate require_auth_kinds entry: {kind!r}")
            seen_req_auth.add(kind)
        for kind, reqs in self.prerequisites.items():
            if kind not in seen_kinds:
                raise ConfigError(f"prerequisites key {kind!r} is not in kinds")
            if not isinstance(reqs, dict):
                raise ConfigError(f"prerequisites.{kind} must be a mapping")
            for req_key, req_val in reqs.items():
                if not isinstance(req_key, str) or not req_key.strip():
                    raise ConfigError(f"prerequisites.{kind} has an invalid key: {req_key!r}")
                if not _is_prereq_scalar(req_val):
                    raise ConfigError(
                        f"prerequisites.{kind}.{req_key} must be a string, integer, boolean, or null"
                    )
        for number, guard in enumerate(self.guards, start=1):
            if not isinstance(guard, Guard):
                raise ConfigError(f"guard {number}: must be a Guard")
            if guard.kind not in seen_kinds:
                raise ConfigError(f"guard {number}: kind {guard.kind!r} is not in kinds")


def is_strict_int(value: Any) -> bool:
    """Return True if ``value`` is an ``int`` and not a ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: Any) -> bool:
    """Return True if ``value`` is a finite ``int`` or ``float`` and not a ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_prereq_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, bool)) or is_strict_int(value)


def _prereq_matches(actual: Any, expected: Any) -> bool:
    if expected is None:
        return actual is None
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if is_strict_int(expected):
        return is_strict_int(actual) and actual == expected
    return type(actual) is type(expected) and actual == expected


def _local_datetime(value: str, zone: ZoneInfo) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    return datetime.fromisoformat(text).astimezone(zone)


def valid_operation_id(value: str) -> bool:
    """Check the operation ID shape and its UTC calendar date."""
    if not ID_RE.fullmatch(value):
        return False
    # Both the prefix and the slug may themselves contain date-like tokens.
    # Try each split that leaves a legal prefix and slug, including adjacent dates.
    for match in re.finditer(r"-([0-9]{8})(?=-[a-z0-9][a-z0-9-]{1,40}\Z)", value):
        if not 2 <= match.start() <= 32:
            continue
        day = match[1]
        try:
            datetime(int(day[:4]), int(day[4:6]), int(day[6:]))
        except ValueError:
            continue
        return True
    return False


def _validate_local_time(planned: dict[str, Any], errs: list[str]) -> None:
    local = planned.get("local")
    if "local" in planned:
        if not isinstance(local, str) or not _LOCAL_DATETIME_RE.fullmatch(local):
            errs.append("planned.local must be a valid ISO-8601 date-time string")
        if "timezone" not in planned:
            errs.append("planned.timezone is required when planned.local is set")
    if "timezone" not in planned:
        return
    name = planned["timezone"]
    try:
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        errs.append("planned.timezone must be an available IANA time-zone name")
        return

    utc = planned.get("utc")
    if parse_timestamp(utc) is None:
        return
    try:
        expected = _local_datetime(utc, zone)
        if not isinstance(local, str) or not _LOCAL_DATETIME_RE.fullmatch(local):
            return
        text = local[:-1] + "+00:00" if local.endswith(("Z", "z")) else local
        actual = datetime.fromisoformat(text)
    except (ValueError, OverflowError, OSError):
        errs.append("planned.local is invalid or outside the supported timezone range")
        return
    if (actual.replace(tzinfo=None) != expected.replace(tzinfo=None)
            or (actual.tzinfo is not None and actual.utcoffset() != expected.utcoffset())):
        errs.append("planned.local does not match planned.utc and planned.timezone")


PLAN_DIGEST_VERSION = 1
"""Version of the canonical form hashed by :func:`plan_digest`. Approvals record it, and a record
with another version is refused, so a later change to the canonical form cannot be mistaken for a
matching approval. A record without the field is read as version 1."""


def plan_digest(operation: dict[str, Any]) -> str:
    """Return the SHA-256 digest of the immutable fields reviewed for an operation."""
    fields = (
        "id", "owner", "kind", "title", "services", "impact", "impact_scope", "planned",
        "conflicts_with", "backup", "prerequisites", "requires_ack_from", "commit", "rollback",
    )
    plan = {field: operation[field] for field in fields if field in operation}
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _approval_plan_error(approval: dict[str, Any], expected: str | None) -> str | None:
    if "plan_digest" not in approval:
        return "missing plan digest; record a new approval"
    if approval.get("plan_digest_version", PLAN_DIGEST_VERSION) != PLAN_DIGEST_VERSION:
        return "unsupported plan digest version; record a new approval"
    if expected is None or approval["plan_digest"] != expected:
        return "stale plan digest; record a new approval"
    return None


def _required_ackers(
    operation: dict[str, Any], config: LedgerConfig | None, require_ack: bool | None = None,
) -> list[str] | None:
    shared = operation.get("impact_scope") == "shared"
    if require_ack is False and not shared:
        return []
    raw = operation.get("requires_ack_from")
    listed = list(dict.fromkeys(p for p in raw if isinstance(p, str))) if isinstance(raw, list) else []
    if listed and (not shared or (config is not None and config.ack_policy == "listed")):
        return listed
    if shared or require_ack is True:
        if config is None:
            return None
        peers = [p for p in config.participants if p != operation.get("owner")]
        return peers if peers or require_ack is not True else None
    return []


def _has_non_finite_float(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite_float(v) for v in value)
    return False


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant not allowed: {token!r}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _open_regular(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def load_json(path: str | Path) -> Any:
    """Read and parse a strict RFC 8259 UTF-8 JSON file (no NaN/Infinity, no duplicate keys)."""
    with open(path, encoding="utf-8", opener=_open_regular) as fh:
        return json.load(
            fh,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )


def load_schema(name: str) -> dict[str, Any]:
    """Load one of the bundled JSON Schema documents by short name.

    Valid names are ``operation``, ``ack``, ``auth``, ``heartbeat``, and ``evidence``.
    """
    if name not in _SCHEMA_NAMES:
        raise ValueError(f"unknown schema name {name!r}; expected one of {sorted(_SCHEMA_NAMES)}")
    resource = importlib.resources.files("coordledger.schema").joinpath(f"{name}.schema.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def _parse_timestamp_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not _RFC3339_RE.fullmatch(value):
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def parse_timestamp(value: Any) -> float | None:
    """Parse a strict RFC 3339 date-time string with an explicit timezone offset into UTC epoch seconds.

    Returns ``None`` for non-strings, surrounding whitespace, date-only strings, naive timestamps,
    non-RFC-3339 ISO variants, or malformed values.
    """
    dt = _parse_timestamp_datetime(value)
    if dt is None:
        return None
    try:
        ts = dt.timestamp()
    except (ValueError, OverflowError):
        return None
    return ts if math.isfinite(ts) else None


def _parse_guards(raw: Any) -> tuple[Guard, ...]:
    if not isinstance(raw, list):
        raise ConfigError("guard must be a list of tables, each written as [[guard]]")
    guards: list[Guard] = []
    for number, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"guard {number}: must be a table with kind and pattern")
        unknown = sorted(set(entry) - _GUARD_FIELDS)
        if unknown:
            raise ConfigError(f"guard {number}: unknown key(s): {', '.join(unknown)}")
        missing = sorted(_GUARD_FIELDS - set(entry))
        if missing:
            raise ConfigError(f"guard {number}: missing {' and '.join(missing)}")
        try:
            guards.append(Guard(kind=entry["kind"], pattern=entry["pattern"]))
        except ConfigError as exc:
            raise ConfigError(f"guard {number}: {exc}") from exc
    return tuple(guards)


def parse_config(raw: Any) -> LedgerConfig:
    """Validate and construct a :class:`LedgerConfig` from a parsed TOML or JSON mapping."""
    if not isinstance(raw, dict):
        raise ConfigError("configuration root must be a table/object")
    unknown = sorted(set(raw.keys()) - _CONFIG_FIELDS)
    if unknown:
        raise ConfigError(f"unknown configuration key(s): {', '.join(unknown)}")

    if "schema_version" in raw:
        sv = raw["schema_version"]
        if not is_strict_int(sv) or sv != SCHEMA_VERSION:
            raise ConfigError(f"schema_version must be integer {SCHEMA_VERSION}")

    participants_raw = raw.get("participants")
    if not isinstance(participants_raw, list) or not participants_raw:
        raise ConfigError("participants must be a non-empty list of participant names")
    if not all(isinstance(p, str) for p in participants_raw):
        raise ConfigError("every entry in participants must be a string")

    default_participant = raw.get("default_participant")
    if default_participant is not None and not isinstance(default_participant, str):
        raise ConfigError("default_participant must be a string")

    max_sync_age_s = raw.get("max_sync_age_s", DEFAULT_MAX_SYNC_AGE_S)
    if not is_strict_int(max_sync_age_s) or max_sync_age_s < 0:
        raise ConfigError("max_sync_age_s must be a non-negative integer")

    kinds_raw = raw.get("kinds")
    if kinds_raw is None:
        kinds: tuple[str, ...] = DEFAULT_KINDS
    else:
        if not isinstance(kinds_raw, list) or not kinds_raw or not all(isinstance(k, str) for k in kinds_raw):
            raise ConfigError("kinds must be a non-empty list of strings")
        kinds = tuple(kinds_raw)

    req_auth_raw = raw.get("require_auth_kinds")
    if req_auth_raw is None:
        require_auth_kinds: tuple[str, ...] = tuple(k for k in DEFAULT_REQUIRE_AUTH_KINDS if k in kinds)
    else:
        if not isinstance(req_auth_raw, list) or not all(isinstance(k, str) for k in req_auth_raw):
            raise ConfigError("require_auth_kinds must be a list of strings")
        require_auth_kinds = tuple(req_auth_raw)

    prereqs_raw = raw.get("prerequisites", {})
    if not isinstance(prereqs_raw, dict):
        raise ConfigError("prerequisites must be a mapping of kind -> prerequisite map")
    prereqs: dict[str, dict[str, Any]] = {}
    for kind, mapping in prereqs_raw.items():
        if not isinstance(kind, str) or not isinstance(mapping, dict):
            raise ConfigError("each prerequisites entry must map a kind name to a key/value object")
        prereqs[kind] = dict(mapping)

    return LedgerConfig(
        participants=tuple(participants_raw),
        default_participant=default_participant,
        max_sync_age_s=max_sync_age_s,
        kinds=kinds,
        require_auth_kinds=require_auth_kinds,
        prerequisites=prereqs,
        ack_policy=raw.get("ack_policy", "all"),
        claim_push=raw.get("claim_push", False),
        claim_remote=raw.get("claim_remote", "origin"),
        compare_shared_services=raw.get("compare_shared_services", False),
        guards=_parse_guards(raw.get("guard", [])),
    )


def load_config(ledger_root: str | Path, config_path: str | Path | None = None) -> LedgerConfig:
    """Load ``coordledger.toml`` or ``coordledger.json`` from ``ledger_root`` (or an explicit path)."""
    root = Path(ledger_root)
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
    else:
        toml_path = root / "coordledger.toml"
        json_path = root / "coordledger.json"
        for candidate in (toml_path, json_path):
            if candidate.is_symlink():
                raise ConfigError(f"symlink config not allowed inside ledger: {candidate.name}")
        if toml_path.is_file() and json_path.is_file():
            raise ConfigError(
                f"both {toml_path.name} and {json_path.name} exist in {root}; "
                "keep only one, with or without --config"
            )
        if toml_path.is_file():
            path = toml_path
        elif json_path.is_file():
            path = json_path
        else:
            raise ConfigError(
                f"no coordledger.toml or coordledger.json found in {root} (run 'coordledger init')"
            )
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ConfigError(f"config path escapes ledger root: {path.name}") from exc

    try:
        suffix = path.suffix.lower()
        if suffix == ".toml":
            with open(path, "rb", opener=_open_regular) as fh:
                raw = tomllib.load(fh)
        elif suffix == ".json":
            raw = load_json(path)
        else:
            raise ConfigError(f"unsupported config file extension {path.suffix!r} (use .toml or .json)")
    except (OSError, tomllib.TOMLDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ConfigError(f"failed to parse config {path}: {exc}") from exc

    config = parse_config(raw)
    if config_path is not None and any(
        (root / name).exists() or (root / name).is_symlink()
        for name in ("coordledger.toml", "coordledger.json")
    ):
        problems = config_weakens(load_config(root), config)
        if problems:
            raise ConfigError(
                f"--config {path} is weaker than the ledger's own config: {'; '.join(problems)}"
            )
    return config


def config_weakens(ledger: LedgerConfig, other: LedgerConfig) -> list[str]:
    """List the ways ``other`` would let the gate pass where the ledger's own ``ledger`` config would not."""
    problems: list[str] = []
    dropped = [k for k in ledger.require_auth_kinds if k not in other.require_auth_kinds]
    if dropped:
        problems.append(f"drops require_auth_kinds {', '.join(dropped)}")
    missing = [p for p in ledger.participants if p not in other.participants]
    if missing:
        problems.append(f"drops participants {', '.join(missing)}")
    added = [p for p in other.participants if p not in ledger.participants]
    if added:
        # An extra participant can be named in requires_ack_from and then ack as itself.
        problems.append(f"adds participants {', '.join(added)}")
    added_kinds = [k for k in other.kinds if k not in ledger.kinds]
    if added_kinds:
        problems.append(f"adds kinds {', '.join(added_kinds)}")
    if other.max_sync_age_s > ledger.max_sync_age_s:
        problems.append(
            f"raises max_sync_age_s from {ledger.max_sync_age_s} to {other.max_sync_age_s}"
        )
    if ledger.ack_policy == "all" and other.ack_policy != "all":
        problems.append(f"changes ack_policy from all to {other.ack_policy}")
    for kind, wanted in ledger.prerequisites.items():
        have = other.prerequisites.get(kind, {})
        for key, value in wanted.items():
            # The gate matches types strictly, and in Python True == 1.
            if key not in have or not _prereq_matches(have[key], value):
                problems.append(f"drops or changes prerequisite {kind}.{key}")
    if other.default_participant != ledger.default_participant:
        # The gate checks the heartbeat of the default participant when no --as is given, so a
        # different default can make the gate read a fresher heartbeat than the ledger's own.
        problems.append(
            f"changes default_participant from {ledger.default_participant!r} "
            f"to {other.default_participant!r}"
        )
    if ledger.claim_push and not other.claim_push:
        problems.append("turns off claim_push")
    elif ledger.claim_push and other.claim_remote != ledger.claim_remote:
        problems.append(f"changes claim_remote from {ledger.claim_remote} to {other.claim_remote}")
    if other.compare_shared_services and not ledger.compare_shared_services:
        # With the comparison on, a shared operation conflicts only on the services both name,
        # so the gate can pass where the ledger's own config would refuse.
        problems.append("turns on compare_shared_services")
    for number, guard in enumerate(ledger.guards, start=1):
        if guard not in other.guards:
            problems.append(f"drops or changes guard {number} ({guard.kind})")
    return problems


def _check_unknown_keys(
    obj: dict[str, Any], allowed: frozenset[str], errs: list[str], prefix: str = ""
) -> None:
    extra = sorted(set(obj.keys()) - allowed)
    if extra:
        label = f"{prefix}." if prefix else ""
        errs.append(f"unexpected {label}field(s): {', '.join(extra)}")


def _req_type(obj: dict[str, Any], errs: list[str], key: str, typ: type) -> None:
    if key not in obj:
        errs.append(f"missing {key}")
    elif not isinstance(obj[key], typ):
        errs.append(f"{key} must be {typ.__name__}")


def _validate_embedded_evidence(ev: Any, errs: list[str]) -> None:
    if not isinstance(ev, dict):
        errs.append("evidence must be an object")
        return
    _check_unknown_keys(ev, _EMBEDDED_EVIDENCE_FIELDS, errs, prefix="evidence")
    if "at" in ev and parse_timestamp(ev["at"]) is None:
        errs.append("evidence.at must be an ISO-8601 timestamp with timezone")
    if "result" in ev and ev["result"] is not None and ev["result"] not in EVIDENCE_RESULTS:
        errs.append(f"evidence.result must be one of {EVIDENCE_RESULTS} or null")
    if "service_health" in ev:
        if not isinstance(ev["service_health"], dict):
            errs.append("evidence.service_health must be an object")
        elif _has_non_finite_float(ev["service_health"]):
            errs.append("evidence.service_health must not contain NaN or Infinity")
    if "recovery_verified" in ev and ev["recovery_verified"] is not None and not isinstance(
        ev["recovery_verified"], bool
    ):
        errs.append("evidence.recovery_verified must be boolean or null")
    if "report_paths" in ev and (
        not isinstance(ev["report_paths"], list)
        or not all(isinstance(p, str) for p in ev["report_paths"])
    ):
        errs.append("evidence.report_paths must be a list of strings")
    if "notes" in ev and not isinstance(ev["notes"], str):
        errs.append("evidence.notes must be a string")


def validate_operation(obj: Any, config: LedgerConfig | None = None) -> list[str]:
    """Validate an operation record against the coordledger schema and ledger configuration.

    Returns a list of human-readable error strings (empty if valid).
    """
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["not an object"]

    _check_unknown_keys(obj, _OPERATION_FIELDS, errs)

    sv = obj.get("schema_version")
    if not is_strict_int(sv) or sv != SCHEMA_VERSION:
        errs.append(f"schema_version must be integer {SCHEMA_VERSION}")

    for key, typ in (
        ("id", str),
        ("owner", str),
        ("kind", str),
        ("title", str),
        ("services", list),
        ("impact_scope", str),
        ("planned", dict),
        ("status", str),
        ("commit", str),
        ("backup", dict),
        ("rollback", str),
        ("prerequisites", dict),
        ("created_at", str),
        ("updated_at", str),
    ):
        _req_type(obj, errs, key, typ)

    op_id = obj.get("id")
    if isinstance(op_id, str) and not valid_operation_id(op_id):
        errs.append("id must match <prefix>-<YYYYMMDD>-<slug>")

    owner = obj.get("owner")
    if isinstance(owner, str):
        if not PARTICIPANT_RE.fullmatch(owner):
            errs.append("owner is not a valid participant identifier")
        elif config is not None and owner not in config.participants:
            errs.append(f"owner {owner!r} is not in configured participants")

    allowed_kinds = config.kinds if config is not None else DEFAULT_KINDS
    kind = obj.get("kind")
    if isinstance(kind, str) and kind not in allowed_kinds:
        errs.append(f"kind {kind!r} is not allowed (expected one of {', '.join(allowed_kinds)})")

    title = obj.get("title")
    if isinstance(title, str) and (len(title.strip()) < 3 or len(title) > 200):
        errs.append("title must be between 3 and 200 characters")

    services = obj.get("services")
    if isinstance(services, list) and not all(isinstance(s, str) for s in services):
        errs.append("services must contain only strings")

    impact_scope = obj.get("impact_scope")
    if isinstance(impact_scope, str) and impact_scope not in SCOPES:
        errs.append("impact_scope must be own_project or shared")

    if "impact" in obj and not isinstance(obj["impact"], str):
        errs.append("impact must be a string")

    status = obj.get("status")
    if isinstance(status, str) and status not in STATUSES:
        errs.append("status invalid")

    commit = obj.get("commit")
    if isinstance(commit, str) and not COMMIT_RE.fullmatch(commit):
        errs.append("commit must be a 7-40 hex git SHA or 'n/a'")

    rollback = obj.get("rollback")
    if isinstance(rollback, str) and len(rollback.strip()) < 3:
        errs.append("rollback must explain how to undo (at least 3 characters)")

    if isinstance(obj.get("created_at"), str) and parse_timestamp(obj["created_at"]) is None:
        errs.append("created_at must be an ISO-8601 timestamp with timezone")
    if isinstance(obj.get("updated_at"), str) and parse_timestamp(obj["updated_at"]) is None:
        errs.append("updated_at must be an ISO-8601 timestamp with timezone")

    planned = obj.get("planned")
    if isinstance(planned, dict):
        _check_unknown_keys(planned, _PLANNED_FIELDS, errs, prefix="planned")
        for key in ("utc", "window_s"):
            if key not in planned:
                errs.append(f"planned.{key} missing")
        if "utc" in planned and parse_timestamp(planned["utc"]) is None:
            errs.append("planned.utc must be an ISO-8601 timestamp with timezone")
        if "window_s" in planned:
            window_s = planned["window_s"]
            if not is_strict_int(window_s):
                errs.append("planned.window_s must be an integer (seconds, not boolean)")
            elif not (0 <= window_s <= MAX_WINDOW_S):
                errs.append(f"planned.window_s must be between 0 and {MAX_WINDOW_S}")
        _validate_local_time(planned, errs)

    if "requires_ack_from" in obj:
        req_ack = obj["requires_ack_from"]
        if not isinstance(req_ack, list) or not all(isinstance(p, str) for p in req_ack):
            errs.append("requires_ack_from must be a list of participant strings")
        else:
            seen_req: set[str] = set()
            for p in req_ack:
                if not PARTICIPANT_RE.fullmatch(p):
                    errs.append(f"requires_ack_from contains invalid participant {p!r}")
                elif config is not None and p not in config.participants:
                    errs.append(f"requires_ack_from participant {p!r} is not configured")
                if isinstance(owner, str) and p == owner:
                    errs.append("requires_ack_from must not include the operation owner")
                if p in seen_req:
                    errs.append(f"requires_ack_from contains duplicate participant {p!r}")
                else:
                    seen_req.add(p)

    if "conflicts_with" in obj:
        cw = obj["conflicts_with"]
        if not isinstance(cw, list) or not all(isinstance(x, str) and valid_operation_id(x) for x in cw):
            errs.append("conflicts_with must be a list of valid operation IDs")
        elif len(set(cw)) != len(cw):
            errs.append("conflicts_with must not contain duplicate operation IDs")

    prereqs = obj.get("prerequisites")
    if isinstance(prereqs, dict):
        for k, v in prereqs.items():
            if not isinstance(k, str) or not k.strip():
                errs.append("prerequisites keys must be non-empty strings")
            elif not _is_prereq_scalar(v):
                errs.append(f"prerequisites.{k} must be a string, integer, boolean, or null")

    backup = obj.get("backup")
    if isinstance(backup, dict):
        _check_unknown_keys(backup, _BACKUP_FIELDS, errs, prefix="backup")
        if not isinstance(backup.get("ready"), bool):
            errs.append("backup.ready must be true or false")
        if "detail" in backup and not isinstance(backup["detail"], str):
            errs.append("backup.detail must be a string")

    if "evidence" in obj:
        _validate_embedded_evidence(obj["evidence"], errs)

    if "holder" in obj:
        from coordledger.holder import validate_holder  # holder imports this module

        validate_holder(obj["holder"], owner, errs)

    return errs


def _check_plan_digest_version(obj: dict[str, Any], errs: list[str]) -> None:
    if "plan_digest_version" not in obj:
        return
    version = obj["plan_digest_version"]
    if not is_strict_int(version) or version < 1:
        errs.append("plan_digest_version must be a positive integer")
    elif "plan_digest" not in obj:
        errs.append("plan_digest_version requires plan_digest")


def validate_ack(obj: Any, config: LedgerConfig | None = None) -> list[str]:
    """Validate an acknowledgment record (``ack/<operation-id>.<acker>.json``)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["not an object"]

    _check_unknown_keys(obj, _ACK_FIELDS, errs)
    digest = obj.get("plan_digest")
    if "plan_digest" in obj and (not isinstance(digest, str) or not PLAN_DIGEST_RE.fullmatch(digest)):
        errs.append("plan_digest must be a lowercase SHA-256 hex digest")
    _check_plan_digest_version(obj, errs)


    sv = obj.get("schema_version")
    if not is_strict_int(sv) or sv != SCHEMA_VERSION:
        errs.append(f"schema_version must be integer {SCHEMA_VERSION}")

    _req_type(obj, errs, "operation_id", str)
    op_id = obj.get("operation_id")
    if isinstance(op_id, str) and not valid_operation_id(op_id):
        errs.append("operation_id must match <prefix>-<YYYYMMDD>-<slug>")

    _req_type(obj, errs, "acker", str)
    acker = obj.get("acker")
    if isinstance(acker, str):
        if not PARTICIPANT_RE.fullmatch(acker):
            errs.append("acker is not a valid participant identifier")
        elif config is not None and acker not in config.participants:
            errs.append(f"acker {acker!r} is not in configured participants")

    if not isinstance(obj.get("ack"), bool):
        errs.append("ack must be true or false")

    _req_type(obj, errs, "at", str)
    if isinstance(obj.get("at"), str) and parse_timestamp(obj["at"]) is None:
        errs.append("at must be an ISO-8601 timestamp with timezone")

    if "conflict" in obj and obj["conflict"] is not None and not isinstance(obj["conflict"], str):
        errs.append("conflict must be a string or null")
    elif isinstance(obj.get("conflict"), str) and not obj["conflict"].strip():
        errs.append("conflict must not be blank")

    if "seen_commit" in obj:
        sc = obj["seen_commit"]
        if not isinstance(sc, str) or not HEX_COMMIT_RE.fullmatch(sc):
            errs.append("seen_commit must be a 7-40 hex git SHA")

    if "notes" in obj and not isinstance(obj["notes"], str):
        errs.append("notes must be a string")

    return errs


def validate_auth(obj: Any) -> list[str]:
    """Validate a human authorization record (``auth/<operation-id>.json``)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["not an object"]

    _check_unknown_keys(obj, _AUTH_FIELDS, errs)
    digest = obj.get("plan_digest")
    if "plan_digest" in obj and (not isinstance(digest, str) or not PLAN_DIGEST_RE.fullmatch(digest)):
        errs.append("plan_digest must be a lowercase SHA-256 hex digest")
    _check_plan_digest_version(obj, errs)


    sv = obj.get("schema_version")
    if not is_strict_int(sv) or sv != SCHEMA_VERSION:
        errs.append(f"schema_version must be integer {SCHEMA_VERSION}")

    _req_type(obj, errs, "operation_id", str)
    op_id = obj.get("operation_id")
    if isinstance(op_id, str) and not valid_operation_id(op_id):
        errs.append("operation_id must match <prefix>-<YYYYMMDD>-<slug>")

    if not isinstance(obj.get("owner_authorized"), bool):
        errs.append("owner_authorized must be true or false")

    _req_type(obj, errs, "by", str)
    if isinstance(obj.get("by"), str) and not obj["by"].strip():
        errs.append("by must be a non-empty string")

    _req_type(obj, errs, "at", str)
    if isinstance(obj.get("at"), str) and parse_timestamp(obj["at"]) is None:
        errs.append("at must be an ISO-8601 timestamp with timezone")

    if "channel" in obj and not isinstance(obj["channel"], str):
        errs.append("channel must be a string")

    if "notes" in obj and not isinstance(obj["notes"], str):
        errs.append("notes must be a string")

    return errs


def validate_heartbeat(obj: Any, config: LedgerConfig | None = None) -> list[str]:
    """Validate a participant heartbeat record (``status/<participant>.json``)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["not an object"]

    _check_unknown_keys(obj, _HEARTBEAT_FIELDS, errs)

    sv = obj.get("schema_version")
    if not is_strict_int(sv) or sv != SCHEMA_VERSION:
        errs.append(f"schema_version must be integer {SCHEMA_VERSION}")

    _req_type(obj, errs, "participant", str)
    participant = obj.get("participant")
    if isinstance(participant, str):
        if not PARTICIPANT_RE.fullmatch(participant):
            errs.append("participant is not a valid participant identifier")
        elif config is not None and participant not in config.participants:
            errs.append(f"participant {participant!r} is not in configured participants")

    _req_type(obj, errs, "at", str)
    if isinstance(obj.get("at"), str) and parse_timestamp(obj["at"]) is None:
        errs.append("at must be an ISO-8601 timestamp with timezone")

    if "sync_ok" in obj and not isinstance(obj["sync_ok"], bool):
        errs.append("sync_ok must be true or false")

    if "commit" in obj:
        commit = obj["commit"]
        if not isinstance(commit, str) or not HEX_COMMIT_RE.fullmatch(commit):
            errs.append("commit must be a 7-40 hex git SHA")

    if "note" in obj and not isinstance(obj["note"], str):
        errs.append("note must be a string")

    return errs


def validate_evidence(obj: Any) -> list[str]:
    """Validate a standalone evidence record (``evidence/<operation-id>.json``)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["not an object"]

    _check_unknown_keys(obj, _EVIDENCE_FIELDS, errs)

    sv = obj.get("schema_version")
    if not is_strict_int(sv) or sv != SCHEMA_VERSION:
        errs.append(f"schema_version must be integer {SCHEMA_VERSION}")

    _req_type(obj, errs, "operation_id", str)
    op_id = obj.get("operation_id")
    if isinstance(op_id, str) and not valid_operation_id(op_id):
        errs.append("operation_id must match <prefix>-<YYYYMMDD>-<slug>")

    _req_type(obj, errs, "at", str)
    if isinstance(obj.get("at"), str) and parse_timestamp(obj["at"]) is None:
        errs.append("at must be an ISO-8601 timestamp with timezone")

    _req_type(obj, errs, "result", str)
    if isinstance(obj.get("result"), str) and obj["result"] not in EVIDENCE_RESULTS:
        errs.append(f"result must be one of {', '.join(EVIDENCE_RESULTS)}")

    if "service_health" in obj:
        if not isinstance(obj["service_health"], dict):
            errs.append("service_health must be an object")
        elif _has_non_finite_float(obj["service_health"]):
            errs.append("service_health must not contain NaN or Infinity")

    if "recovery_verified" in obj and obj["recovery_verified"] is not None and not isinstance(
        obj["recovery_verified"], bool
    ):
        errs.append("recovery_verified must be true, false, or null")

    if "report_paths" in obj and (
        not isinstance(obj["report_paths"], list)
        or not all(isinstance(p, str) for p in obj["report_paths"])
    ):
        errs.append("report_paths must be a list of strings")

    if "notes" in obj and not isinstance(obj["notes"], str):
        errs.append("notes must be a string")

    return errs


def _format_seconds(value: float) -> str:
    """Format a non-negative duration in seconds without truncating fractional seconds to 0."""
    if value == int(value):
        return f"{int(value)}s"
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    if text == "0" and value > 0:
        return f"{value:.6g}s"
    return f"{text}s"


def _extract_conflicts_with(record: dict[str, Any]) -> tuple[set[str], bool]:
    """Return ``(id_set, valid)`` for a record's optional ``conflicts_with`` field."""
    raw = record.get("conflicts_with")
    if raw is None:
        return set(), True
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return set(raw), True
    return set(), False


def _planned_window(record: dict[str, Any]) -> tuple[float, float] | None:
    """Return a record's planned ``(start, end)`` in epoch seconds, or ``None`` if unreadable."""
    planned = record.get("planned")
    if not isinstance(planned, dict):
        return None
    start = parse_timestamp(planned.get("utc"))
    window = planned.get("window_s")
    if start is None or not is_strict_int(window) or not 0 <= window <= MAX_WINDOW_S:
        return None
    end = start + window
    return (start, end) if math.isfinite(end) else None


def _is_overrunning(record: dict[str, Any], now: float) -> bool:
    """Tell whether ``record`` is still active although its planned window has ended."""
    window = _planned_window(record)
    return record.get("status") in ACTIVE_STATUSES and window is not None and window[1] < now


def _shared_windows_overlap(op_a: dict[str, Any], op_b: dict[str, Any], now: float) -> bool:
    """Tell whether two operations, one of them shared, may run at the same time.

    The gate and ``validate`` both use this rule. An operation that is still active after its
    planned window has not ended, so its window counts as open until ``now``. A window that
    cannot be read overlaps everything (fail closed).
    """
    win_a, win_b = _planned_window(op_a), _planned_window(op_b)
    if win_a is None or win_b is None:
        return True
    end_a = now if _is_overrunning(op_a, now) else win_a[1]
    end_b = now if _is_overrunning(op_b, now) else win_b[1]
    return win_a[0] <= end_b and win_b[0] <= end_a


def _shared_pair_conflict(
    op_a: dict[str, Any],
    op_b: dict[str, Any],
    now: float,
    config: LedgerConfig | None = None,
) -> tuple[bool, str | None]:
    """Decide whether two operations, at least one with ``shared`` impact, may run together.

    Returns ``(conflict, service)``. ``service`` names the service both operations list when the
    comparison is on and the conflict comes from it, else ``None``. Without the setting, or when
    either operation has an empty or missing ``services`` list, a shared operation stops
    everything in the window (fail closed).
    """
    if not _shared_windows_overlap(op_a, op_b, now):
        return (False, None)
    if config is not None and config.compare_shared_services:
        services_a = op_a.get("services")
        services_b = op_b.get("services")
        # Only non-blank string entries name a service; a blank name names nothing, so a
        # side left without any named service falls through to the fail-closed answer.
        listed_a = services_a if isinstance(services_a, list) else []
        listed_b = services_b if isinstance(services_b, list) else []
        named_a = [s.strip() for s in listed_a if isinstance(s, str) and s.strip()]
        named_b = [s.strip() for s in listed_b if isinstance(s, str) and s.strip()]
        if named_a and named_b:
            # Names are compared without surrounding blanks and without upper or lower case:
            # "api", "api " and "API" are the same service.
            keys_b = {t.casefold() for t in named_b}
            common = sorted({s for s in named_a if s.casefold() in keys_b})
            if not common:
                return (False, None)
            return (True, common[0])
    return (True, None)


def _same_owner_windows_overlap(op_a: dict[str, Any], op_b: dict[str, Any], now: float) -> bool:
    """Tell whether two operations of the same owner overlap in time.

    Informational only: the gate never blocks two operations of one owner, so an unreadable
    window here means "no note", not "fail closed".
    """
    win_a, win_b = _planned_window(op_a), _planned_window(op_b)
    if win_a is None or win_b is None:
        return False
    end_a = now if _is_overrunning(op_a, now) else win_a[1]
    end_b = now if _is_overrunning(op_b, now) else win_b[1]
    return win_a[0] <= end_b and win_b[0] <= end_a


def _record_check(checks: dict[str, bool], name: str, ok: bool) -> None:
    if name in checks:
        raise ValueError(f"duplicate check name: {name}")
    checks[name] = bool(ok)


def evaluate_gate(
    op: Any,
    acks: list[Any],
    auth: Any,
    now: float,
    sync: dict[str, Any] | None,
    *,
    config: LedgerConfig | None = None,
    require_ack: bool | None = None,
    require_auth: bool | None = None,
    max_sync_age_s: int | None = None,
    now_overridden: bool = False,
    other_ops: list[dict[str, Any]] | None = None,
    invalid_ack_errors: list[str] | None = None,
    invalid_op_errors: list[str] | None = None,
    auth_error: str | None = None,
) -> dict[str, Any]:
    """Decide whether an operation may start at ``now`` (UTC epoch seconds).

    Returns ``{"ok": bool, "checks": dict[str, bool], "reasons": list[str]}``.
    Every check must hold; any missing, malformed, or unknown input fails closed.
    """
    checks: dict[str, bool] = {}
    reasons: list[str] = []
    waivers: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        _record_check(checks, name, ok)
        if not ok:
            reasons.append(f"{name}: {detail}" if detail else name)

    effective_max_age = (
        max_sync_age_s
        if max_sync_age_s is not None
        else (config.max_sync_age_s if config is not None else DEFAULT_MAX_SYNC_AGE_S)
    )
    if not is_strict_int(effective_max_age) or effective_max_age < 0:
        check("config_valid", False, "max_sync_age_s must be a non-negative integer")
        return {"ok": False, "checks": checks, "reasons": reasons}

    if now_overridden:
        waivers.append(f"clock: --now {now} (evaluated at the given time, not the current one)")
    if max_sync_age_s is not None:
        default_max_age = config.max_sync_age_s if config is not None else DEFAULT_MAX_SYNC_AGE_S
        if effective_max_age != default_max_age:
            waivers.append(
                f"freshness: --max-sync-age-s {effective_max_age} (ledger policy allows {default_max_age}s)"
            )

    if not is_strict_number(now):
        check("clock_valid", False, "now must be a finite epoch timestamp (not boolean)")
        return {"ok": False, "checks": checks, "reasons": reasons}

    op_errors = validate_operation(op, config=config)
    check("schema_valid", not op_errors, "; ".join(op_errors))

    if not isinstance(op, dict):
        return {"ok": False, "checks": checks, "reasons": reasons}

    digest = plan_digest(op) if not op_errors else None
    check("status_runnable", op.get("status") in RUNNABLE_STATUS, f"status={op.get('status')}")

    if not isinstance(sync, dict) or sync.get("ok") is not True:
        reason = (
            str(sync.get("reason"))
            if isinstance(sync, dict) and sync.get("reason")
            else "no healthy coordination sync on record"
        )
        check("sync_healthy", False, reason)
        check("sync_fresh", False, "coordination clone freshness unknown")
    else:
        fetched_at = sync.get("fetched_at")
        if not is_strict_number(fetched_at):
            check("sync_healthy", False, "sync.fetched_at is missing or invalid")
            check("sync_fresh", False, "coordination clone freshness unknown")
        else:
            check("sync_healthy", True)
            if sync.get("source") == "cli:--synced-at":
                waivers.append(
                    f"freshness: --synced-at {fetched_at} (stands in for a missing heartbeat record)"
                )
            age = float(now) - float(fetched_at)
            if not math.isfinite(age):
                check("sync_fresh", False, "sync age overflow (non-finite difference)")
            elif age < 0:
                check(
                    "sync_fresh",
                    False,
                    f"sync timestamp is {_format_seconds(abs(age))} in the future",
                )
            else:
                check(
                    "sync_fresh",
                    age <= effective_max_age,
                    f"clone {_format_seconds(age)} old (max {effective_max_age}s)",
                )

    planned = op.get("planned")
    planned_dict = planned if isinstance(planned, dict) else {}
    start = parse_timestamp(planned_dict.get("utc"))
    raw_window = planned_dict.get("window_s")
    window = raw_window if is_strict_int(raw_window) and 0 <= raw_window <= MAX_WINDOW_S else None
    if start is None or window is None:
        check("within_window", False, "planned time or window missing/invalid")
    else:
        end = start + window
        if not math.isfinite(end):
            check("within_window", False, "planned window end overflow")
        else:
            check(
                "within_window",
                start <= float(now) <= end,
                f"now outside [{planned_dict.get('utc')}, +{window}s]",
            )

    backup = op.get("backup")
    backup_dict = backup if isinstance(backup, dict) else {}
    check("backup_ready", backup_dict.get("ready") is True, "backup.ready is not true")

    rollback = op.get("rollback")
    check("rollback_present", isinstance(rollback, str) and len(rollback.strip()) >= 3)

    kind = op.get("kind")
    kind_prereqs = config.prerequisites.get(kind, {}) if config is not None and isinstance(kind, str) else {}
    if kind_prereqs:
        prereq_values = op.get("prerequisites")
        prereq_dict = prereq_values if isinstance(prereq_values, dict) else {}
        for key, want in kind_prereqs.items():
            if key not in prereq_dict:
                check(f"prereq_{key}", False, f"{key} is missing (need {want!r})")
            else:
                actual = prereq_dict[key]
                check(f"prereq_{key}", _prereq_matches(actual, want), f"{key}={actual!r} (need {want!r})")

    auth_kinds = config.require_auth_kinds if config is not None else DEFAULT_REQUIRE_AUTH_KINDS
    need_auth = (isinstance(kind, str) and kind in auth_kinds) if require_auth is None else require_auth
    if auth_error is not None:
        check("owner_authorized", False, auth_error)
    elif auth is not None:
        auth_errs = validate_auth(auth)
        if auth_errs:
            check("owner_authorized", False, f"invalid authorization record: {'; '.join(auth_errs)}")
        elif auth.get("operation_id") != op.get("id"):
            check("owner_authorized", False, "authorization operation_id does not match")
        elif auth.get("owner_authorized") is not True:
            check("owner_authorized", False, "owner_authorized is false (explicitly revoked)")
        else:
            plan_error = _approval_plan_error(auth, digest)
            check("owner_authorized", plan_error is None, plan_error or "")
    elif need_auth:
        check("owner_authorized", False, "no valid owner authorization on record")
    elif require_auth is False and isinstance(kind, str) and kind in auth_kinds:
        waivers.append("owner_authorized: waived by --no-require-auth (kind requires owner authorization)")

    op_owner = op.get("owner")
    op_id = op.get("id")

    ack_issues: list[str] = list(invalid_ack_errors or [])
    valid_acks: list[dict[str, Any]] = []
    by_acker: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(acks):
        if not isinstance(item, dict):
            ack_issues.append(f"ack[{idx}]: not an object")
            continue
        item_errs = validate_ack(item, config=config)
        if item_errs:
            ack_issues.append(f"ack[{idx}]: {'; '.join(item_errs)}")
            continue
        if item.get("operation_id") != op_id:
            continue
        acker = item.get("acker")
        if acker == op_owner:
            continue
        if isinstance(acker, str):
            if acker in by_acker:
                ack_issues.append(f"duplicate ack records for participant {acker!r}")
                continue
            by_acker[acker] = item
        valid_acks.append(item)

    if ack_issues:
        check("acks_valid", False, "; ".join(ack_issues))

    required_ackers = _required_ackers(op, config, require_ack)
    if require_ack is False and required_ackers == []:
        policy_ackers = _required_ackers(op, config, None)
        if policy_ackers:
            waivers.append(
                f"acks: waived by --no-require-ack (ledger policy asks {', '.join(policy_ackers)})"
            )
    if required_ackers is None:
        check("acks_configured", False, "cannot determine required peers from ledger policy")
        required_ackers = []

    for who in required_ackers:
        ack_rec = by_acker.get(who)
        if ack_rec is None:
            check(f"ack_{who}", False, "missing")
        elif ack_rec.get("ack") is not True:
            check(f"ack_{who}", False, "ack is not true")
        elif isinstance(conflict := ack_rec.get("conflict"), str) and conflict.strip():
            check(f"ack_{who}", False, f"conflict: {conflict}")
        else:
            plan_error = _approval_plan_error(ack_rec, digest)
            check(f"ack_{who}", plan_error is None, plan_error or "")

    conflicts = [
        f"{a.get('acker')}: {a.get('conflict')}"
        for a in valid_acks
        if isinstance(a.get("conflict"), str) and a["conflict"].strip()
    ]
    check("no_conflict", not conflicts, "; ".join(conflicts))

    if invalid_op_errors:
        check("ops_valid", False, "; ".join(invalid_op_errors))

    same_owner_active: list[dict[str, Any]] = []
    if other_ops is not None:
        declared, op_cw_ok = _extract_conflicts_with(op)
        active_conflicts: list[str] = []
        shared_overlaps: list[str] = []
        overrunning: list[str] = []
        conflict_errors: list[str] = []
        if not op_cw_ok:
            conflict_errors.append("operation conflicts_with must be a list of strings")
        for other in other_ops:
            if not isinstance(other, dict):
                conflict_errors.append("other operation record is not a JSON object")
                continue
            other_id = other.get("id")
            if other_id == op_id:
                continue
            other_status = other.get("status")
            if not isinstance(other_status, str) or other_status not in STATUSES:
                conflict_errors.append(f"operation {other_id!r} has invalid status {other_status!r}")
                continue
            if other_status not in ACTIVE_STATUSES:
                continue
            if not isinstance(other_id, str):
                conflict_errors.append("in_progress operation has missing or invalid id")
                continue
            if other.get("owner") == op_owner and _same_owner_windows_overlap(op, other, now):
                planned = other.get("planned")
                same_owner_active.append(
                    {
                        "id": other_id,
                        "status": other_status,
                        "planned_utc": planned.get("utc"),
                        "window_s": planned.get("window_s"),
                    }
                )
            other_declared, other_cw_ok = _extract_conflicts_with(other)
            if not other_cw_ok:
                conflict_errors.append(
                    f"in_progress operation {other_id!r} has malformed conflicts_with"
                )
                continue
            if other_id in declared or op_id in other_declared:
                active_conflicts.append(other_id)
            elif (
                other.get("owner") != op_owner
                and "shared" in (op.get("impact_scope"), other.get("impact_scope"))
            ):
                conflict, service = _shared_pair_conflict(op, other, now, config)
                if conflict:
                    # Nobody declared a conflict, but another participant is already running an
                    # operation and one of the two has shared impact. Block when the windows
                    # overlap (and, with compare_shared_services, on the same service).
                    shared_overlaps.append(f"{other_id} (service {service})" if service else other_id)
                    if _is_overrunning(other, now):
                        overrunning.append(f"{other_id} (owner {other.get('owner')})")
        if declared or active_conflicts or conflict_errors:
            details: list[str] = []
            if active_conflicts:
                details.append(
                    f"conflicting operation(s) active (in_progress or started): "
                    f"{', '.join(sorted(active_conflicts))}"
                )
            details.extend(conflict_errors)
            check(
                "no_active_conflict_op",
                not active_conflicts and not conflict_errors,
                "; ".join(details),
            )

        if shared_overlaps:
            detail = (
                "another participant's operation is active in an overlapping window and one of "
                "the two has shared impact: " + ", ".join(sorted(shared_overlaps))
            )
            if overrunning:
                detail += (
                    "; past its planned window but still marked as active: "
                    + ", ".join(sorted(overrunning))
                    + "; its owner sets the status to done, failed or cancelled once it has ended"
                )
            check("no_shared_overlap", False, detail)

    result: dict[str, Any] = {
        "ok": all(checks.values()) and not reasons,
        "checks": checks,
        "reasons": reasons,
    }
    if same_owner_active:
        result["same_owner_active"] = sorted(same_owner_active, key=lambda n: n["id"])
    if waivers:
        result["waivers"] = waivers
    return result
