"""Google OAuth2 routine failure detection, workspace Gate alerts, and auto-recovery."""

from __future__ import annotations

import re
from collections.abc import Sequence

from alfred.domain.models import AlfredPaths, AlfredSettings, utc_now_iso
from alfred.domain.routine_models import RoutineJobRun
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.gcp_sdk_helpers import read_client_project_id

GOOGLE_ROUTINE_JOBS: frozenset[str] = frozenset(
    {"inbox_poll", "drive_watcher", "drive_delta_sync", "instance_drive_backup"}
)

_OAUTH_EXACT_MARKERS: tuple[str, ...] = (
    "invalid_grant",
    "invalid_client",
    "unauthorized_client",
    "refresherror",
    "googleautherror",
    "token has been expired or revoked",
    "without refresh_token",
    "alfred auth-google",
    "malformed google oauth2",
    "oauth2 credentials lack",
)

_OAUTH_QUALIFIERS: tuple[str, ...] = (
    "missing",
    "invalid",
    "expired",
    "revoked",
    "malformed",
    "error",
    "failed",
)

_RAW_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ya29\.[A-Za-z0-9._-]+"),
    re.compile(r"1//[A-Za-z0-9._-]+"),
    re.compile(r"GOCSPX-[A-Za-z0-9._-]+"),
)


def _sanitize_job_detail(details: str) -> str:
    """Collapse whitespace and redact any raw OAuth token patterns from routine details."""
    cleaned = " ".join(details.split())
    for pat in _RAW_SECRET_PATTERNS:
        cleaned = pat.sub("[redacted]", cleaned)
    return cleaned[:200]


def is_oauth_failure_details(details: str) -> bool:
    """Return True when routine job error details indicate a Google OAuth2 auth/token failure.

    Args:
        details: Error text recorded in RoutineJobRun.details.

    Returns:
        True for deterministic OAuth2 token/credential failures; False for transient errors.
    """
    if not details or not details.strip():
        return False
    lowered = details.strip().lower()
    if any(marker in lowered for marker in _OAUTH_EXACT_MARKERS):
        return True
    return "google oauth2" in lowered and any(q in lowered for q in _OAUTH_QUALIFIERS)


def _resolve_ws_slug(role: str, settings: AlfredSettings | None) -> str:
    """Resolve a workspace role into its configured project slug."""
    return settings.resolve_workspace_project(role) if settings is not None else f"alfred-{role}"


def resolve_routine_alert_workspace(
    failed_jobs: Sequence[RoutineJobRun],
    settings: AlfredSettings | None = None,
) -> str:
    """Route routine OAuth alerts to the failing workspace or alfred-onboard if multi-domain.

    Args:
        failed_jobs: Google routine jobs whose latest tick failed with an OAuth2 error.
        settings: Optional AlfredSettings for resolving configured workspace project slugs.

    Returns:
        Canonical target workspace slug ('alfred-inbox', 'alfred-drive', or 'alfred-onboard').
    """
    roles: set[str] = set()
    for job in failed_jobs:
        if job.job_name == "inbox_poll":
            roles.add("inbox")
        elif job.job_name in {"drive_watcher", "drive_delta_sync"}:
            roles.add("drive")
        else:
            roles.add("onboard")
    if roles == {"inbox"}:
        return _resolve_ws_slug("inbox", settings)
    if roles == {"drive"}:
        return _resolve_ws_slug("drive", settings)
    return _resolve_ws_slug("onboard", settings)


def build_oauth_reauth_alert_markdown(
    failed_jobs: Sequence[RoutineJobRun],
    project_id: str = "",
    target_workspace: str = "alfred-onboard",
) -> str:
    """Build an English Gate Markdown alert explaining OAuth2 expiry and re-authentication.

    Args:
        failed_jobs: Google routine jobs whose latest tick failed with an OAuth2 error.
        project_id: Optional validated Google Cloud project ID for direct Console links.
        target_workspace: Target workspace slug where this alert Gate is surfaced.

    Returns:
        Markdown Gate plan string with auth-broker diagnostics, GCP links, & CLI commands.
    """
    q = f"?project={project_id.strip()}" if project_id.strip() else ""
    audience_url = f"https://console.cloud.google.com/auth/audience{q}"
    ws_label = target_workspace.strip() or "alfred-onboard"
    job_lines = "\n".join(
        f"- `{job.job_name}` (`{job.status}`): {_sanitize_job_detail(job.details)}"
        for job in failed_jobs
    )
    return (
        "# Google OAuth2 Re-authentication Required\n\n"
        f"**Affected Workspace**: `{ws_label}` (handled via centralized `auth-broker`)\n\n"
        "Periodic Google Workspace routines reported an OAuth2 credential or refresh failure:\n"
        f"{job_lines or '- (Unknown Google routine error)'}\n\n"
        "## 1. Diagnose Safely via Centralized Auth Broker\n"
        f"- Run `alfred auth-status --workspace {ws_label} --probe --json` (or invoke the "
        "`auth-broker` specialist) to verify credential sync without touching secret files.\n\n"
        "## 2. Prevent 7-Day Refresh Token Expiration\n"
        f"- Open [Google Auth Audience]({audience_url}) in Google Cloud Console.\n"
        "- Apps kept in **Testing** mode expire refresh tokens after **7 days** "
        "(`invalid_grant`).\n"
        "- Click **Publish App** to switch Publishing Status to **In production** "
        "(for personal single-user setups, leave the App Logo blank and proceed through the "
        "unverified app confirmation during OAuth consent).\n\n"
        "## 3. Re-authenticate Local OAuth2 Tokens\n"
        "- Two-step headless / SSH flow:\n"
        "  1. `alfred auth-google --print-url`\n"
        '  2. `alfred auth-google --redirect-url "<redirect_url>"`\n'
        "- Or run `alfred auth-google --no-browser` over interactive SSH (or "
        "`alfred auth-google` locally). Primary re-auth automatically synchronizes unified "
        "secondary credentials.\n"
        "- If a dedicated agent OAuth client is configured, also run "
        "`alfred auth-google --agent --print-url`.\n"
    )


def _is_verified_google_success(job: RoutineJobRun) -> bool:
    """Return True only when a Google job succeeded against a Google Workspace API."""
    if job.job_name in {"inbox_poll", "drive_watcher"}:
        return job.status in {"OK", "NO_CHANGES"}
    if job.job_name in {"drive_delta_sync", "instance_drive_backup"}:
        return job.status == "OK"
    return False


def _open_routine_oauth_alert(
    state_store: StateStore,
    agy_manager: AgySessionManager,
    failed_oauth: Sequence[RoutineJobRun],
    paths: AlfredPaths | None,
    settings: AlfredSettings | None,
) -> str:
    """Create a workspace-routed Gate session and persist OAuth alert state."""
    target_ws = resolve_routine_alert_workspace(failed_oauth, settings=settings)
    project_id = read_client_project_id(paths.secrets_dir) if paths is not None else ""
    plan_md = build_oauth_reauth_alert_markdown(
        failed_oauth, project_id=project_id, target_workspace=target_ws
    )
    spawn_live = settings.routines.spawn_agy if settings is not None else False
    rec = agy_manager.create_session(
        workspace=target_ws,
        source_message_id="oauth_reauth",
        implementation_plan_md=plan_md,
        spawn_live=spawn_live,
        title="[Action] Google OAuth2 Re-authentication Required",
    )
    triggered_at = utc_now_iso()
    state_store.routines.update(
        lambda st: st.model_copy(
            update={
                "oauth_alert_active": True,
                "oauth_alert_session_id": rec.session_id,
                "oauth_alert_triggered_at": triggered_at,
                "oauth_alert_workspace": target_ws,
                "oauth_alert_sessions": {**st.oauth_alert_sessions, target_ws: rec.session_id},
            }
        )
    )
    return rec.session_id


def _clear_routine_oauth_alert(state_store: StateStore) -> None:
    """Clear active OAuth alert markers after a verified Google routine success."""
    state_store.routines.update(
        lambda st: st.model_copy(
            update={
                "oauth_alert_active": False,
                "oauth_alert_session_id": "",
                "oauth_alert_triggered_at": "",
                "oauth_alert_workspace": "",
                "oauth_alert_sessions": {},
            }
        )
    )


def reconcile_routine_oauth_alert(
    state_store: StateStore,
    agy_manager: AgySessionManager | None,
    jobs: Sequence[RoutineJobRun],
    paths: AlfredPaths | None = None,
    settings: AlfredSettings | None = None,
) -> str | None:
    """Open/dedupe a workspace-routed Gate on Google OAuth2 failures and clear on recovery.

    Args:
        state_store: Atomic StateStore managing RoutineExecutionState.
        agy_manager: Optional AgySessionManager for creating the workspace alert Gate session.
        jobs: RoutineJobRun outcomes produced during the current routine tick.
        paths: Optional AlfredPaths used to resolve client JSON project_id.
        settings: Optional AlfredSettings used to determine routines.spawn_agy and workspaces.

    Returns:
        Active alert session ID when an alert is open, or None when healthy/unavailable.
    """
    failed_oauth = [
        job
        for job in jobs
        if job.job_name in GOOGLE_ROUTINE_JOBS
        and job.status == "ERROR"
        and is_oauth_failure_details(job.details)
    ]
    healthy_ok = any(_is_verified_google_success(job) for job in jobs)
    state = state_store.routines.load()
    if failed_oauth:
        if not state.oauth_alert_active and agy_manager is not None:
            return _open_routine_oauth_alert(
                state_store, agy_manager, failed_oauth, paths, settings
            )
        return state.oauth_alert_session_id or None

    if healthy_ok and state.oauth_alert_active:
        _clear_routine_oauth_alert(state_store)
    return None
