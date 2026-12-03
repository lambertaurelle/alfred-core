"""Google OAuth2 routine failure detection, onboarding Gate alerts, and auto-recovery."""

from __future__ import annotations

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


def build_oauth_reauth_alert_markdown(
    failed_jobs: Sequence[RoutineJobRun],
    project_id: str = "",
) -> str:
    """Build an English Gate Markdown alert explaining OAuth2 expiry and re-authentication.

    Args:
        failed_jobs: Google routine jobs whose latest tick failed with an OAuth2 error.
        project_id: Optional validated Google Cloud project ID for direct Console links.

    Returns:
        Markdown Gate plan string with GCP Audience link and CLI re-auth commands.
    """
    q = f"?project={project_id.strip()}" if project_id.strip() else ""
    audience_url = f"https://console.cloud.google.com/auth/audience{q}"
    job_lines = "\n".join(
        f"- `{job.job_name}` (`{job.status}`): {' '.join(job.details.split())[:200]}"
        for job in failed_jobs
    )
    return (
        "# Google OAuth2 Re-authentication Required\n\n"
        "Periodic Google Workspace routines reported an OAuth2 credential or refresh failure:\n"
        f"{job_lines or '- (Unknown Google routine error)'}\n\n"
        "## 1. Prevent 7-Day Refresh Token Expiration\n"
        f"- Open [Google Auth Audience]({audience_url}) in Google Cloud Console.\n"
        "- Apps kept in **Testing** mode expire refresh tokens after **7 days** "
        "(`invalid_grant`).\n"
        "- Click **Publish App** to switch Publishing Status to **In production** "
        "(for personal single-user setups, leave the App Logo blank and proceed through the "
        "unverified app confirmation during OAuth consent).\n\n"
        "## 2. Re-authenticate Local OAuth2 Tokens\n"
        "- Run `alfred auth-google --no-browser` over SSH/headless (or `alfred auth-google` "
        "locally) to refresh primary credentials.\n"
        "- If a dedicated agent OAuth client is configured, also run "
        "`alfred auth-google --agent --no-browser`.\n"
    )


def _is_verified_google_success(job: RoutineJobRun) -> bool:
    """Return True only when a Google job succeeded against a Google Workspace API."""
    if job.job_name in {"inbox_poll", "drive_watcher"}:
        return job.status in {"OK", "NO_CHANGES"}
    if job.job_name in {"drive_delta_sync", "instance_drive_backup"}:
        return job.status == "OK"
    return False


def reconcile_routine_oauth_alert(
    state_store: StateStore,
    agy_manager: AgySessionManager | None,
    jobs: Sequence[RoutineJobRun],
    paths: AlfredPaths | None = None,
    settings: AlfredSettings | None = None,
) -> str | None:
    """Open/dedupe an alfred-onboard Gate on Google OAuth2 failures and clear on recovery.

    Args:
        state_store: Atomic StateStore managing RoutineExecutionState.
        agy_manager: Optional AgySessionManager for creating the alfred-onboard Gate session.
        jobs: RoutineJobRun outcomes produced during the current routine tick.
        paths: Optional AlfredPaths used to resolve client JSON project_id.
        settings: Optional AlfredSettings used to determine routines.spawn_agy.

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
            project_id = read_client_project_id(paths.secrets_dir) if paths is not None else ""
            plan_md = build_oauth_reauth_alert_markdown(failed_oauth, project_id=project_id)
            spawn_live = settings.routines.spawn_agy if settings is not None else False
            rec = agy_manager.create_session(
                workspace="alfred-onboard",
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
                    }
                )
            )
            return rec.session_id
        return state.oauth_alert_session_id or None

    if healthy_ok and state.oauth_alert_active:
        state_store.routines.update(
            lambda st: st.model_copy(
                update={
                    "oauth_alert_active": False,
                    "oauth_alert_session_id": "",
                    "oauth_alert_triggered_at": "",
                }
            )
        )
    return None
