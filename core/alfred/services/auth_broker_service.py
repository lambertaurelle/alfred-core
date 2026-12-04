"""Centralized Google OAuth2 auth broker, locking, credential sync, and secret redaction."""

from __future__ import annotations

import fcntl
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from google.auth.exceptions import RefreshError

from alfred.domain.auth_models import (
    AuthCredentialMode,
    AuthFailureEnvelope,
    AuthStatusReport,
)
from alfred.domain.models import DEFAULT_WORKSPACES, AlfredPaths, AlfredSettings
from alfred.repositories.state_store import StateStore
from alfred.services.auth_broker_helpers import (
    compute_tokens_synchronized,
    extract_error_code_from_text,
    extract_raw_scopes,
    is_valid_token_dict,
    perform_unified_token_sync,
    read_json_dict,
    redact_auth_text,
)
from alfred.services.gcp_sdk_helpers import read_client_project_id
from alfred.services.routine_oauth_alert import GOOGLE_ROUTINE_JOBS, is_oauth_failure_details

if TYPE_CHECKING:
    from alfred.services.google_auth import GoogleOAuthService

_OAUTH_LOCK_GUARD = threading.Lock()
_OAUTH_RLOCKS: dict[Path, threading.RLock] = {}
_OAUTH_HANDLES: dict[tuple[Path, int], tuple[IO[str], int]] = {}

_SAFE_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_COMMAND_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UNSAFE_CWD_CHARS: tuple[str, ...] = ("\r", "\n", "\x00", ";", "|", "&", "$", "`", "<", ">")


@contextmanager
def acquire_google_oauth_lock(state_dir: Path) -> Iterator[None]:
    """Acquire a reentrant thread-and-process exclusive lock for Google OAuth2 files.

    Args:
        state_dir: Alfred local state directory containing locks/.

    Yields:
        None while holding both the per-path RLock and exclusive fcntl flock.
    """
    locks_dir = state_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (locks_dir / "alfred_google_oauth.lock").resolve()
    with _OAUTH_LOCK_GUARD:
        rlock = _OAUTH_RLOCKS.setdefault(lock_file, threading.RLock())
    rlock.acquire()
    key = (lock_file, threading.get_ident())
    try:
        with _OAUTH_LOCK_GUARD:
            entry = _OAUTH_HANDLES.get(key)
        if entry is None:
            handle = lock_file.open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                handle.close()
                raise
            with _OAUTH_LOCK_GUARD:
                _OAUTH_HANDLES[key] = (handle, 1)
        else:
            with _OAUTH_LOCK_GUARD:
                _OAUTH_HANDLES[key] = (entry[0], entry[1] + 1)
        try:
            yield
        finally:
            closing_handle: IO[str] | None = None
            with _OAUTH_LOCK_GUARD:
                cur_handle, cur_depth = _OAUTH_HANDLES[key]
                if cur_depth > 1:
                    _OAUTH_HANDLES[key] = (cur_handle, cur_depth - 1)
                else:
                    _OAUTH_HANDLES.pop(key, None)
                    closing_handle = cur_handle
            if closing_handle is not None:
                try:
                    fcntl.flock(closing_handle.fileno(), fcntl.LOCK_UN)
                finally:
                    closing_handle.close()
    finally:
        rlock.release()


class AuthBrokerService:
    """Centralized broker for OAuth status diagnostics, credential sync, and alert redaction."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings | None = None,
        state_store: StateStore | None = None,
        oauth_service: GoogleOAuthService | None = None,
    ) -> None:
        """Initialize the centralized auth broker service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Optional runtime AlfredSettings (defaults to AlfredSettings.load).
            state_store: Optional StateStore for reading routine OAuth error state.
            oauth_service: Optional GoogleOAuthService instance.
        """
        self._paths = paths
        self._settings = settings or AlfredSettings.load(paths)
        self._store = state_store or StateStore(paths)
        if oauth_service is not None:
            self._oauth = oauth_service
        else:
            from alfred.services.google_auth import GoogleOAuthService

            self._oauth = GoogleOAuthService(paths, self._settings)

    def resolve_calling_workspace(
        self,
        explicit_workspace: str = "",
        cwd: str | Path | None = None,
    ) -> str:
        """Resolve and validate the calling Antigravity workspace slug safely.

        Args:
            explicit_workspace: Optional explicit workspace role or slug from CLI flags.
            cwd: Optional working directory path override (defaults to Path.cwd()).

        Returns:
            Canonical validated workspace slug (falls back to 'alfred-life').
        """
        fallback = self._settings.workspaces.get("life", "alfred-life")
        canon_map = self._canonical_workspace_map()
        raw_explicit = explicit_workspace.strip() if isinstance(explicit_workspace, str) else ""
        if raw_explicit:
            if not _SAFE_WORKSPACE_RE.fullmatch(raw_explicit):
                return fallback
            return canon_map.get(raw_explicit.lower(), fallback)

        raw_cwd = self._safe_cwd_string(cwd)
        if not raw_cwd or len(raw_cwd) > 1024 or ".." in raw_cwd:
            return fallback
        if any(ch in raw_cwd for ch in _UNSAFE_CWD_CHARS):
            return fallback
        parts = Path(raw_cwd).parts
        for idx in range(len(parts) - 1):
            if parts[idx] == "workspaces":
                seg = parts[idx + 1]
                if _SAFE_WORKSPACE_RE.fullmatch(seg) and seg.lower() in canon_map:
                    return canon_map[seg.lower()]
        slug_values = {slug.lower(): slug for slug in self._settings.workspaces.values()}
        for part in reversed(parts):
            low = part.lower()
            if _SAFE_WORKSPACE_RE.fullmatch(part) and low in slug_values:
                return slug_values[low]
        return fallback

    def sync_unified_credentials(self, source_agent: bool = False) -> bool:
        """Unify primary and secondary OAuth credential files under lock when safe.

        Args:
            source_agent: When True, copy agent_token.json -> token.json; else reverse.

        Returns:
            True when unified credentials were synchronized, False otherwise.
        """
        with acquire_google_oauth_lock(self._paths.state_dir):
            return perform_unified_token_sync(
                self._paths,
                self._oauth.has_distinct_agent_oauth_client(),
                source_agent=source_agent,
            )

    def inspect_status(
        self,
        calling_workspace: str = "",
        probe: bool = False,
    ) -> AuthStatusReport:
        """Inspect OAuth credentials, synchronization, scopes, project ID, & optional probe.

        Args:
            calling_workspace: Optional caller workspace role or slug.
            probe: When True, verify active credentials (and refresh if expired) under lock.

        Returns:
            Frozen sanitized AuthStatusReport safe for stdout JSON and agent reasoning.
        """
        ws = self.resolve_calling_workspace(calling_workspace)
        distinct_agent = self._oauth.has_distinct_agent_oauth_client()
        cred_mode = (
            AuthCredentialMode.SEPARATE_AGENT_CLIENT
            if distinct_agent
            else AuthCredentialMode.UNIFIED_SINGLE_TOKEN
        )
        prim_file = self._paths.secrets_dir / "token.json"
        ag_file = self._paths.secrets_dir / "agent_token.json"
        prim_present, ag_present = prim_file.is_file(), ag_file.is_file()
        tokens_synced = compute_tokens_synchronized(
            prim_file, ag_file, prim_present, ag_present, distinct_agent
        )
        project_id = read_client_project_id(self._paths.secrets_dir)
        audience_url = self._build_audience_url(project_id)
        healthy, missing_scopes, err_code, err_detail = self._evaluate_credential_health(
            prim_file=prim_file,
            ag_file=ag_file,
            prim_present=prim_present,
            ag_present=ag_present,
            distinct_agent=distinct_agent,
            probe=probe,
        )
        return AuthStatusReport(
            healthy=healthy,
            calling_workspace=ws,
            credential_mode=cred_mode,
            primary_present=prim_present,
            agent_present=ag_present,
            distinct_agent_client=distinct_agent,
            tokens_synchronized=tokens_synced,
            probed=probe,
            missing_scopes=missing_scopes,
            gcp_project_id=project_id,
            error_code=err_code,
            error_detail=err_detail,
            audience_url=audience_url,
        )

    def is_oauth_exception(self, exc: BaseException) -> bool:
        """Return True when exc represents a Google OAuth2 credential or refresh failure.

        Args:
            exc: Caught exception instance.

        Returns:
            Boolean classification flag.
        """
        if isinstance(exc, RefreshError):
            return True
        exc_type = type(exc)
        if exc_type.__module__.startswith("google.auth") or exc_type.__name__ in {
            "RefreshError",
            "GoogleAuthError",
        }:
            return True
        return is_oauth_failure_details(str(exc))

    def build_failure_envelope(
        self,
        exc: BaseException,
        calling_workspace: str = "",
        command: str = "",
    ) -> AuthFailureEnvelope:
        """Build a sanitized AuthFailureEnvelope stderr alert from an OAuth exception.

        Args:
            exc: Caught OAuth exception instance.
            calling_workspace: Optional calling workspace role or slug.
            command: Optional CLI subcommand name that failed.

        Returns:
            Frozen sanitized AuthFailureEnvelope with zero leaked secrets.
        """
        ws = self.resolve_calling_workspace(calling_workspace)
        clean_cmd = command.strip() if isinstance(command, str) else ""
        safe_cmd = clean_cmd if _SAFE_COMMAND_RE.fullmatch(clean_cmd) else ""
        raw_msg = str(exc) or type(exc).__name__
        project_id = read_client_project_id(self._paths.secrets_dir)
        return AuthFailureEnvelope(
            calling_workspace=ws,
            command=safe_cmd,
            error_code=extract_error_code_from_text(raw_msg),
            summary=redact_auth_text(self._paths.secrets_dir, raw_msg, max_len=300),
            audience_url=self._build_audience_url(project_id),
        )

    def _canonical_workspace_map(self) -> dict[str, str]:
        """Build lowercase mapping from role/slug aliases to canonical workspace slugs."""
        merged = {**DEFAULT_WORKSPACES, **self._settings.workspaces}
        mapping: dict[str, str] = {}
        for role, slug in merged.items():
            mapping[role.lower()] = slug
            mapping[slug.lower()] = slug
            mapping[f"alfred-{role.lower()}"] = slug
        return mapping

    def _safe_cwd_string(self, cwd: str | Path | None) -> str:
        """Convert optional cwd argument or Path.cwd() into a string safely."""
        if cwd is not None:
            return str(cwd)
        try:
            return str(Path.cwd())
        except OSError:
            return ""

    def _build_audience_url(self, project_id: str) -> str:
        """Build Google Cloud Auth Audience console link with optional ?project= query."""
        q = f"?project={project_id}" if project_id else ""
        return f"https://console.cloud.google.com/auth/audience{q}"

    def _evaluate_credential_health(
        self,
        *,
        prim_file: Path,
        ag_file: Path,
        prim_present: bool,
        ag_present: bool,
        distinct_agent: bool,
        probe: bool,
    ) -> tuple[bool, list[str], str, str]:
        """Inspect credential structure, scopes, routine errors, and optional live probe."""
        if not prim_present and not ag_present:
            msg = "No Google OAuth2 credentials found; run 'alfred auth-google --print-url'."
            return (
                False,
                [],
                "missing_credentials",
                redact_auth_text(self._paths.secrets_dir, msg, max_len=300),
            )
        prim_raw = read_json_dict(prim_file) if prim_present else None
        ag_raw = read_json_dict(ag_file) if ag_present else None
        primary_bad = prim_present and not is_valid_token_dict(prim_raw)
        fallback_bad = not prim_present and not is_valid_token_dict(ag_raw)
        agent_bad = distinct_agent and ag_present and not is_valid_token_dict(ag_raw)
        if primary_bad or fallback_bad or agent_bad:
            msg = "Malformed Google OAuth2 credentials; run 'alfred auth-google --print-url'."
            return (
                False,
                [],
                "malformed_credentials",
                redact_auth_text(self._paths.secrets_dir, msg, max_len=300),
            )

        active_raw = prim_raw if prim_raw is not None else ag_raw
        missing_scopes = self._compute_missing_scopes(active_raw)
        if probe:
            probe_err = self._run_live_probe(prim_present, ag_present, distinct_agent)
            if probe_err is not None:
                return False, missing_scopes, probe_err[0], probe_err[1]
        elif not missing_scopes:
            routine_err = self._find_routine_oauth_error()
            if routine_err is not None:
                return False, missing_scopes, routine_err[0], routine_err[1]

        if missing_scopes:
            msg = f"Missing {len(missing_scopes)} required OAuth2 scope(s)."
            return False, missing_scopes, "missing_scopes", msg
        return True, [], "", ""

    def _compute_missing_scopes(self, raw: dict[str, Any] | None) -> list[str]:
        """Compute missing required OAuth2 scopes when scope metadata is present."""
        if raw is None or ("scopes" not in raw and "scope" not in raw):
            return []
        granted = extract_raw_scopes(raw)
        return [s for s in self._settings.oauth_scopes if s not in granted]

    def _run_live_probe(
        self,
        prim_present: bool,
        ag_present: bool,
        distinct_agent: bool,
    ) -> tuple[str, str] | None:
        """Probe primary (and distinct agent if configured) credentials under OAuth lock."""
        try:
            with acquire_google_oauth_lock(self._paths.state_dir):
                if prim_present:
                    self._oauth._load_single_credentials(agent=False)
                else:
                    self._oauth._load_single_credentials(agent=True)
                if distinct_agent and ag_present:
                    self._oauth._load_single_credentials(agent=True)
        except (RuntimeError, RefreshError, OSError, ValueError) as exc:
            raw_msg = str(exc) or type(exc).__name__
            return (
                extract_error_code_from_text(raw_msg),
                redact_auth_text(self._paths.secrets_dir, raw_msg, max_len=300),
            )
        return None

    def _find_routine_oauth_error(self) -> tuple[str, str] | None:
        """Inspect StateStore routine last_runs for active Google OAuth2 errors."""
        last_runs = self._store.routines.load().last_runs
        for job_name in sorted(GOOGLE_ROUTINE_JOBS):
            run = last_runs.get(job_name)
            if run is not None and run.status == "ERROR" and is_oauth_failure_details(run.details):
                return (
                    extract_error_code_from_text(run.details),
                    redact_auth_text(self._paths.secrets_dir, run.details, max_len=300),
                )
        return None
