"""Domain models for Alfred periodic routines, systemd timers, and workspace status."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as an ISO-8601 string."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class RoutinesConfig(BaseModel):
    """Configuration schema for Alfred's periodic inbox, Drive, and extension routines."""

    model_config = ConfigDict(frozen=True)

    inbox_interval_sec: int = Field(default=120, ge=30)
    drive_watcher_interval_sec: int = Field(default=900, ge=60)
    periodic_interval_sec: int = Field(default=1800, ge=60)
    spawn_agy: bool = True
    cognitive_agy: bool = True
    backup_instance_config_to_drive: bool = True
    housekeeping_enabled: bool = True
    agy_archive_after_days: int = Field(default=7, ge=1)
    agy_delete_after_days: int = Field(default=90, ge=1)
    agy_cli_log_retention_days: int = Field(default=14, ge=1)
    prune_merged_worktrees: bool = True
    prune_old_agy_binaries: bool = True
    prune_drive_read_cache: bool = True

    @model_validator(mode="after")
    def _validate_retention_order(self) -> RoutinesConfig:
        """Ensure agy_delete_after_days is greater than or equal to agy_archive_after_days."""
        if self.agy_delete_after_days < self.agy_archive_after_days:
            raise ValueError(
                "agy_delete_after_days must be greater than or equal to agy_archive_after_days."
            )
        return self

    @classmethod
    def from_dict(cls, raw: object) -> RoutinesConfig:
        """Build a validated RoutinesConfig from a YAML mapping or return defaults.

        Args:
            raw: Optional mapping extracted from settings YAML under 'routines'.

        Returns:
            Validated RoutinesConfig value object.
        """
        if not isinstance(raw, dict):
            return cls()
        return cls(
            inbox_interval_sec=int(raw.get("inbox_interval_sec", 120)),
            drive_watcher_interval_sec=int(raw.get("drive_watcher_interval_sec", 900)),
            periodic_interval_sec=int(raw.get("periodic_interval_sec", 1800)),
            spawn_agy=bool(raw.get("spawn_agy", True)),
            cognitive_agy=bool(raw.get("cognitive_agy", True)),
            backup_instance_config_to_drive=bool(
                raw.get("backup_instance_config_to_drive", True)
            ),
            housekeeping_enabled=bool(raw.get("housekeeping_enabled", True)),
            agy_archive_after_days=int(raw.get("agy_archive_after_days", 7)),
            agy_delete_after_days=int(raw.get("agy_delete_after_days", 90)),
            agy_cli_log_retention_days=int(raw.get("agy_cli_log_retention_days", 14)),
            prune_merged_worktrees=bool(raw.get("prune_merged_worktrees", True)),
            prune_old_agy_binaries=bool(raw.get("prune_old_agy_binaries", True)),
            prune_drive_read_cache=bool(raw.get("prune_drive_read_cache", True)),
        )


class HousekeepingReport(BaseModel):
    """Immutable summary report of an Antigravity and local cache housekeeping run."""

    model_config = ConfigDict(frozen=True)

    dry_run: bool = False
    archived_conversation_ids: list[str] = Field(default_factory=list)
    deleted_conversation_ids: list[str] = Field(default_factory=list)
    purged_orphan_ids: list[str] = Field(default_factory=list)
    deleted_cli_logs: int = 0
    deleted_old_agy_binaries: list[str] = Field(default_factory=list)
    pruned_worktrees: list[str] = Field(default_factory=list)
    pruned_drive_cache_entries: int = 0
    bytes_reclaimed: int = 0

    def total_changes(self) -> int:
        """Return the total count of archived, deleted, or pruned items in this run."""
        return (
            len(self.archived_conversation_ids)
            + len(self.deleted_conversation_ids)
            + len(self.purged_orphan_ids)
            + self.deleted_cli_logs
            + len(self.deleted_old_agy_binaries)
            + len(self.pruned_worktrees)
            + self.pruned_drive_cache_entries
        )


class RoutineJobRun(BaseModel):
    """Single routine job execution outcome record."""

    job_name: str
    status: str
    ran_at: str = Field(default_factory=_utc_now_iso)
    details: str = ""
    items_processed: int = 0


class RoutineExecutionState(BaseModel):
    """Persistent idempotency ledger and last-run telemetry for periodic routines."""

    completed_periods: dict[str, str] = Field(default_factory=dict)
    last_runs: dict[str, RoutineJobRun] = Field(default_factory=dict)
    oauth_alert_active: bool = False
    oauth_alert_session_id: str = ""
    oauth_alert_triggered_at: str = ""
    oauth_alert_workspace: str = ""
    oauth_alert_sessions: dict[str, str] = Field(default_factory=dict)


class RoutineTickReport(BaseModel):
    """Aggregated report returned by a single alfred run-routines invocation."""

    scope: str
    triggered_at: str = Field(default_factory=_utc_now_iso)
    locked_skip: bool = False
    jobs: list[RoutineJobRun] = Field(default_factory=list)


class RoutinesStatusReport(BaseModel):
    """Live diagnostic snapshot of bookmarks, enabled features, and systemd timers."""

    gmail_history_id: str | None = None
    gmail_last_polled_at: str = ""
    drive_page_token_initialized: bool = False
    drive_last_synced_at: str = ""
    enabled_features: list[str] = Field(default_factory=list)
    active_extensions: list[str] = Field(default_factory=list)
    systemd_timers_installed: list[str] = Field(default_factory=list)
    systemd_timers_active: dict[str, bool] = Field(default_factory=dict)
    last_runs: dict[str, RoutineJobRun] = Field(default_factory=dict)
    completed_periods: dict[str, str] = Field(default_factory=dict)


class WorkspaceProjectStatus(BaseModel):
    """Provisioned Antigravity project descriptor for one Alfred specialist workspace."""

    role: str
    project_name: str
    project_id: str = ""
    workspace_dir: str
    default_model: str = ""
    agents_discovered: list[str] = Field(default_factory=list)
    created: bool = False
    skipped_disabled: bool = False
