"""End-to-end CLI tests for OAuth failover/self-heal, sendAs drafts, & routine alerts."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from email import message_from_bytes
from email.policy import default as email_policy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import googleapiclient.discovery as g_disc
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

import alfred.services.workspace_mcp_client as mcp_mod
from alfred.controllers.app_factory import build_cli_controller
from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, GoogleSyncBookmarks
from alfred.domain.onboarding_models import GcloudStatus
from alfred.domain.routine_models import RoutinesConfig
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.gcp_bootstrap_service import GcpBootstrapService


def _refresh_err(message: str) -> BaseException:
    """Construct a google.auth RefreshError without mypy untyped-call noise."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _write_token(
    target: Path,
    *,
    token: str,
    refresh_token: str,
    expiry: str,
    client_id: str,
    client_secret: str,
    scopes: list[str],
) -> Path:
    """Persist an OAuth2 credential JSON file with strict 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "token": token,
                "refresh_token": refresh_token,
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": client_id,
                "client_secret": client_secret,
                "expiry": expiry,
                "scopes": list(scopes),
            }
        ),
        encoding="utf-8",
    )
    target.chmod(0o600)
    return target


def _b64u(text: str) -> str:
    """Encode UTF-8 text into unpadded URL-safe base64 string."""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_raw_mime(raw_b64url: str) -> Any:
    """Decode Gmail URL-safe base64 raw MIME payload into an email Message."""
    padded = raw_b64url + "=" * (-len(raw_b64url) % 4)
    return message_from_bytes(base64.urlsafe_b64decode(padded), policy=email_policy)


def _build_fake_gmail_client(draft_creations: list[dict[str, Any]]) -> MagicMock:
    """Build an in-memory Gmail REST API client containing one French backorder email."""
    fr_body = (
        "Bonjour,\nVotre article de la commande #88412 est temporairement en rupture.\n"
        "Souhaitez-vous patienter jusqu'au 15 décembre ou préférez-vous annuler et recevoir "
        "un remboursement ? Merci de nous répondre par email."
    )
    raw_msg = {
        "id": "m_fr_backorder",
        "threadId": "th_fr_backorder",
        "labelIds": ["INBOX", "UNREAD"],
        "snippet": "Article temporairement en rupture — patienter ou annuler ?",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Service Client <owner.support@support.example.fr>"},
                {"name": "To", "value": "owner@example.com"},
                {"name": "Subject", "value": "Commande #88412 — article en rupture temporaire"},
                {"name": "Message-ID", "value": "<support-42@support.example.fr>"},
                {"name": "References", "value": "<thread-root@support.example.fr>"},
            ],
            "body": {"data": _b64u(fr_body)},
        },
    }
    client = MagicMock()
    users = client.users.return_value
    users.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.com",
        "historyId": "200",
    }
    users.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [{"sendAsEmail": "alias@example.eu"}]
    }
    users.history.return_value.list.return_value.execute.return_value = {
        "historyId": "201",
        "history": [
            {"messagesAdded": [{"message": {"id": "m_fr_backorder", "labelIds": ["INBOX"]}}]}
        ],
    }
    users.messages.return_value.get.return_value.execute.return_value = raw_msg

    def _record_draft(*, body: dict[str, Any], **_kw: Any) -> MagicMock:
        """Capture REST draft body and return synthetic draft ID execute handle."""
        draft_creations.append(body)
        return MagicMock(execute=lambda: {"id": f"rest_dr_{len(draft_creations)}"})

    users.drafts.return_value.create.side_effect = _record_draft
    return client


def _make_poll_e2e_agy(
    paths: AlfredPaths, settings: AlfredSettings, store: StateStore, agy_dir: Path, gate_uuid: str
) -> AgySessionManager:
    """Build AgySessionManager returning DRAFT_REPLY classification & live Gate UUID."""

    def _agy_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Return DRAFT_REPLY triage decision and live Gate conversation UUID."""
        if "--json-schema" in cmd:
            out = {
                "conversation_id": "conv-cls-fr-1",
                "structured_output": {
                    "output_type": "DRAFT_REPLY",
                    "reason": "Human customer support asks user to reply by email with choice.",
                    "draft_body": (
                        "Bonjour,\nJe souhaite patienter jusqu'au 15 décembre pour ma commande."
                    ),
                },
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")
        (agy_dir / "conversations" / f"{gate_uuid}.db").write_bytes(b"db")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"conversation_id": gate_uuid}), ""
        )

    return AgySessionManager(
        paths, settings, store, runner_fn=_agy_runner,
        agy_locator_fn=lambda: "/usr/bin/agy", antigravity_data_dir=agy_dir,
    )


def _seed_poll_tokens(paths: AlfredPaths, settings: AlfredSettings) -> Path:
    """Seed expired primary and valid agent OAuth token files with matching client ID."""
    primary = _write_token(
        paths.secrets_dir / "token.json",
        token="expired_prim_tok",
        refresh_token="broken_prim_ref",
        expiry="2020-01-01T00:00:00Z",
        client_id="shared-e2e-cid",
        client_secret="shared-e2e-csec",
        scopes=settings.oauth_scopes,
    )
    _write_token(
        paths.secrets_dir / "agent_token.json",
        token="valid_agent_tok",
        refresh_token="valid_agent_ref",
        expiry="2099-12-31T23:59:59Z",
        client_id="shared-e2e-cid",
        client_secret="shared-e2e-csec",
        scopes=settings.oauth_scopes,
    )
    return primary


def _setup_poll_e2e_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Path, StateStore, list[dict[str, Any]], list[str], list[str], str]:
    """Wire full E2E CliController stack for poll-inbox OAuth failover & draft test."""
    paths = AlfredPaths.from_env(tmp_path)
    for role in ("inbox", "onboard", "calendar"):
        (paths.workspaces_dir / f"alfred-{role}").mkdir(parents=True, exist_ok=True)
    agy_dir = tmp_path / "agy_data"
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(
            inbox_auto_triage=True,
            gmail_drafts_and_send=True,
            calendar_management=False,
            drive_knowledge_sync=False,
        ),
        identity=IdentityConfig(
            default_send_as_email="alias@example.eu", default_send_as_display_name="Owner"
        ),
        workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO),
        agy_sync_daemon_on_changes=False,
    )
    primary = _seed_poll_tokens(paths, settings)
    draft_creations: list[dict[str, Any]] = []
    fake_gmail = _build_fake_gmail_client(draft_creations)
    built_tokens, mcp_http_calls = [], []

    def _fake_refresh(self: Credentials, _req: Any) -> None:
        """Reject broken primary refresh token with invalid_grant."""
        if self.refresh_token == "broken_prim_ref":
            raise _refresh_err("invalid_grant: Token has been expired or revoked.")

    def _fake_build(api_name: str, _ver: str, *, credentials: Any, **_kw: Any) -> Any:
        """Record active bearer token used by discovery.build and return fake Gmail client."""
        built_tokens.append(str(getattr(credentials, "token", "")))
        assert api_name == "gmail"
        return fake_gmail

    def _fake_mcp(
        url: str, _h: dict[str, str], body: bytes, _t: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Record unexpected MCP HTTP calls during REST sendAs draft creation."""
        mcp_http_calls.append(f"{url}:{body.decode('utf-8')}")
        return (200, {"Content-Type": "application/json"}, b'{"jsonrpc":"2.0","id":1,"result":{}}')

    monkeypatch.setattr(Credentials, "refresh", _fake_refresh)
    monkeypatch.setattr(g_disc, "build", _fake_build)
    monkeypatch.setattr(mcp_mod, "_default_urllib_transport", _fake_mcp)

    gate_uuid = "cccccccc-1111-2222-3333-000000000001"
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="199"))
    agy = _make_poll_e2e_agy(paths, settings, store, agy_dir, gate_uuid)
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=store, agy_manager=agy)
    return ctrl, primary, store, draft_creations, built_tokens, mcp_http_calls, gate_uuid


def test_e2e_poll_inbox_oauth_failover_self_heal_and_rest_send_as_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run poll-inbox CLI E2E with OAuth failover, self-heal, FR DRAFT_REPLY, & REST sendAs."""
    ctrl, primary, store, drafts, built_tokens, mcp_calls, gate_uuid = _setup_poll_e2e_env(
        tmp_path, monkeypatch
    )
    assert ctrl.run(["poll-inbox", "--spawn-agy", "--cognitive-agy"]) == 0
    decisions = json.loads(capsys.readouterr().out)
    assert len(decisions) == 1
    assert decisions[0]["output_type"] == "DRAFT_REPLY"
    assert decisions[0]["draft_id"] == "rest_dr_1"
    assert decisions[0]["session_id"] == gate_uuid
    assert decisions[0]["session_archived"] is False
    assert built_tokens == ["valid_agent_tok"]
    assert (primary.stat().st_mode & 0o777) == 0o600
    assert json.loads(primary.read_text(encoding="utf-8"))["token"] == "valid_agent_tok"
    assert mcp_calls == []
    mime = _decode_raw_mime(drafts[0]["message"]["raw"])
    assert mime["From"] == "Owner <alias@example.eu>"
    assert "owner.support@support.example.fr" in mime["To"]
    assert mime["In-Reply-To"] == "<support-42@support.example.fr>"
    assert "<thread-root@support.example.fr>" in mime["References"]
    assert store.conversations.load().sessions[gate_uuid].title == (
        "[Draft] Commande #88412 — article en rupture temporaire"
    )


def _seed_routine_e2e_secrets(paths: AlfredPaths, settings: AlfredSettings) -> Path:
    """Seed client JSON with project_id plus two distinct expired OAuth token files."""
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    client_payload = {
        "installed": {
            "client_id": "cid-e2e-2",
            "client_secret": "TOP_SECRET_CLIENT_999",
            "project_id": "alfred-test-proj-01",
        }
    }
    (paths.secrets_dir / "client_secrets.json").write_text(
        json.dumps(client_payload), encoding="utf-8"
    )
    prim = _write_token(
        paths.secrets_dir / "token.json",
        token="TOP_SECRET_PRIM_TOK_111",
        refresh_token="TOP_SECRET_PRIM_REF_111",
        expiry="2020-01-01T00:00:00Z",
        client_id="cid-e2e-2",
        client_secret="TOP_SECRET_CLIENT_999",
        scopes=settings.oauth_scopes,
    )
    _write_token(
        paths.secrets_dir / "agent_token.json",
        token="TOP_SECRET_AG_TOK_222",
        refresh_token="TOP_SECRET_AG_REF_222",
        expiry="2020-01-01T00:00:00Z",
        client_id="ag-cid-e2e-2",
        client_secret="TOP_SECRET_AG_CS_222",
        scopes=settings.oauth_scopes,
    )
    return prim


def _setup_routine_e2e_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Path, StateStore, AlfredSettings]:
    """Wire full E2E CliController stack for failing run-routines + status-onboarding."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        GcpBootstrapService, "inspect_gcloud", lambda _self: GcloudStatus(installed=False)
    )
    paths = AlfredPaths.from_env(tmp_path)
    for role in ("inbox", "onboard"):
        (paths.workspaces_dir / f"alfred-{role}").mkdir(parents=True, exist_ok=True)
    agy_dir = tmp_path / "agy_data"
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(inbox_auto_triage=True, drive_knowledge_sync=False),
        routines=RoutinesConfig(spawn_agy=True, cognitive_agy=False),
        agy_sync_daemon_on_changes=False,
    )
    prim = _seed_routine_e2e_secrets(paths, settings)
    fake_gmail = MagicMock()
    fake_gmail.users.return_value.history.return_value.list.return_value.execute.return_value = {
        "historyId": "301",
        "history": [],
    }
    inbox_uuid = "dddddddd-1111-2222-3333-000000000003"

    def _fail_refresh(_self: Credentials, _req: Any) -> None:
        """Raise invalid_grant whenever either expired credential attempts refresh."""
        raise _refresh_err("invalid_grant: Token has been expired or revoked.")

    def _agy_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Materialize one alfred-inbox Gate conversation UUID."""
        (agy_dir / "conversations" / f"{inbox_uuid}.db").write_bytes(b"db")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"conversation_id": inbox_uuid}), ""
        )

    monkeypatch.setattr(Credentials, "refresh", _fail_refresh)
    monkeypatch.setattr(g_disc, "build", lambda *_a, **_kw: fake_gmail)

    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="300"))
    agy = AgySessionManager(
        paths, settings, store, runner_fn=_agy_runner,
        agy_locator_fn=lambda: "/usr/bin/agy", antigravity_data_dir=agy_dir,
    )
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=store, agy_manager=agy)
    return ctrl, prim, store, settings


def test_e2e_run_routines_inbox_oauth_alert_status_onboarding_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify run-routines alert dedupe, status-onboarding health/project_id, & recovery."""
    ctrl, prim, store, settings = _setup_routine_e2e_env(tmp_path, monkeypatch)

    assert ctrl.run(["run-routines", "--only", "inbox"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["status"] == "ERROR"
    assert ctrl.run(["run-routines", "--only", "inbox"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["status"] == "ERROR"

    sessions = store.conversations.load().sessions.values()
    inbox_gates = [r for r in sessions if r.workspace == "alfred-inbox"]
    assert len(inbox_gates) == 1
    assert inbox_gates[0].title == "[Action] Google OAuth2 Re-authentication Required"
    assert not [r for r in sessions if r.workspace == "alfred-onboard"]
    assert store.routines.load().oauth_alert_workspace == "alfred-inbox"

    assert ctrl.run(["status-onboarding", "--json"]) == 0
    status_raw = capsys.readouterr().out
    status_json = json.loads(status_raw)
    assert status_json["oauth_healthy"] is False
    assert "invalid_grant" in status_json["oauth_error"]
    assert status_json["gcp_project_id"] == "alfred-test-proj-01"
    for secret in (
        "TOP_SECRET_CLIENT_999", "TOP_SECRET_PRIM_TOK_111", "TOP_SECRET_PRIM_REF_111",
        "TOP_SECRET_AG_TOK_222", "TOP_SECRET_AG_REF_222", "TOP_SECRET_AG_CS_222",
    ):
        assert secret not in status_raw

    _write_token(
        prim,
        token="RECOVERED_TOK",
        refresh_token="RECOVERED_REF",
        expiry="2099-12-31T23:59:59Z",
        client_id="cid-e2e-2",
        client_secret="TOP_SECRET_CLIENT_999",
        scopes=settings.oauth_scopes,
    )
    assert ctrl.run(["run-routines", "--only", "inbox"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["status"] == "NO_CHANGES"
    assert store.routines.load().oauth_alert_active is False
