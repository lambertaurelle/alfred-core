"""Pure filesystem, SQLite, and git-worktree helpers for AgyHousekeepingService."""

from __future__ import annotations

import contextlib
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

_OLD_AGY_BIN_RE = re.compile(r"^agy\.\d+\.old$")
_ARCHIVED_PBTXT_RE = re.compile(r"\barchived\s*:\s*true\b", re.IGNORECASE)
_PINNED_OR_STARRED_RE = re.compile(r"\b(?:pinned|starred)\s*:\s*true\b", re.IGNORECASE)
_RESERVED_BRAIN_DIRS = frozenset({"tempmediaStorage"})


def resolve_real_passwd_home() -> Path | None:
    """Resolve the OS user home directory via pwd.getpwuid, returning None on error."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError):
        return None


def _is_host_agy_binary(configured: str) -> bool:
    """Return True when configured matches a real host agy binary path."""
    if configured == "agy":
        return True
    real_home = resolve_real_passwd_home()
    hosts = {
        Path("/root/.local/bin/agy").resolve(),
        Path("/usr/local/bin/agy").resolve(),
        Path("/usr/bin/agy").resolve(),
        (Path.home() / ".local" / "bin" / "agy").resolve(),
    }
    if real_home is not None:
        hosts.add((real_home / ".local" / "bin" / "agy").resolve())
    try:
        return Path(configured).resolve() in hosts
    except OSError:
        return False


def resolve_agy_binary_path(configured_binary: str, has_runner_override: bool) -> str | None:
    """Resolve an executable agy CLI binary while blocking host spawns during pytest.

    Args:
        configured_binary: Configured binary name or path from settings.agy_binary.
        has_runner_override: True when a synthetic runner_fn test double is installed.

    Returns:
        Executable binary path string, or None when unavailable or blocked in pytest sandbox.
    """
    configured = configured_binary.strip()
    if not configured:
        return None
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and not has_runner_override
        and _is_host_agy_binary(configured)
    ):
        return None
    which_hit = shutil.which(configured)
    if which_hit:
        return which_hit
    if "/" in configured:
        cand = Path(configured)
        return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else None
    default_bin = Path.home() / ".local" / "bin" / "agy"
    if configured == "agy" and default_bin.is_file() and os.access(default_bin, os.X_OK):
        return str(default_bin)
    return None


@dataclass(frozen=True)
class SummaryRow:
    """Normalized row snapshot from Antigravity conversation_summaries.db."""

    conversation_id: str
    title: str
    status: str
    not_fully_idle: int
    parent_conversation_id: str


def is_safe_conversation_id(raw_id: str) -> bool:
    """Return True when raw_id is a path-safe, non-synthetic Antigravity conversation ID.

    Args:
        raw_id: Candidate conversation identifier from SQLite or filesystem.

    Returns:
        Boolean indicating whether raw_id is safe to address on disk.
    """
    cleaned = raw_id.strip()
    if (
        not cleaned
        or cleaned.startswith("agy_")
        or cleaned in {".", ".."} | _RESERVED_BRAIN_DIRS
        or any(bad in cleaned for bad in ("/", "\\", "..", "\x00"))
        or any(ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) for ch in cleaned)
    ):
        return False
    return Path(cleaned).name == cleaned and not cleaned.startswith(".")


def load_summary_rows(agy_data_dir: Path) -> tuple[bool, dict[str, SummaryRow]]:
    """Read conversation_summaries.db safely, tolerating missing columns or corruption.

    Args:
        agy_data_dir: Antigravity CLI data directory path.

    Returns:
        Tuple of (db_valid, safe_rows_by_conversation_id).
    """
    summary_db = agy_data_dir / "conversation_summaries.db"
    if not summary_db.is_file():
        return (False, {})
    try:
        conn = sqlite3.connect(summary_db, timeout=5.0)
        try:
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            }
            if "conversation_id" not in cols:
                return (False, {})
            t_expr = "title" if "title" in cols else "''"
            s_expr = "status" if "status" in cols else "'CASCADE_RUN_STATUS_IDLE'"
            n_expr = "not_fully_idle" if "not_fully_idle" in cols else "0"
            p_expr = "parent_conversation_id" if "parent_conversation_id" in cols else "''"
            sql = (
                f"SELECT conversation_id, {t_expr}, {s_expr}, {n_expr}, {p_expr} "
                "FROM conversation_summaries"
            )
            raw_rows = conn.execute(sql).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return (False, {})

    rows: dict[str, SummaryRow] = {}
    for raw_cid, raw_title, raw_status, raw_busy, raw_parent in raw_rows:
        cid = str(raw_cid or "").strip()
        if not is_safe_conversation_id(cid):
            continue
        parent = str(raw_parent or "").strip()
        safe_parent = parent if is_safe_conversation_id(parent) else ""
        busy_flag = int(raw_busy) if isinstance(raw_busy, (int, bool)) else 0
        rows[cid] = SummaryRow(
            conversation_id=cid,
            title=str(raw_title or "").strip(),
            status=str(raw_status or "").strip(),
            not_fully_idle=busy_flag,
            parent_conversation_id=safe_parent,
        )
    return (True, rows)


def inspect_pbtxt_flags(agy_data_dir: Path, conv_id: str) -> tuple[bool, bool]:
    """Return (is_archived, is_pinned_or_starred) for annotations/<conv_id>.pbtxt.

    Args:
        agy_data_dir: Antigravity CLI data directory path.
        conv_id: Validated conversation identifier.
    """
    pbtxt = agy_data_dir / "annotations" / f"{conv_id}.pbtxt"
    if pbtxt.is_symlink() or not pbtxt.is_file():
        return (False, False)
    try:
        content = pbtxt.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (False, False)
    return (
        bool(_ARCHIVED_PBTXT_RE.search(content)),
        bool(_PINNED_OR_STARRED_RE.search(content)),
    )


def has_recent_wal(agy_data_dir: Path, conv_id: str, now_ts: float, grace_sec: int) -> bool:
    """Return True when conversations/<conv_id>.db-wal was modified within grace_sec.

    Args:
        agy_data_dir: Antigravity CLI data directory path.
        conv_id: Validated conversation identifier.
        now_ts: Reference UTC epoch timestamp in seconds.
        grace_sec: Quiet window in seconds for active WAL detection.
    """
    if grace_sec <= 0:
        return False
    wal = agy_data_dir / "conversations" / f"{conv_id}.db-wal"
    if wal.is_symlink() or not wal.exists():
        return False
    try:
        st = wal.stat()
    except OSError:
        return False
    return st.st_mtime >= (now_ts - float(grace_sec))


def compute_conversation_activity_ts(
    agy_data_dir: Path,
    conv_id: str,
    *,
    include_pbtxt: bool = False,
) -> float | None:
    """Compute latest modification epoch across .db, .db-wal, and brain/<conv_id> files.

    Args:
        agy_data_dir: Antigravity CLI data directory path.
        conv_id: Validated conversation identifier.
        include_pbtxt: When True, include annotations/<conv_id>.pbtxt mtime (for orphans).
    """
    mtimes: list[float] = []
    file_cands = [
        agy_data_dir / "conversations" / f"{conv_id}.db",
        agy_data_dir / "conversations" / f"{conv_id}.db-wal",
    ]
    if include_pbtxt:
        file_cands.append(agy_data_dir / "annotations" / f"{conv_id}.pbtxt")
    for cand in file_cands:
        with contextlib.suppress(OSError):
            if not cand.is_symlink() and cand.exists():
                mtimes.append(cand.stat().st_mtime)
    brain_dir = agy_data_dir / "brain" / conv_id
    with contextlib.suppress(OSError):
        if not brain_dir.is_symlink() and brain_dir.is_dir():
            mtimes.append(brain_dir.stat().st_mtime)
            for child in brain_dir.rglob("*"):
                with contextlib.suppress(OSError):
                    if not child.is_symlink():
                        mtimes.append(child.stat().st_mtime)
    return max(mtimes) if mtimes else None


def build_conversation_trees(
    conv_ids: set[str],
    parent_links: dict[str, str],
) -> list[list[str]]:
    """Group conversation IDs into connected parent/child trees in deterministic order.

    Args:
        conv_ids: Set of safe conversation identifiers.
        parent_links: Mapping from child conversation_id to parent conversation_id.
    """
    adj: dict[str, set[str]] = {cid: set() for cid in conv_ids}
    for child, parent in parent_links.items():
        if child in adj and parent in adj and child != parent:
            adj[child].add(parent)
            adj[parent].add(child)
    visited: set[str] = set()
    trees: list[list[str]] = []
    for root in sorted(conv_ids):
        if root in visited:
            continue
        comp: list[str] = []
        stack = [root]
        visited.add(root)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in sorted(adj[cur], reverse=True):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        trees.append(sorted(comp))
    return trees


def _dir_size_bytes(directory: Path) -> int:
    """Sum regular file byte sizes recursively inside directory without following symlinks."""
    if directory.is_symlink() or not directory.is_dir():
        return 0
    total = 0
    for root, _, files in os.walk(directory, followlinks=False):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            with contextlib.suppress(OSError):
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
    return total


def measure_and_remove_conversation_files(
    agy_data_dir: Path,
    plans_dir: Path,
    conv_id: str,
    *,
    dry_run: bool,
) -> int:
    """Measure and optionally remove on-disk artifacts for a conversation ID.

    Args:
        agy_data_dir: Antigravity CLI data directory path.
        plans_dir: Alfred state plans directory path.
        conv_id: Validated safe conversation identifier.
        dry_run: When True, compute bytes without mutating files.

    Returns:
        Total bytes reclaimed (or reclaimable in dry_run mode).
    """
    if not is_safe_conversation_id(conv_id):
        return 0
    reclaimed = 0
    single_files = [
        agy_data_dir / "conversations" / f"{conv_id}.db",
        agy_data_dir / "conversations" / f"{conv_id}.db-wal",
        agy_data_dir / "conversations" / f"{conv_id}.db-shm",
        agy_data_dir / "annotations" / f"{conv_id}.pbtxt",
    ]
    for fpath in single_files:
        with contextlib.suppress(OSError):
            if not fpath.is_symlink() and fpath.is_file():
                reclaimed += fpath.stat().st_size
                if not dry_run:
                    fpath.unlink(missing_ok=True)
    for dpath in (agy_data_dir / "brain" / conv_id, plans_dir / conv_id):
        if not dpath.is_symlink() and dpath.is_dir():
            reclaimed += _dir_size_bytes(dpath)
            if not dry_run:
                shutil.rmtree(dpath, ignore_errors=True)
    return reclaimed


def prune_cli_logs(agy_data_dir: Path, cutoff_ts: float, *, dry_run: bool) -> tuple[int, int]:
    """Delete expired CLI logs while protecting cli.log and log/cli.log symlink targets.

    Args:
        agy_data_dir: Antigravity CLI data directory path.
        cutoff_ts: Expiration epoch timestamp in seconds.
        dry_run: When True, count and measure without deleting.
    """
    log_dir = agy_data_dir / "log"
    if not log_dir.is_dir():
        return (0, 0)
    protected_targets: set[Path] = set()
    for ptr in (agy_data_dir / "cli.log", log_dir / "cli.log"):
        with contextlib.suppress(OSError):
            if ptr.exists() or ptr.is_symlink():
                protected_targets.add(ptr.resolve())
    deleted_count = 0
    reclaimed = 0
    for entry in sorted(log_dir.glob("*.log")):
        if entry.name == "cli.log" or entry.is_symlink() or not entry.is_file():
            continue
        with contextlib.suppress(OSError):
            if entry.resolve() in protected_targets:
                continue
            st = entry.stat()
            if st.st_mtime < cutoff_ts:
                deleted_count += 1
                reclaimed += st.st_size
                if not dry_run:
                    entry.unlink(missing_ok=True)
    return (deleted_count, reclaimed)


def prune_old_agy_binaries(
    local_bin_dir: Path,
    cutoff_ts: float,
    *,
    dry_run: bool,
) -> tuple[list[str], int]:
    """Delete regular non-symlink agy.<digits>.old backup binaries older than cutoff_ts.

    Args:
        local_bin_dir: Directory containing agy and agy.*.old binaries (~/.local/bin).
        cutoff_ts: Expiration epoch timestamp in seconds.
        dry_run: When True, report matching binary names and sizes without unlinking.
    """
    if not local_bin_dir.is_dir():
        return ([], 0)
    deleted: list[str] = []
    reclaimed = 0
    for entry in sorted(local_bin_dir.iterdir()):
        if entry.is_symlink() or not _OLD_AGY_BIN_RE.fullmatch(entry.name):
            continue
        with contextlib.suppress(OSError):
            st = entry.stat(follow_symlinks=False)
            if entry.is_file() and st.st_mtime < cutoff_ts:
                deleted.append(entry.name)
                reclaimed += st.st_size
                if not dry_run:
                    entry.unlink(missing_ok=True)
    return (deleted, reclaimed)


def _git_ok(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only or housekeeping git command with timeout, returning None on error."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _is_head_merged_into_ref(root_dir: Path, wt_head: str, ref: str) -> bool:
    """Return True when wt_head is an ancestor of ref or squash-merged ('git cherry' '-')."""
    mb = _git_ok(root_dir, "merge-base", "--is-ancestor", wt_head, ref)
    if mb is not None and mb.returncode == 0:
        return True
    ch = _git_ok(root_dir, "cherry", ref, wt_head)
    if ch is None or ch.returncode != 0:
        return False
    lines = [line.strip() for line in ch.stdout.splitlines() if line.strip()]
    return bool(lines) and all(line.startswith("- ") for line in lines)


def _is_prunable_worktree(
    root_dir: Path,
    wt_dir: Path,
    valid_base_refs: list[str],
    cwd_resolved: Path,
    cutoff_ts: float,
) -> bool:
    """Verify worktree age (>24h), cwd non-overlap, clean status, and merged HEAD."""
    git_marker = wt_dir / ".git"
    if wt_dir.is_symlink() or not wt_dir.is_dir() or not git_marker.exists():
        return False
    try:
        wt_resolved = wt_dir.resolve()
        if cwd_resolved == wt_resolved or wt_resolved in cwd_resolved.parents:
            return False
        if wt_dir.stat().st_mtime >= cutoff_ts or git_marker.stat().st_mtime >= cutoff_ts:
            return False
    except OSError:
        return False
    st_res = _git_ok(wt_dir, "status", "--porcelain")
    if st_res is None or st_res.returncode != 0 or st_res.stdout.strip():
        return False
    head_res = _git_ok(wt_dir, "rev-parse", "--verify", "HEAD")
    if head_res is None or head_res.returncode != 0 or not head_res.stdout.strip():
        return False
    wt_head = head_res.stdout.strip()
    return any(_is_head_merged_into_ref(root_dir, wt_head, ref) for ref in valid_base_refs)


def prune_merged_git_worktrees(
    root_dir: Path,
    worktrees_dir: Path,
    base_branch: str,
    cutoff_ts: float,
    *,
    dry_run: bool,
) -> tuple[list[str], int]:
    """Prune clean, >24h merged git worktrees under worktrees_dir safely.

    Args:
        root_dir: Main repository checkout root path.
        worktrees_dir: Directory containing isolated git worktrees.
        base_branch: Configured base branch name (e.g. 'main').
        cutoff_ts: Expiration epoch timestamp in seconds (24h grace).
        dry_run: When True, identify and size prunable worktrees without removing them.
    """
    if not worktrees_dir.is_dir() or not (root_dir / ".git").exists():
        return ([], 0)
    branch = base_branch.strip() or "main"
    valid_refs = [
        ref
        for ref in (branch, f"origin/{branch}")
        if (r := _git_ok(root_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"))
        is not None
        and r.returncode == 0
    ]
    if not valid_refs:
        return ([], 0)
    cwd_resolved = Path.cwd().resolve()
    pruned: list[str] = []
    reclaimed = 0
    for wt_dir in sorted(worktrees_dir.iterdir()):
        if wt_dir.name.startswith("."):
            continue
        if not _is_prunable_worktree(root_dir, wt_dir, valid_refs, cwd_resolved, cutoff_ts):
            continue
        reclaimed += _dir_size_bytes(wt_dir)
        pruned.append(wt_dir.name)
        if not dry_run:
            _git_ok(root_dir, "worktree", "remove", str(wt_dir))
            if wt_dir.exists() and not wt_dir.is_symlink():
                shutil.rmtree(wt_dir, ignore_errors=True)
            _git_ok(root_dir, "worktree", "prune")
            _git_ok(root_dir, "branch", "-d", f"evolve/{wt_dir.name}")
    return (pruned, reclaimed)
