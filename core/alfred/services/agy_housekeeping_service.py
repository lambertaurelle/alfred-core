"""Deterministic 0-token housekeeping for Antigravity sessions, logs, worktrees, and caches."""

from __future__ import annotations

import os
import pwd
from datetime import UTC, datetime
from pathlib import Path

from alfred.domain.models import ActiveConversationsState, AlfredPaths, AlfredSettings
from alfred.domain.routine_models import HousekeepingReport
from alfred.repositories.state_store import StateStore
from alfred.services.agy_archive_store import AgyArchiveStore
from alfred.services.agy_daemon_sync import AgyDaemonSyncService
from alfred.services.agy_housekeeping_helpers import (
    SummaryRow,
    build_conversation_trees,
    compute_conversation_activity_ts,
    has_recent_wal,
    inspect_pbtxt_flags,
    is_safe_conversation_id,
    load_summary_rows,
    measure_and_remove_conversation_files,
    prune_cli_logs,
    prune_merged_git_worktrees,
    prune_old_agy_binaries,
)
from alfred.services.agy_session_manager import AgySessionManager


def _resolve_real_passwd_home() -> Path | None:
    """Resolve the OS user home directory via pwd.getpwuid, returning None on error."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError):
        return None


def _resolve_housekeeping_dirs(
    paths: AlfredPaths,
    agy_manager: AgySessionManager | None,
    agy_data_dir: Path | None,
    local_bin_dir: Path | None,
) -> tuple[Path, Path]:
    """Resolve (agy_data_dir, local_bin_dir) with pytest host-home sandbox protection."""
    cur_home = Path.home()
    default_agy = (
        agy_manager.agy_data_dir
        if agy_manager is not None
        else (cur_home / ".gemini" / "antigravity-cli")
    )
    default_bin = cur_home / ".local" / "bin"
    if os.environ.get("PYTEST_CURRENT_TEST"):
        real_home = _resolve_real_passwd_home()
        if real_home is not None and cur_home.resolve() == real_home:
            host_agy = (real_home / ".gemini" / "antigravity-cli").resolve()
            if agy_data_dir is None and default_agy.resolve() == host_agy:
                default_agy = paths.state_dir / "_pytest_agy_sandbox"
            if local_bin_dir is None:
                default_bin = paths.state_dir / "_pytest_bin_sandbox"
    return (agy_data_dir or default_agy, local_bin_dir or default_bin)


class AgyHousekeepingService:
    """Enforce Antigravity conversation retention, orphan cleanup, and cache hygiene."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        state_store: StateStore,
        agy_manager: AgySessionManager | None = None,
        agy_data_dir: Path | None = None,
        local_bin_dir: Path | None = None,
    ) -> None:
        """Initialize the Antigravity and local cache housekeeping service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Runtime structural settings including routines retention thresholds.
            state_store: Local atomic state and cache store.
            agy_manager: Optional AgySessionManager sharing archive_store and daemon_sync.
            agy_data_dir: Optional override for ~/.gemini/antigravity-cli directory.
            local_bin_dir: Optional override for ~/.local/bin directory.
        """
        self._paths = paths
        self._settings = settings
        self._store = state_store
        self._agy = agy_manager
        self._agy_data_dir, self._local_bin_dir = _resolve_housekeeping_dirs(
            paths, agy_manager, agy_data_dir, local_bin_dir
        )
        same_mgr_dir = (
            agy_manager is not None
            and agy_manager.agy_data_dir.resolve() == self._agy_data_dir.resolve()
        )
        self._archive_store = (
            agy_manager.archive_store
            if (agy_manager is not None and same_mgr_dir)
            else AgyArchiveStore(self._agy_data_dir)
        )
        self._daemon_sync = (
            agy_manager.daemon_sync
            if (agy_manager is not None and same_mgr_dir)
            else AgyDaemonSyncService(
                state_dir=paths.state_dir,
                agy_data_dir=self._agy_data_dir,
                service_name=settings.agy_remote_control_service,
                enabled=settings.agy_sync_daemon_on_changes,
                idle_wal_grace_sec=settings.agy_idle_wal_grace_sec,
                alfred_root=paths.root_dir,
            )
        )
        self._plans_dir = paths.state_dir / "plans"

    def run_housekeeping(
        self,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> HousekeepingReport:
        """Execute all deterministic housekeeping passes and return a HousekeepingReport.

        Args:
            dry_run: When True, compute candidates and reclaimable bytes without mutating disk.
            now: Optional reference UTC datetime override for deterministic testing.

        Returns:
            Immutable HousekeepingReport summarizing archived, deleted, and pruned artifacts.
        """
        ref_dt = (now if now is not None else datetime.now(UTC))
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=UTC)
        now_ts = ref_dt.timestamp()
        ref_iso = ref_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        rcfg = self._settings.routines
        db_valid, rows = load_summary_rows(self._agy_data_dir)
        fixed_prot = self._fixed_protected_ids()
        arch_ids, del_ids, conv_b = self._process_indexed_trees(
            rows, fixed_prot, now_ts=now_ts,
            archive_cutoff=now_ts - rcfg.agy_archive_after_days * 86400,
            delete_cutoff=now_ts - rcfg.agy_delete_after_days * 86400,
            ref_iso=ref_iso, dry_run=dry_run,
        )
        orphan_ids, orph_b = (
            self._purge_orphans(rows, fixed_prot, now_ts, now_ts - 86400, dry_run=dry_run)
            if db_valid else ([], 0)
        )
        del_logs, log_b = prune_cli_logs(
            self._agy_data_dir, now_ts - rcfg.agy_cli_log_retention_days * 86400, dry_run=dry_run
        )
        del_bins, bin_b = (
            prune_old_agy_binaries(self._local_bin_dir, now_ts - 3600, dry_run=dry_run)
            if rcfg.prune_old_agy_binaries else ([], 0)
        )
        pruned_wts, wt_b = (
            prune_merged_git_worktrees(
                self._paths.root_dir, self._paths.worktrees_dir,
                self._settings.core_base_branch, now_ts - 86400, dry_run=dry_run,
            )
            if rcfg.prune_merged_worktrees else ([], 0)
        )
        pruned_cache, cache_b = (
            self._prune_drive_read_cache(dry_run=dry_run) if rcfg.prune_drive_read_cache else (0, 0)
        )
        return HousekeepingReport(
            dry_run=dry_run, archived_conversation_ids=arch_ids,
            deleted_conversation_ids=del_ids, purged_orphan_ids=orphan_ids,
            deleted_cli_logs=del_logs, deleted_old_agy_binaries=del_bins,
            pruned_worktrees=pruned_wts, pruned_drive_cache_entries=pruned_cache,
            bytes_reclaimed=conv_b + orph_b + log_b + bin_b + wt_b + cache_b,
        )

    def _fixed_protected_ids(self) -> set[str]:
        """Collect conversation IDs protected by environment or active OAuth alert state."""
        protected: set[str] = set()
        env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if env_cid:
            protected.add(env_cid)
        r_state = self._store.routines.load()
        if r_state.oauth_alert_active:
            if r_state.oauth_alert_session_id.strip():
                protected.add(r_state.oauth_alert_session_id.strip())
            for sid in r_state.oauth_alert_sessions.values():
                if str(sid).strip():
                    protected.add(str(sid).strip())
        return protected

    def _is_protected_conv(
        self,
        conv_id: str,
        rows: dict[str, SummaryRow],
        now_ts: float,
        fixed_protected: set[str],
    ) -> bool:
        """Return True when conv_id is active, WAL-hot, env/OAuth-bound, or pinned/starred."""
        if conv_id in fixed_protected:
            return True
        row = rows.get(conv_id)
        if row is not None and ("RUNNING" in row.status.upper() or row.not_fully_idle != 0):
            return True
        if has_recent_wal(
            self._agy_data_dir, conv_id, now_ts, self._settings.agy_idle_wal_grace_sec
        ):
            return True
        _, is_pinned = inspect_pbtxt_flags(self._agy_data_dir, conv_id)
        return is_pinned

    def _process_indexed_trees(
        self,
        rows: dict[str, SummaryRow],
        fixed_protected: set[str],
        *,
        now_ts: float,
        archive_cutoff: float,
        delete_cutoff: float,
        ref_iso: str,
        dry_run: bool,
    ) -> tuple[list[str], list[str], int]:
        """Archive idle >7d conversation trees and delete expired >90d trees."""
        if not rows:
            return ([], [], 0)
        conv_state = self._store.conversations.load()
        parent_links = {
            cid: r.parent_conversation_id for cid, r in rows.items() if r.parent_conversation_id
        }
        for sid, rec in conv_state.sessions.items():
            if sid in rows and rec.parent_session_id in rows and sid not in parent_links:
                parent_links[sid] = rec.parent_session_id

        archived_ids: list[str] = []
        deleted_ids: list[str] = []
        reclaimed = 0
        for tree in build_conversation_trees(set(rows), parent_links):
            if any(self._is_protected_conv(c, rows, now_ts, fixed_protected) for c in tree):
                continue
            mtimes = [
                mt
                for c in tree
                if (mt := compute_conversation_activity_ts(self._agy_data_dir, c)) is not None
            ]
            if not mtimes:
                continue
            latest_ts = max(mtimes)
            if latest_ts < delete_cutoff:
                reclaimed += self._delete_tree(tree, dry_run=dry_run)
                deleted_ids.extend(tree)
            elif latest_ts < archive_cutoff:
                archived_ids.extend(
                    self._archive_tree(tree, rows, conv_state, ref_iso=ref_iso, dry_run=dry_run)
                )
        if not dry_run and (archived_ids or deleted_ids):
            self._sync_conversations_state(archived_ids, deleted_ids, ref_iso)
        return (archived_ids, deleted_ids, reclaimed)

    def _delete_tree(self, tree: list[str], *, dry_run: bool) -> int:
        """Delete all members of an expired conversation tree and return reclaimed bytes."""
        reclaimed = sum(
            measure_and_remove_conversation_files(
                self._agy_data_dir, self._plans_dir, cid, dry_run=dry_run
            )
            for cid in tree
        )
        if not dry_run:
            self._archive_store.delete_summary_rows(tree)
            for cid in tree:
                self._daemon_sync.mark_dirty(cid, reason="housekeeping:delete")
        return reclaimed

    def _archive_tree(
        self,
        tree: list[str],
        rows: dict[str, SummaryRow],
        conv_state: ActiveConversationsState,
        *,
        ref_iso: str,
        dry_run: bool,
    ) -> list[str]:
        """Archive unarchived members of an idle tree while preserving historical .db mtimes."""
        newly_archived: list[str] = []
        for cid in tree:
            conv_db = self._agy_data_dir / "conversations" / f"{cid}.db"
            already_arch, _ = inspect_pbtxt_flags(self._agy_data_dir, cid)
            if conv_db.is_symlink() or not conv_db.is_file() or already_arch:
                continue
            newly_archived.append(cid)
            if not dry_run:
                rec = conv_state.sessions.get(cid)
                title = rows[cid].title or (rec.title if rec else "") or f"Session {cid[:8]}"
                self._archive_store.archive_conversation(
                    cid, title=title, archived_at_iso=ref_iso, preserve_db_mtime=True
                )
                self._daemon_sync.mark_dirty(cid, reason="housekeeping:archive")
        return newly_archived

    def _purge_orphans(
        self,
        rows: dict[str, SummaryRow],
        fixed_protected: set[str],
        now_ts: float,
        orphan_cutoff: float,
        *,
        dry_run: bool,
    ) -> tuple[list[str], int]:
        """Purge unindexed >24h orphan .db, .pbtxt, and brain/<uuid> artifacts."""
        candidates: set[str] = set()
        conv_dir = self._agy_data_dir / "conversations"
        if conv_dir.is_dir():
            candidates.update(p.stem for p in conv_dir.glob("*.db") if not p.is_symlink())
        annot_dir = self._agy_data_dir / "annotations"
        if annot_dir.is_dir():
            candidates.update(p.stem for p in annot_dir.glob("*.pbtxt") if not p.is_symlink())
        brain_root = self._agy_data_dir / "brain"
        if brain_root.is_dir():
            candidates.update(
                p.name for p in brain_root.iterdir() if not p.is_symlink() and p.is_dir()
            )

        purged: list[str] = []
        reclaimed = 0
        for cid in sorted(candidates):
            if not is_safe_conversation_id(cid) or cid in rows:
                continue
            if self._is_protected_conv(cid, rows, now_ts, fixed_protected):
                continue
            act_ts = compute_conversation_activity_ts(
                self._agy_data_dir, cid, include_pbtxt=True
            )
            if act_ts is not None and act_ts < orphan_cutoff:
                reclaimed += measure_and_remove_conversation_files(
                    self._agy_data_dir, self._plans_dir, cid, dry_run=dry_run
                )
                purged.append(cid)
        if not dry_run and purged:
            self._sync_conversations_state([], purged, "")
        return (purged, reclaimed)

    def _sync_conversations_state(
        self,
        archived_ids: list[str],
        removed_ids: list[str],
        ref_iso: str,
    ) -> None:
        """Update ActiveConversationsState for newly archived and deleted sessions."""
        arch_set, rem_set = set(archived_ids), set(removed_ids)

        def _mutate(cur: ActiveConversationsState) -> ActiveConversationsState:
            """Apply archive status updates and remove purged conversation IDs."""
            updated = {
                sid: (
                    rec.model_copy(
                        update={"status": "ARCHIVED", "archived_at": rec.archived_at or ref_iso}
                    )
                    if sid in arch_set and rec.status != "ARCHIVED"
                    else rec
                )
                for sid, rec in cur.sessions.items()
                if sid not in rem_set
            }
            return cur.model_copy(update={"sessions": updated})

        self._store.conversations.update(_mutate)

    def _prune_drive_read_cache(self, *, dry_run: bool) -> tuple[int, int]:
        """Evict trashed or missing Drive file IDs from drive_read_cache when initialized."""
        if not self._store.drive_read_cache.exists() or not self._store.drive_index.exists():
            return (0, 0)
        index = self._store.drive_index.load()
        if not index.start_page_token.strip():
            return (0, 0)
        cache = self._store.drive_read_cache.load()
        kept = {
            fid: item
            for fid, item in cache.items.items()
            if fid in index.entries and not index.entries[fid].trashed
        }
        pruned_count = len(cache.items) - len(kept)
        if pruned_count <= 0:
            return (0, 0)
        before_size = len(cache.model_dump_json().encode("utf-8"))
        updated_cache = cache.model_copy(update={"items": kept})
        after_size = len(updated_cache.model_dump_json().encode("utf-8"))
        reclaimed = max(1, before_size - after_size)
        if not dry_run:
            self._store.drive_read_cache.update(
                lambda cur: cur.model_copy(
                    update={
                        "items": {
                            k: v
                            for k, v in cur.items.items()
                            if k in index.entries and not index.entries[k].trashed
                        }
                    }
                )
            )
        return (pruned_count, reclaimed)
