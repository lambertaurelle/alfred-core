"""Unit tests for Inbox, OAuth2 resilience, Workspace MCP adapters, & onboarding health."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.onboarding_models import GcloudStatus
from alfred.domain.routine_models import RoutineExecutionState, RoutineJobRun
from alfred.repositories.state_store import StateStore
from alfred.services import workspace_mcp_mail_drive_adapters as mail_drive_mcp
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.gcp_bootstrap_service import GcpBootstrapService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.inbox_booking_detector import is_automated_correspondent_address
from alfred.services.onboarding_service import OnboardingService


def _refresh_err(message: str) -> BaseException:
    """Construct a google.auth RefreshError without mypy untyped-call noise."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _write_token_json(
    target: Path,
    *,
    token: str,
    refresh_token: str,
    expiry: str,
    client_id: str = "shared-cid-01",
    client_secret: str = "shared-csec-01",
    scopes: list[str] | None = None,
) -> Path:
    """Write a synthetic OAuth2 token JSON file with strict 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "token": token,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": client_id,
        "client_secret": client_secret,
        "expiry": expiry,
    }
    if scopes is not None:
        payload["scopes"] = list(scopes)
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)
    return target


def _write_client_json(
    target: Path,
    *,
    section: str = "installed",
    client_id: str = "shared-cid-01",
    client_secret: str = "shared-csec-01",
    project_id: str | None = "alfred-test-proj-01",
) -> Path:
    """Write a synthetic Google OAuth2 Desktop/Web client JSON file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    body: dict[str, Any] = {"client_id": client_id, "client_secret": client_secret}
    if project_id is not None:
        body["project_id"] = project_id
    target.write_text(json.dumps({section: body}), encoding="utf-8")
    target.chmod(0o600)
    return target


class _StubMcpClient:
    """In-memory WorkspaceMcpClient double recording tool calls and canned responses."""

    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        """Store canned responses keyed by (surface, tool_name)."""
        self._responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def call_tool(
        self, surface: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Record tool invocation arguments and return the matching canned response."""
        args = dict(arguments or {})
        self.calls.append((surface, tool_name, args))
        val = self._responses.get((surface, tool_name))
        return val(args) if callable(val) else val


def test_oauth_load_credentials_failover_primary_to_agent_and_self_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail over primary -> agent on RefreshError and self-heal primary file at 0600."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    primary = _write_token_json(
        paths.secrets_dir / "token.json",
        token="expired_prim_tok",
        refresh_token="broken_prim_ref",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    _write_token_json(
        paths.secrets_dir / "agent_token.json",
        token="healthy_agent_tok",
        refresh_token="healthy_agent_ref",
        expiry="2099-12-31T23:59:59Z",
        scopes=settings.oauth_scopes,
    )
    primary.chmod(0o644)

    def _fake_refresh(self: Credentials, _request: Any) -> None:
        """Raise invalid_grant for the broken primary refresh token."""
        if self.refresh_token == "broken_prim_ref":
            raise _refresh_err("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(Credentials, "refresh", _fake_refresh)
    creds = GoogleOAuthService(paths, settings).load_credentials(agent=False)
    assert creds.token == "healthy_agent_tok"
    assert (primary.stat().st_mode & 0o777) == 0o600
    healed = json.loads(primary.read_text(encoding="utf-8"))
    assert healed["token"] == "healthy_agent_tok"
    assert healed["refresh_token"] == "healthy_agent_ref"


def test_oauth_load_credentials_failover_agent_to_primary_and_self_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail over agent -> primary on missing file or RefreshError and self-heal agent file."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    _write_token_json(
        paths.secrets_dir / "token.json",
        token="healthy_prim_tok",
        refresh_token="healthy_prim_ref",
        expiry="2099-12-31T23:59:59Z",
        scopes=settings.oauth_scopes,
    )
    agent_file = paths.secrets_dir / "agent_token.json"

    creds_missing = GoogleOAuthService(paths, settings).load_credentials(agent=True)
    assert creds_missing.token == "healthy_prim_tok"
    assert agent_file.is_file() and (agent_file.stat().st_mode & 0o777) == 0o600

    _write_token_json(
        agent_file,
        token="expired_ag_tok",
        refresh_token="broken_ag_ref",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    agent_file.chmod(0o644)

    def _fake_refresh(self: Credentials, _request: Any) -> None:
        """Raise invalid_grant for the broken agent refresh token."""
        if self.refresh_token == "broken_ag_ref":
            raise _refresh_err("invalid_grant")

    monkeypatch.setattr(Credentials, "refresh", _fake_refresh)
    creds_refreshed = GoogleOAuthService(paths, settings).load_credentials(agent=True)
    assert creds_refreshed.token == "healthy_prim_tok"
    assert (agent_file.stat().st_mode & 0o777) == 0o600
    assert json.loads(agent_file.read_text(encoding="utf-8"))["token"] == "healthy_prim_tok"


def test_oauth_load_credentials_refuses_failover_when_scope_missing_or_both_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject failover and re-raise original error if alternate lacks scopes or fails."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    primary = _write_token_json(
        paths.secrets_dir / "token.json",
        token="expired_prim",
        refresh_token="broken_prim",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    reduced = [
        s for s in settings.oauth_scopes if s != "https://www.googleapis.com/auth/gmail.modify"
    ]
    _write_token_json(
        paths.secrets_dir / "agent_token.json",
        token="partial_agent_tok",
        refresh_token="partial_agent_ref",
        expiry="2099-12-31T23:59:59Z",
        scopes=reduced,
    )

    def _fake_refresh(self: Credentials, _request: Any) -> None:
        """Fail refresh for broken tokens while leaving healthy tokens intact."""
        if str(self.refresh_token).startswith("broken_"):
            raise _refresh_err("invalid_grant")

    monkeypatch.setattr(Credentials, "refresh", _fake_refresh)
    svc = GoogleOAuthService(paths, settings)
    with pytest.raises(RefreshError, match="invalid_grant"):
        svc.load_credentials(agent=False)
    assert json.loads(primary.read_text(encoding="utf-8"))["refresh_token"] == "broken_prim"

    _write_token_json(
        paths.secrets_dir / "agent_token.json",
        token="expired_agent",
        refresh_token="broken_agent",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    with pytest.raises(RefreshError, match="invalid_grant"):
        svc.load_credentials(agent=False)

    primary.unlink()
    with pytest.raises(RuntimeError, match="missing"):
        svc.load_credentials(agent=False)


def _seed_onboarding_secrets(
    paths: AlfredPaths, settings: AlfredSettings, *, section: str, project_id: str, tag: str
) -> None:
    """Seed client JSON and full-scope token JSON with tagged synthetic secret values."""
    client_name = "client_secret.json" if section == "web" else "client_secrets.json"
    _write_client_json(
        paths.secrets_dir / client_name,
        section=section,
        client_secret=f"RAW_CLIENT_SEC_{tag}",
        project_id=project_id,
    )
    _write_token_json(
        paths.secrets_dir / "token.json",
        token=f"RAW_ACCESS_{tag}",
        refresh_token=f"RAW_REFRESH_{tag}",
        expiry="2099-12-31T23:59:59Z",
        client_secret=f"RAW_CLIENT_SEC_{tag}",
        scopes=settings.oauth_scopes,
    )


def _set_inbox_run_error(store: StateStore, details: str) -> None:
    """Persist a single inbox_poll ERROR record in RoutineExecutionState."""
    store.routines.save(
        RoutineExecutionState(
            last_runs={
                "inbox_poll": RoutineJobRun(
                    job_name="inbox_poll", status="ERROR", details=details
                )
            }
        )
    )


def test_onboarding_inspect_live_status_oauth_health_and_project_id_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expose oauth_healthy, oauth_error, and client-JSON project_id fallback safely."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        GcpBootstrapService, "inspect_gcloud", lambda _self: GcloudStatus(installed=False)
    )
    paths = AlfredPaths.from_env(tmp_path / "fresh")
    settings, store = AlfredSettings(), StateStore(paths)
    fresh = OnboardingService(paths, settings, store).inspect_live_status()
    assert fresh["oauth_healthy"] is False
    assert isinstance(fresh["oauth_error"], str) and fresh["oauth_error"]
    assert fresh["gcp_project_id"] == ""

    _seed_onboarding_secrets(
        paths, settings, section="installed", project_id="alfred-test-proj-01", tag="INST"
    )
    healthy = OnboardingService(paths, settings, store).inspect_live_status()
    assert healthy["oauth_healthy"] is True and healthy["oauth_error"] == ""
    assert healthy["gcp_project_id"] == "alfred-test-proj-01"

    _set_inbox_run_error(store, "RefreshError: invalid_grant: Token has been expired or revoked.")
    unhealthy = OnboardingService(paths, settings, store).inspect_live_status()
    assert unhealthy["oauth_healthy"] is False and "invalid_grant" in unhealthy["oauth_error"]

    _set_inbox_run_error(store, "TimeoutError: Gmail timed out")
    transient = OnboardingService(paths, settings, store).inspect_live_status()
    assert transient["oauth_healthy"] is True and transient["oauth_error"] == ""

    paths_web = AlfredPaths.from_env(tmp_path / "web")
    _seed_onboarding_secrets(
        paths_web, settings, section="web", project_id="alfred-web-proj-02", tag="WEB"
    )
    web_status = OnboardingService(paths_web, settings, StateStore(paths_web)).inspect_live_status()
    assert web_status["gcp_project_id"] == "alfred-web-proj-02"
    dumped = json.dumps([healthy, unhealthy, web_status])
    secrets = (
        "RAW_CLIENT_SEC_INST",
        "RAW_ACCESS_INST",
        "RAW_REFRESH_INST",
        "RAW_CLIENT_SEC_WEB",
    )
    for secret in secrets:
        assert secret not in dumped


def test_onboarding_render_oauth_guide_audience_link_and_testing_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Include /auth/audience link with ?project= and 7-day Testing vs Production warning."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        GcpBootstrapService, "inspect_gcloud", lambda _self: GcloudStatus(installed=False)
    )
    paths = AlfredPaths.from_env(tmp_path)
    svc = OnboardingService(paths, AlfredSettings(), StateStore(paths))
    guide_plain = svc.render_oauth_guide()
    assert "https://console.cloud.google.com/auth/audience" in guide_plain
    assert "Testing" in guide_plain
    assert re.search(r"7[- ]day", guide_plain, re.IGNORECASE)
    assert "In production" in guide_plain
    assert "Publish App" in guide_plain

    _write_client_json(
        paths.secrets_dir / "client_secrets.json", project_id="alfred-test-proj-01"
    )
    guide_proj = svc.render_oauth_guide()
    audience_proj_url = (
        "https://console.cloud.google.com/auth/audience?project=alfred-test-proj-01"
    )
    assert audience_proj_url in guide_proj


def test_routine_execution_state_defaults_and_legacy_deserialization(tmp_path: Path) -> None:
    """Verify RoutineExecutionState OAuth alert defaults and legacy JSON deserialization."""
    default_state = RoutineExecutionState()
    assert default_state.oauth_alert_active is False
    assert default_state.oauth_alert_session_id == ""
    assert default_state.oauth_alert_triggered_at == ""
    assert default_state.oauth_alert_workspace == ""
    assert default_state.oauth_alert_sessions == {}

    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    state_file = paths.state_dir / "routine_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps(
            {
                "completed_periods": {"daily_backup": "2026-12-01"},
                "last_runs": {"inbox_poll": {"job_name": "inbox_poll", "status": "OK"}},
            }
        ),
        encoding="utf-8",
    )
    loaded = store.routines.load()
    assert loaded.oauth_alert_active is False
    assert loaded.oauth_alert_session_id == ""
    assert loaded.oauth_alert_triggered_at == ""
    assert loaded.oauth_alert_workspace == ""
    assert loaded.oauth_alert_sessions == {}


def test_routine_oauth_alert_helpers_classify_open_dedupe_and_clear(tmp_path: Path) -> None:
    """Verify is_oauth_failure_details and reconcile_routine_oauth_alert lifecycle."""
    from alfred.services.routine_oauth_alert import (
        is_oauth_failure_details,
        reconcile_routine_oauth_alert,
    )

    for bad_msg in (
        "RefreshError: invalid_grant: Token has been expired or revoked.",
        "Google OAuth2 token.json is missing; run 'alfred auth-google'.",
        "Google OAuth2 agent_token.json is invalid/expired without refresh_token.",
    ):
        assert is_oauth_failure_details(bad_msg) is True
    for transient_msg in ("", "TimeoutError: timed out", "HTTP 503 Service Unavailable"):
        assert is_oauth_failure_details(transient_msg) is False

    paths, settings = AlfredPaths.from_env(tmp_path), AlfredSettings()
    store = StateStore(paths)
    agy = AgySessionManager(paths, settings, store)
    assert agy.agy_data_dir == paths.state_dir / "_pytest_agy_sandbox"
    assert agy._locate_agy_binary() is None
    fail_run = [
        RoutineJobRun(
            job_name="inbox_poll", status="ERROR", details="RefreshError: invalid_grant"
        )
    ]
    reconcile_routine_oauth_alert(
        state_store=store, agy_manager=agy, jobs=fail_run, paths=paths, settings=settings
    )
    after_fail = store.routines.load()
    assert after_fail.oauth_alert_active is True
    assert after_fail.oauth_alert_session_id and after_fail.oauth_alert_triggered_at
    assert after_fail.oauth_alert_workspace == "alfred-inbox"
    assert after_fail.oauth_alert_sessions == {"alfred-inbox": after_fail.oauth_alert_session_id}
    sessions = store.conversations.load().sessions
    assert len(sessions) == 1
    assert sessions[after_fail.oauth_alert_session_id].workspace == "alfred-inbox"
    assert (
        sessions[after_fail.oauth_alert_session_id].title
        == "[Action] Google OAuth2 Re-authentication Required"
    )

    reconcile_routine_oauth_alert(
        state_store=store, agy_manager=agy, jobs=fail_run, paths=paths, settings=settings
    )
    assert len(store.conversations.load().sessions) == 1

    ok_run = [RoutineJobRun(job_name="inbox_poll", status="NO_CHANGES", details="0 new emails")]
    reconcile_routine_oauth_alert(
        state_store=store, agy_manager=agy, jobs=ok_run, paths=paths, settings=settings
    )
    after_ok = store.routines.load()
    assert after_ok.oauth_alert_active is False
    assert after_ok.oauth_alert_workspace == "" and after_ok.oauth_alert_sessions == {}


def test_workspace_mcp_mail_drive_adapters_schema_compliance() -> None:
    """Verify pageSize clamping, parseaddr/no-threadId/replyToMessageId, and textContent."""
    stub = _StubMcpClient(
        {
            ("gmail", "search_threads"): {"threads": []},
            ("gmail", "create_draft"): {"id": "dr_mcp_1"},
            ("gmail", "update_draft"): {"id": "dr_mcp_1"},
            ("drive", "search_files"): {"files": [{"id": "f_existing_1"}]},
            ("drive", "upload_file_revision"): {"id": "f_existing_1"},
        }
    )

    mail_drive_mcp.search_threads(stub, "from:alice@example.com", max_results=12)
    mail_drive_mcp.search_threads(stub, "from:alice@example.com", max_results=80)
    search_calls = [args for _, tool, args in stub.calls if tool == "search_threads"]
    assert search_calls[0] == {"query": "from:alice@example.com", "pageSize": 12}
    assert search_calls[1] == {"query": "from:alice@example.com", "pageSize": 50}
    assert all("maxResults" not in args for args in search_calls)

    draft_id = mail_drive_mcp.create_draft(
        stub,
        "th_ignored_1",
        "Customer Support <owner.support@support.example.fr>",
        "Re: Order #42",
        "Hello, please hold the shipment.",
        reply_to_message_id="msg_1",
    )
    assert draft_id == "dr_mcp_1"
    mail_drive_mcp.create_draft(
        stub, "th_ignored_2", "contact@example.com", "Re: Follow-up", "Body", "msg_pos_2"
    )
    create_calls = [args for _, tool, args in stub.calls if tool == "create_draft"]
    assert create_calls[0]["to"] == ["owner.support@support.example.fr"]
    assert create_calls[0]["replyToMessageId"] == "msg_1"
    assert "threadId" not in create_calls[0]
    assert create_calls[1]["replyToMessageId"] == "msg_pos_2"
    assert "threadId" not in create_calls[1]

    upd_id = mail_drive_mcp.update_draft(
        stub,
        "dr_mcp_1",
        "th_ignored_1",
        "Customer Support <owner.support@support.example.fr>",
        "Re: Order #42",
        "Updated body.",
    )
    assert upd_id == "dr_mcp_1"
    upd_args = next(args for _, tool, args in stub.calls if tool == "update_draft")
    assert upd_args["to"] == ["owner.support@support.example.fr"]
    assert "threadId" not in upd_args

    bak_id = mail_drive_mcp.backup_markdown_to_drive(
        stub, "01_ref.md", "---\nid: ref\n---\nBody\n", referentiel_folder_id="fld_ref_1"
    )
    assert bak_id == "f_existing_1"
    rev_args = next(args for _, tool, args in stub.calls if tool == "upload_file_revision")
    assert rev_args["fileId"] == "f_existing_1"
    assert rev_args["textContent"] == "---\nid: ref\n---\nBody\n"
    assert "content" not in rev_args


def test_inbox_booking_detector_automated_correspondent_addresses() -> None:
    """Detect automated order/tracking local-parts while preserving human support addresses."""
    for automated in (
        "confirmation-commande@example.fr",
        "Service Commandes <confirmation-commande@example.fr>",
        "order-confirmation@example.com",
        "order-update@example.com",
        "shipment-tracking@example.com",
        "avisage-ne-pas-repondre@example.fr",
    ):
        assert is_automated_correspondent_address(automated) is True

    for human in (
        "owner.support@support.example.fr",
        "Customer Support <owner.support@support.example.fr>",
        "contact@example.com",
    ):
        assert is_automated_correspondent_address(human) is False
