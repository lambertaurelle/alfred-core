"""Swarm adversarial tests for OAuth failover guards, MCP injection, & spawn storms."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, GoogleSyncBookmarks
from alfred.domain.onboarding_models import GcloudStatus
from alfred.domain.routine_models import RoutinesConfig
from alfred.repositories.state_store import StateStore
from alfred.services import workspace_mcp_mail_drive_adapters as mail_drive_mcp
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import DriveService
from alfred.services.gcp_bootstrap_service import GcpBootstrapService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.onboarding_service import OnboardingService
from alfred.services.routine_service import RoutineService


def _refresh_err(message: str) -> BaseException:
    """Construct a google.auth RefreshError without mypy untyped-call noise."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _write_raw(target: Path, content: str) -> Path:
    """Write raw string content to a secret file with 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    target.chmod(0o600)
    return target


def _write_tok(
    target: Path,
    *,
    token: str,
    refresh_token: str,
    expiry: str,
    client_id: str,
    client_secret: str,
    scopes: list[str] | str | None = None,
    use_scope_str: bool = False,
) -> Path:
    """Persist an OAuth2 JSON credential fixture with configurable scopes representation."""
    payload: dict[str, Any] = {
        "token": token,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": client_id,
        "client_secret": client_secret,
        "expiry": expiry,
    }
    if scopes is not None:
        if use_scope_str and isinstance(scopes, list):
            payload["scope"] = " ".join(scopes)
        else:
            payload["scopes"] = scopes
    return _write_raw(target, json.dumps(payload))


class _RecordingMcpStub:
    """Minimal MCP client stub verifying zero calls are made on rejected inputs."""

    def __init__(self) -> None:
        """Initialize recorded tool calls list."""
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def call_tool(
        self, surface: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Capture tool invocation arguments and return an empty canned response."""
        args = dict(arguments or {})
        self.calls.append((surface, tool_name, args))
        return {"threads": []} if tool_name == "search_threads" else {"id": "dr_ok"}


def test_adversarial_scope_downgrade_rejected_despite_in_memory_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject failover if alternate JSON omits a scope despite in-memory creds.scopes override."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    prim = _write_tok(
        paths.secrets_dir / "token.json",
        token="exp_prim",
        refresh_token="broken_prim",
        expiry="2020-01-01T00:00:00Z",
        client_id="cid-1",
        client_secret="sec-1",
        scopes=settings.oauth_scopes,
    )
    _write_tok(
        paths.secrets_dir / "agent_token.json",
        token="drive_only_tok",
        refresh_token="drive_only_ref",
        expiry="2099-12-31T23:59:59Z",
        client_id="cid-1",
        client_secret="sec-1",
        scopes=["https://www.googleapis.com/auth/drive"],
    )

    def _fail_broken(self: Credentials, _req: Any) -> None:
        """Raise invalid_grant for broken refresh tokens."""
        if str(self.refresh_token).startswith("broken_"):
            raise _refresh_err("invalid_grant")

    monkeypatch.setattr(Credentials, "refresh", _fail_broken)
    svc = GoogleOAuthService(paths, settings)
    with pytest.raises(RefreshError, match="invalid_grant"):
        svc.load_credentials(agent=False)
    assert json.loads(prim.read_text(encoding="utf-8"))["refresh_token"] == "broken_prim"

    _write_tok(
        paths.secrets_dir / "token.json",
        token="str_scope_tok",
        refresh_token="str_scope_ref",
        expiry="2099-12-31T23:59:59Z",
        client_id="cid-1",
        client_secret="sec-1",
        scopes=["https://www.googleapis.com/auth/drive"],
        use_scope_str=True,
    )
    ag = _write_tok(
        paths.secrets_dir / "agent_token.json",
        token="exp_ag",
        refresh_token="broken_ag",
        expiry="2020-01-01T00:00:00Z",
        client_id="cid-1",
        client_secret="sec-1",
        scopes=settings.oauth_scopes,
    )
    with pytest.raises(RefreshError, match="invalid_grant"):
        svc.load_credentials(agent=True)
    assert json.loads(ag.read_text(encoding="utf-8"))["refresh_token"] == "broken_ag"


def test_adversarial_cross_client_and_empty_client_overwrite_prevented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prevent disk self-heal overwrite when client_id differs or client credentials are empty."""
    paths, settings = AlfredPaths.from_env(tmp_path), AlfredSettings()
    prim = _write_tok(
        paths.secrets_dir / "token.json",
        token="exp_prim",
        refresh_token="broken_prim",
        expiry="2020-01-01T00:00:00Z",
        client_id="primary-client-111",
        client_secret="prim-sec-111",
        scopes=settings.oauth_scopes,
    )
    _write_tok(
        paths.secrets_dir / "agent_token.json",
        token="agent-ok-tok",
        refresh_token="agent-ok-ref",
        expiry="2099-12-31T23:59:59Z",
        client_id="agent-client-222",
        client_secret="agent-sec-222",
        scopes=settings.oauth_scopes,
    )
    ag_cli_payload = {"installed": {"client_id": "agent-client-222", "client_secret": "ag-sec"}}
    _write_raw(paths.secrets_dir / "agent_client_secrets.json", json.dumps(ag_cli_payload))

    def _fail_broken(self: Credentials, _req: Any) -> None:
        """Raise invalid_grant for broken refresh tokens."""
        if str(self.refresh_token).startswith("broken_"):
            raise _refresh_err("invalid_grant")

    monkeypatch.setattr(Credentials, "refresh", _fail_broken)
    svc = GoogleOAuthService(paths, settings)
    assert svc.load_credentials(agent=False).token == "agent-ok-tok"
    prim_disk = json.loads(prim.read_text(encoding="utf-8"))
    assert prim_disk["client_id"] == "primary-client-111"
    assert prim_disk["refresh_token"] == "broken_prim"

    _write_tok(
        prim,
        token="ok_empty",
        refresh_token="ok_empty_ref",
        expiry="2099-12-31T23:59:59Z",
        client_id="",
        client_secret="",
        scopes=settings.oauth_scopes,
    )
    ag = _write_tok(
        paths.secrets_dir / "agent_token.json",
        token="exp_empty",
        refresh_token="broken_ag",
        expiry="2020-01-01T00:00:00Z",
        client_id="",
        client_secret="",
        scopes=settings.oauth_scopes,
    )
    assert svc.load_credentials(agent=True).token == "ok_empty"
    assert json.loads(ag.read_text(encoding="utf-8"))["refresh_token"] == "broken_ag"


def test_adversarial_malformed_and_non_dict_credential_client_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handle corrupt JSON and non-dict payloads without uncaught JSONDecodeError or leaks."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        GcpBootstrapService, "inspect_gcloud", lambda _self: GcloudStatus(installed=False)
    )
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    svc = GoogleOAuthService(paths, settings)
    onb = OnboardingService(paths, settings, StateStore(paths))

    for bad_payload in ("{corrupt json", "[]", "123", "null", '{"installed": []}'):
        _write_raw(paths.secrets_dir / "client_secrets.json", bad_payload)
        _write_raw(paths.secrets_dir / "token.json", bad_payload)
        _write_raw(paths.secrets_dir / "agent_token.json", bad_payload)

        status = onb.inspect_live_status()
        guide = onb.render_oauth_guide()
        assert status["gcp_project_id"] == ""
        assert status["oauth_healthy"] is False
        assert "https://console.cloud.google.com/auth/audience" in guide

        with pytest.raises(RuntimeError):
            svc.load_credentials(agent=False)


def test_adversarial_mcp_crlf_injection_and_search_page_size_bounds() -> None:
    """Reject CR/LF header injection before MCP calls and clamp search_threads pageSize."""
    stub = _RecordingMcpStub()

    for bad_to in (
        "attacker@example.com\r\nBcc: spy@example.com",
        "Attacker\nBcc: spy@example.com <attacker@example.com>",
        "not-an-email",
        "",
    ):
        with pytest.raises(ValueError):
            mail_drive_mcp.create_draft(stub, "th_1", bad_to, "Subject", "Body")
        with pytest.raises(ValueError):
            mail_drive_mcp.update_draft(stub, "dr_1", "th_1", bad_to, "Subject", "Body")

    with pytest.raises(ValueError):
        mail_drive_mcp.create_draft(
            stub, "th_1", "contact@example.com", "Re: Ok\r\nBcc: spy@example.com", "Body"
        )
    with pytest.raises(ValueError):
        mail_drive_mcp.create_draft(
            stub, "th_1", "contact@example.com", "Re: Ok", "Body", reply_to_message_id="m1\nX: y"
        )
    assert stub.calls == []

    mail_drive_mcp.search_threads(stub, "from:alice@example.com", max_results=0)
    mail_drive_mcp.search_threads(stub, "from:alice@example.com", max_results=-5)
    mail_drive_mcp.search_threads(stub, "from:alice@example.com", max_results=200)
    page_sizes = [args["pageSize"] for _, _, args in stub.calls]
    assert page_sizes == [1, 1, 50]
    assert all("maxResults" not in args for _, _, args in stub.calls)


def test_adversarial_ten_tick_oauth_error_storm_creates_single_onboard_gate(
    tmp_path: Path,
) -> None:
    """Ensure 10 consecutive OAuth failures across inbox/drive/periodic create 1 Gate only."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="100", drive_page_token="tok_1"))
    settings = AlfredSettings(
        features=FeatureFlagsConfig(
            inbox_auto_triage=True, drive_knowledge_sync=True, drive_watcher=True
        ),
        routines=RoutinesConfig(spawn_agy=False, cognitive_agy=False),
    )

    gmail_client = MagicMock()
    gmail_client.users.return_value.history.return_value.list.side_effect = _refresh_err(
        "invalid_grant"
    )
    drive_client = MagicMock()
    drive_client.changes.return_value.list.side_effect = _refresh_err("invalid_grant")
    drive_client.files.return_value.list.side_effect = _refresh_err("invalid_grant")

    gmail = GmailService(paths, settings, gmail_client=gmail_client)
    drive = DriveService(paths, settings, store, drive_client=drive_client)
    agy = AgySessionManager(paths, settings, store)
    assert agy.agy_data_dir == paths.state_dir / "_pytest_agy_sandbox"
    assert agy._locate_agy_binary() is None
    orig_create = agy.create_session
    total_create_count = 0

    def _spy_create(*args: Any, **kwargs: Any) -> Any:
        """Count total create_session calls across all workspaces."""
        nonlocal total_create_count
        total_create_count += 1
        return orig_create(*args, **kwargs)

    agy.create_session = _spy_create  # type: ignore[method-assign]
    watcher = MagicMock()
    watcher.poll_and_process.side_effect = _refresh_err("invalid_grant")
    inbox = InboxTriageService(
        store, gmail, KnowledgeService(paths, settings, store), drive, agy, settings=settings
    )
    routines = RoutineService(
        paths, settings, store, inbox, drive, agy, drive_watcher_service=watcher
    )

    scopes = (
        "inbox", "drive", "periodic", "inbox", "drive",
        "periodic", "inbox", "drive", "periodic", "inbox",
    )
    for scope in scopes:
        routines.run_routines(scope)

    all_sessions = list(store.conversations.load().sessions.values())
    assert total_create_count == 1
    assert len(all_sessions) == 1
    assert all_sessions[0].workspace == "alfred-inbox"
    st = store.routines.load()
    assert st.oauth_alert_active is True
    assert st.oauth_alert_workspace == "alfred-inbox"
    assert st.oauth_alert_sessions == {"alfred-inbox": all_sessions[0].session_id}


def test_adversarial_double_spawn_failure_purges_both_stubs_and_falls_back(
    tmp_path: Path,
) -> None:
    """Purge 0-step stubs on both failed live spawn attempts and return clean synthetic record."""
    paths = AlfredPaths.from_env(tmp_path)
    agy_dir = tmp_path / "agy_data"
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    summary_db = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(summary_db)
    conn.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, "
        "status TEXT, step_count INTEGER)"
    )
    conn.commit()
    conn.close()

    stubs = [
        "eeeeeeee-1111-2222-3333-000000000001",
        "ffffffff-1111-2222-3333-000000000002",
    ]
    attempts: list[int] = []

    def _double_fail_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Leave a 0-step RUNNING stub on both attempts and fail with non-zero exit."""
        idx = len(attempts)
        attempts.append(idx)
        sid = stubs[idx]
        (agy_dir / "conversations" / f"{sid}.db").write_bytes(b"stub")
        db_conn = sqlite3.connect(summary_db)
        db_conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            (sid, "alfred-inbox", "", "CASCADE_RUN_STATUS_RUNNING", 0),
        )
        db_conn.commit()
        db_conn.close()
        return subprocess.CompletedProcess(cmd, 1, "", "double spawn failure")

    agy = AgySessionManager(
        paths,
        AlfredSettings(agy_sync_daemon_on_changes=False),
        StateStore(paths),
        runner_fn=_double_fail_runner,
        agy_locator_fn=lambda: "/usr/bin/agy",
        antigravity_data_dir=agy_dir,
    )
    rec = agy.create_session(
        workspace="alfred-inbox",
        source_message_id="m_double_fail",
        implementation_plan_md="# Fallback Plan\nContent\n",
        spawn_live=True,
        title="[Draft] Double Failure Resilience",
    )
    assert len(attempts) == 2
    assert rec.session_id.startswith("agy_alfred_inbox_")
    assert rec.status == "ACTIVE" and Path(rec.plan_path).is_file()
    remaining_ids = agy.archive_store.list_summary_conversation_ids()
    for sid in stubs:
        assert sid not in remaining_ids
        assert not (agy_dir / "conversations" / f"{sid}.db").exists()
