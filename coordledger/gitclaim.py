"""Commit-and-push claims: let a Git remote decide which of two clones starts first.

The local writer lock only stops two processes on one machine. When ``claim_push`` is on,
``coordledger start`` also commits the ``started`` record and pushes it. A push the remote
rejects (someone else pushed first) or a remote that cannot be reached counts as NO. A push
timeout requires checking the current remote branch before deciding whether to roll back.

Unlike :mod:`coordledger.gitinfo`, these helpers write. They keep the user's own global Git
configuration, because a push needs the user's identity and credential helpers, but they still
turn off hooks, ``core.fsmonitor``, commit signing and the ``ext::`` transport, and never prompt.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SAFE_OPTIONS = (
    "--no-replace-objects",
    "-c", "core.fsmonitor=false",
    "-c", "protocol.ext.allow=never",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "commit.gpgsign=false",
)
_LOCAL_TIMEOUT_S = 30
PUSH_TIMEOUT_S = 60
_RECONCILE_TIMEOUT_S = 10
_REJECTED = "[rejected]"
_REMOTE_REJECTED = "[remote rejected]"  # the server refused: a pre-receive hook, a protected branch
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class _Timeout(Exception):
    pass


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    env.pop("GIT_INDEX_FILE", None)
    return env


def _git(cwd: Path, *args: str, timeout: float = _LOCAL_TIMEOUT_S) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *_SAFE_OPTIONS, "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            env=_env(),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _Timeout from exc
    except (OSError, subprocess.SubprocessError):
        return None


def _ok(proc: subprocess.CompletedProcess[str] | None) -> bool:
    return proc is not None and proc.returncode == 0


def _detail(proc: subprocess.CompletedProcess[str] | None) -> str:
    if proc is None:
        return "git could not be run"
    text = (proc.stderr or proc.stdout or "").strip().splitlines()
    return text[-1] if text else f"git exited with {proc.returncode}"


@dataclass(frozen=True)
class ClaimTarget:
    """Where a claim will be pushed: the clone's work tree, its branch, and the remote."""

    top: Path
    branch: str
    remote: str
    push_url: str


@dataclass(frozen=True)
class ClaimResult:
    """Outcome of a push and what may safely be done with the local commit."""

    commit: str | None = None
    problem: str | None = None
    rollback_commit: bool = False
    retain_record: bool = False
    recovered: bool = False


def prepare(root: Path, remote: str) -> tuple[ClaimTarget | None, str | None]:
    """Check that ``root`` can push claims. Returns ``(target, None)`` or ``(None, reason)``."""
    try:
        inside = _git(root, "rev-parse", "--show-toplevel")
        if not _ok(inside):
            return None, "ledger is not inside a Git work tree"
        assert inside is not None
        top = Path(inside.stdout.strip())
        branch = _git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
        if not _ok(branch):
            return None, "the clone has no current branch (detached HEAD)"
        assert branch is not None
        if not _ok(_git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")):
            return None, "the clone has no commits yet"
        urls = _git(top, "remote", "get-url", "--push", "--all", "--", remote)
        if not _ok(urls) or urls is None:
            return None, f"the clone has no remote named {remote!r}"
        push_urls = urls.stdout.splitlines()
        if len(push_urls) != 1 or not push_urls[0].strip():
            return None, f"claim remote {remote!r} must have exactly one push URL"
    except _Timeout:
        return None, "git did not answer in time"
    return ClaimTarget(top=top, branch=branch.stdout.strip(), remote=remote, push_url=push_urls[0]), None


def _known_tip(target: ClaimTarget, ref: str, sha: str) -> str | None:
    # Resolve the actual push destination, not the fetch URL or a tracking ref. Refuse an
    # ambiguous URL rewrite or a destination that Git interprets as a named remote.
    if _ok(_git(target.top, "remote", "get-url", "--", target.push_url)):
        return None
    resolved = _git(target.top, "ls-remote", "--get-url", "--", target.push_url)
    if not _ok(resolved) or resolved is None or resolved.stdout.splitlines() != [target.push_url]:
        return None
    listed = _git(
        target.top, "ls-remote", "--exit-code", "--refs", "--", target.push_url, ref,
        timeout=_RECONCILE_TIMEOUT_S,
    )
    if not _ok(listed) or listed is None:
        return None
    fields = listed.stdout.strip().split("\t")
    if len(fields) != 2 or fields[1] != ref or len(fields[0]) != len(sha) or not _OID.fullmatch(fields[0]):
        return None
    return fields[0]


def _reconcile_unknown(target: ClaimTarget, rel: str, sha: str, what: str) -> ClaimResult:
    """Find out from the push destination whether a push whose outcome is unknown landed.

    ``what`` says how the push ended ("timed out", or "failed (<git's message>)"). A push
    that times out, or fails for any reason other than a clear rejection, may still have
    reached the server, for example when the connection drops after the server accepted it.
    """
    ref = f"refs/heads/{target.branch}"
    context = f"push to {target.remote}/{target.branch} {what}; claim {sha}"
    recovery = (
        "local claim retained; do not run or retry the operation. "
        "Inspect this SHA on the exact push destination; cancel any abandoned active claim "
        "or reconcile the local record before retrying"
    )
    unknown = ClaimResult(
        commit=sha, problem=f"{context}: remote outcome unknown; {recovery}", retain_record=True,
    )
    try:
        tip = _known_tip(target, ref, sha)
        if tip is None:
            return unknown
        if tip == sha:
            return ClaimResult(commit=sha, retain_record=True, recovered=True)
        shallow = _git(target.top, "rev-parse", "--is-shallow-repository")
        if not _ok(shallow) or shallow is None or shallow.stdout.strip() != "false":
            return unknown
        if not _ok(_git(target.top, "cat-file", "-e", f"{tip}^{{commit}}")) and not _ok(_git(
            target.top, "fetch", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
            "--no-write-fetch-head", "--refmap=", "--", target.push_url, tip,
            timeout=_RECONCILE_TIMEOUT_S,
        )):
            return unknown
        contains_claim = _git(target.top, "merge-base", "--is-ancestor", sha, tip)
        if _ok(contains_claim):
            # An ancestor check alone cannot show that the operation is still active. Even
            # when its blob is unchanged, an advanced ledger may invalidate the prior gate.
            claimed = _git(target.top, "rev-parse", "--verify", f"{sha}:{rel}")
            current = _git(target.top, "rev-parse", "--verify", f"{tip}:{rel}")
            same_record = (
                _ok(claimed) and claimed is not None and _ok(current) and current is not None
                and current.stdout == claimed.stdout
            )
            state = "unchanged claim on an advanced branch" if same_record else "claim changed or removed"
            return ClaimResult(commit=sha, problem=f"{context}: {state}; {recovery}", retain_record=True)
        if contains_claim is None or contains_claim.returncode != 1:
            return unknown
        contains_tip = _git(target.top, "merge-base", "--is-ancestor", tip, sha)
        if contains_tip is None or contains_tip.returncode != 1:
            # Observing the old tip is not proof of failure: the server may still finish.
            return unknown
        return ClaimResult(
            commit=sha,
            problem=f"{context}: a competing tip prevents a fast-forward; pull and run the gate again",
            rollback_commit=True,
        )
    except _Timeout:
        return unknown


def _claim_commit(target: ClaimTarget, rel: str, message: str) -> str | None:
    """Return the SHA of the claim commit just made, or None if ``HEAD`` is some other commit."""
    try:
        head = _git(target.top, "rev-parse", "--verify", "HEAD^{commit}")
        sha = head.stdout.strip() if _ok(head) and head is not None else ""
        if not _OID.fullmatch(sha):
            return None
        # Another process may have committed in this clone since our commit.
        subject = _git(target.top, "log", "-1", "--no-show-signature", "--format=%s", sha)
        changed = _git(target.top, "diff-tree", "-r", "-z", "--no-commit-id", "--name-only", sha)
    except _Timeout:
        return None
    if not _ok(subject) or subject is None or not _ok(changed) or changed is None:
        return None
    ours = subject.stdout.rstrip("\n") == message and changed.stdout.split("\0") == [rel, ""]
    return sha if ours else None


def _refusal(porcelain: str, refspec: str) -> str | None:
    """Return why the remote refused ``refspec``, or None if Git did not report a refusal.

    ``porcelain`` is the standard output of ``git push --porcelain``, one line for each ref:
    ``<flag> TAB <from>:<to> TAB <summary> (<reason>)``. Only the line for the pushed ref counts.
    Hooks on the server can print any text to standard error, also after they accepted the push,
    so words like "fetch first" there prove nothing. ``[remote failure]`` means that the server
    never reported the result, so it is not a refusal either.
    """
    for line in porcelain.splitlines():
        flag, _, rest = line.partition("\t")
        pushed, _, summary = rest.partition("\t")
        if flag == "!" and pushed == refspec and summary.startswith((_REJECTED, _REMOTE_REJECTED)):
            return summary
    return None


def commit_and_push(target: ClaimTarget, path: Path, message: str) -> ClaimResult:
    """Commit only ``path`` and push the exact claim, reconciling a push whose outcome is unknown."""
    rel = os.path.relpath(path.resolve(), target.top.resolve())
    try:
        if not _ok(added := _git(target.top, "add", "--", rel)):
            return ClaimResult(problem=f"could not stage the claim: {_detail(added)}")
        committed = _git(target.top, "commit", "--quiet", "--no-verify", "--only", "-m", message, "--", rel)
        if not _ok(committed):
            _git(target.top, "reset", "--quiet", "HEAD", "--", rel)
            return ClaimResult(problem=f"could not commit the claim: {_detail(committed)}")
    except _Timeout:
        return ClaimResult(problem="git did not answer in time while committing the claim")
    sha = _claim_commit(target, rel, message)
    if sha is None:
        # Without its SHA the commit cannot be removed safely, so history stays as it is.
        return ClaimResult(
            problem="could not identify the local claim commit; no push attempted. "
                    f"If this clone holds the commit {message!r}, undo it before the next push: "
                    f"commit {rel} as it is now",
        )
    refspec = f"{sha}:refs/heads/{target.branch}"
    try:
        pushed = _git(
            target.top,
            "push", "--porcelain", "--no-verify", "--no-force", "--no-mirror", "--no-follow-tags",
            target.remote, refspec, timeout=PUSH_TIMEOUT_S,
        )
    except _Timeout:
        return _reconcile_unknown(target, rel, sha, "timed out")
    if _ok(pushed):
        return ClaimResult(commit=sha, retain_record=True)
    if pushed is not None and (refusal := _refusal(pushed.stdout, refspec)) is not None:
        problem = (
            f"{target.remote} already has newer commits on {target.branch} (another clone may have "
            "claimed first); pull and run the gate again"
            if refusal.startswith(_REJECTED)
            else f"{target.remote} refused the claim: {refusal}; if another clone claimed first, "
                 "pull and run the gate again"
        )
        return ClaimResult(commit=sha, problem=problem, rollback_commit=True)
    if pushed is None:
        # git could not be started, so nothing reached the remote.
        return ClaimResult(
            commit=sha, problem=f"could not push the claim to {target.remote}: {_detail(pushed)}",
            rollback_commit=True,
        )
    # Any other failure (a dropped connection, a client-side error after the server accepted
    # the pack, an unreachable remote) does not prove that the claim is missing on the remote.
    return _reconcile_unknown(target, rel, sha, f"failed ({_detail(pushed)})")


def undo_commit(target: ClaimTarget, path: Path, sha: str) -> str | None:
    """Drop the claim commit ``sha`` made by :func:`commit_and_push` and unstage ``path``.

    The branch moves back only if ``sha`` is still its last commit, so a commit that another
    process made during the push is never removed. Returns None when the claim commit is gone,
    or what a person has to do when it had to stay.
    """
    rel = os.path.relpath(path.resolve(), target.top.resolve())
    try:
        # With the old value given, update-ref is a compare-and-swap.
        moved = _git(
            target.top, "update-ref", "-m", "coordledger: drop refused claim",
            f"refs/heads/{target.branch}", f"{sha}^", sha,
        )
    except _Timeout:
        moved = None
    if _ok(moved):
        with contextlib.suppress(_Timeout):
            _git(target.top, "reset", "--quiet", "HEAD", "--", rel)
        return None
    return (
        f"claim commit {sha} stays in local history because {target.branch} has moved on or could "
        f"not be reset. Undo it before the next push: commit {rel} as it is now"
    )
