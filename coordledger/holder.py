"""Who holds a started operation, and whether that holder is provably gone.

``coordledger start`` records a ``holder`` object in the operation: the participant, the host name,
the kernel's boot id and process-id namespace, the holding process and its start time in clock ticks
since boot, and a random claim id. A claim whose holder crashed stays ``started`` until somebody
cancels it. :func:`assess` says whether a holder is still there, so ``coordledger stale`` can list
abandoned claims and ``release-stale`` can cancel one.

The answer fails closed. A process is checked only when it was named (``--holder-pid`` or
``COORDLEDGER_HOLDER_PID``) and the claim was made under this kernel boot and this process-id
namespace, because a host name does not identify a machine and a process id means something only in
its own namespace. Then the claim is stale when the process is gone or the id now belongs to a
process that started at another tick. In every other case only age counts: no heartbeat and no
status change for longer than the limit, and never before the operation's planned window has ended.
When the evidence is missing or unclear the verdict is ``unknown``, and nothing may be released.
"""

from __future__ import annotations

import os
import re
import socket
import uuid
from collections.abc import Callable
from typing import Any

from coordledger.check import is_strict_int, parse_timestamp

ENV_HOLDER_PID = "COORDLEDGER_HOLDER_PID"
DEFAULT_MAX_AGE_S = 21600
HOLDER_FIELDS = frozenset(
    {"participant", "host", "boot_id", "pid_namespace", "pid", "start_ticks", "claim_id"}
)
CLAIM_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z")
BOOT_ID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
PID_NS_RE = re.compile(r"\Apid:\[[0-9]{1,20}\]\Z")
MAX_HOST_CHARS = 255

LIVE = "live"
RECENT = "recent"
STALE = "stale"
UNKNOWN = "unknown"

#: ``"gone"``, ``"exists"`` or ``"unknown"`` for a process id.
Probe = Callable[[int], str]
#: Start of a process in clock ticks since boot, or ``None`` when it cannot be read.
StartTicks = Callable[[int], int | None]
#: ``(boot id, process-id namespace)`` of this process, either ``None`` when unreadable.
Identity = tuple[str | None, str | None]


def probe_process(pid: int) -> str:
    """Say whether a process id exists in this namespace, without sending it a signal."""
    if pid <= 0 or os.name != "posix":
        return "unknown"  # on Windows, os.kill(pid, 0) sends Ctrl+C instead of asking
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "exists"  # it exists, but belongs to another user
    except OSError:
        return "unknown"
    return "exists"


def process_start_ticks(pid: int) -> int | None:
    """Return when process ``pid`` started, in clock ticks since boot (Linux), else ``None``.

    Ticks since boot do not move when the wall clock is corrected, unlike a time computed from
    ``btime``.
    """
    if pid <= 0:
        return None
    stat_path = os.path.join("/proc", str(int(pid)), "stat")  # an integer only, never a path from a record
    try:
        with open(stat_path, encoding="ascii", errors="replace") as handle:
            stat = handle.read()
    except OSError:
        return None
    # The command name in parentheses can hold spaces; the fields after it are fixed.
    fields = stat.rsplit(")", 1)[-1].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def local_identity() -> Identity:
    """Return this kernel's boot id and this process's pid namespace, ``None`` where unreadable."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as handle:
            boot: str | None = handle.read().strip()
    except OSError:
        boot = None
    try:
        namespace: str | None = os.readlink("/proc/self/ns/pid")
    except OSError:
        namespace = None
    if boot is not None and not BOOT_ID_RE.fullmatch(boot):
        boot = None
    if namespace is not None and not PID_NS_RE.fullmatch(namespace):
        namespace = None
    return boot, namespace


def holder_pid(explicit: int | None = None) -> int | None:
    """Return the named holding process: ``explicit``, else ``COORDLEDGER_HOLDER_PID``, else ``None``.

    ``start`` exits right after the claim, and its parent is often a shell that ends at once, so an
    unnamed parent proves nothing. Without a named process only the age rule judges the claim.
    """
    if explicit is not None:
        return explicit
    raw = os.environ.get(ENV_HOLDER_PID, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{ENV_HOLDER_PID} must be a positive process id, got {raw!r}")
    return int(raw)


def make_holder(
    participant: str,
    pid: int | None,
    *,
    host: str | None = None,
    identity: Identity | None = None,
    start_ticks: StartTicks = process_start_ticks,
) -> dict[str, Any]:
    """Return the ``holder`` object that ``start`` writes into a claimed operation."""
    boot, namespace = identity if identity is not None else local_identity()
    return {
        "participant": participant,
        "host": host if host is not None else socket.gethostname(),
        "boot_id": boot,
        "pid_namespace": namespace,
        "pid": pid,
        "start_ticks": start_ticks(pid) if pid is not None else None,
        "claim_id": uuid.uuid4().hex,
    }


def validate_holder(holder: Any, owner: Any, errs: list[str]) -> None:
    """Append problems with an operation's ``holder`` object to ``errs``."""
    if not isinstance(holder, dict):
        errs.append("holder must be an object")
        return
    unknown = sorted(str(k) for k in holder if k not in HOLDER_FIELDS)
    if unknown:
        errs.append(f"holder has unknown key(s): {', '.join(unknown)}")
    for key in sorted(HOLDER_FIELDS):
        if key not in holder:
            errs.append(f"holder.{key} missing")
    if "participant" in holder and holder["participant"] != owner:
        errs.append("holder.participant must be the operation owner")
    host = holder.get("host")
    if "host" in holder and (
        not isinstance(host, str) or not host.strip() or len(host) > MAX_HOST_CHARS or host != host.strip()
    ):
        errs.append(f"holder.host must be a non-empty host name of at most {MAX_HOST_CHARS} characters")
    for key, pattern, what in (
        ("boot_id", BOOT_ID_RE, "a kernel boot id"),
        ("pid_namespace", PID_NS_RE, "a pid namespace such as pid:[4026531836]"),
    ):
        value = holder.get(key)
        if value is not None and not (isinstance(value, str) and pattern.fullmatch(value)):
            errs.append(f"holder.{key} must be {what} or null")
    for key, low in (("pid", 1), ("start_ticks", 0)):
        value = holder.get(key)
        if value is not None and not (is_strict_int(value) and value >= low):
            errs.append(f"holder.{key} must be an integer of at least {low} or null")
    if holder.get("pid") is None and holder.get("start_ticks") is not None:
        errs.append("holder.start_ticks needs holder.pid")
    claim = holder.get("claim_id")
    if "claim_id" in holder and not (isinstance(claim, str) and CLAIM_ID_RE.fullmatch(claim)):
        errs.append("holder.claim_id must be 32 lowercase hex characters")


def _window_end(op: dict[str, Any]) -> float | None:
    planned = op.get("planned") if isinstance(op.get("planned"), dict) else {}
    start = parse_timestamp(planned.get("utc"))
    window = planned.get("window_s")
    if start is None or not is_strict_int(window):
        return None
    return start + window


def _age_verdict(
    op: dict[str, Any], heartbeat_at: float | None, now: float, max_age_s: int, why: str,
    heartbeat_problem: str | None = None,
) -> dict[str, Any]:
    if heartbeat_problem is not None:
        return {"verdict": UNKNOWN, "reason": f"{why}, and the heartbeat cannot be used: {heartbeat_problem}"}
    end = _window_end(op)
    if end is not None and now < end:
        return {"verdict": RECENT, "reason": f"{why}; its planned window is still open"}
    times = [t for t in (parse_timestamp(op.get("updated_at")), heartbeat_at) if t is not None]
    if not times:
        return {"verdict": UNKNOWN, "reason": f"{why}, and no status change or heartbeat time can be read"}
    age = int(now - max(times))
    result = {"last_activity_s": age}
    if age > max_age_s:
        return {
            **result, "verdict": STALE,
            "reason": f"{why}; no heartbeat or status change for {age} s (limit {max_age_s} s) "
            "and its window has ended; the holder may still run",
        }
    return {**result, "verdict": RECENT, "reason": f"{why}; last heartbeat or status change {age} s ago"}


def assess(
    op: dict[str, Any],
    *,
    heartbeat_at: float | None = None,
    heartbeat_problem: str | None = None,
    now: float,
    max_age_s: int = DEFAULT_MAX_AGE_S,
    identity: Identity | None = None,
    probe: Probe = probe_process,
    start_ticks: StartTicks = process_start_ticks,
) -> dict[str, Any]:
    """Judge an active operation's holder: ``live``, ``recent``, ``stale`` or ``unknown``.

    Only ``stale`` may be released. ``live`` means the named holding process still runs under this
    boot and pid namespace; ``recent`` means the age rule found activity or an open window.
    """
    holder = op.get("holder")

    def by_age(why: str) -> dict[str, Any]:
        return _age_verdict(op, heartbeat_at, now, max_age_s, why, heartbeat_problem)

    if not isinstance(holder, dict):
        return by_age("no holder details (older record)")
    pid = holder.get("pid")
    if not (is_strict_int(pid) and pid >= 1):
        return by_age("no holding process was named")
    boot, namespace = identity if identity is not None else local_identity()
    same_place = boot is not None and namespace is not None and (
        holder.get("boot_id") == boot and holder.get("pid_namespace") == namespace
    )
    if not same_place:
        return by_age(f"process {pid} was named on {holder.get('host')}, not in this boot and pid namespace")
    state = probe(pid)
    if state == "gone":
        return {"verdict": STALE, "reason": f"process {pid} on {holder.get('host')} is gone"}
    if state != "exists":
        return {"verdict": UNKNOWN, "reason": f"cannot tell whether process {pid} runs"}
    recorded, current = holder.get("start_ticks"), start_ticks(pid)
    if not is_strict_int(recorded) or current is None:
        return {"verdict": UNKNOWN, "reason": f"a process {pid} runs, but its start cannot be compared"}
    if current == recorded:
        return {"verdict": LIVE, "reason": f"process {pid} on {holder.get('host')} still runs"}
    return {
        "verdict": STALE,
        "reason": f"process id {pid} on {holder.get('host')} now belongs to a different process",
    }
