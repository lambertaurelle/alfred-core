"""End-to-end CLI tests for centralized auth-status, auto-sync, stderr alerts, & routines."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import google_auth_oauthlib.flow as gflow
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from alfred.controllers.app_factory import build_cli_controller
from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, GoogleSyncBookmarks
from alfred.domain.routine_models import RoutinesConfig
from alfred.main import main
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from scripts.security_pre_tool_hook import PROTECTED_SECRET_TOKENS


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
    """Persist an OAuth2 JSON token file with strict 0600 POSIX permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": token,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": client_id,
        "client_secret": client_secret,
        "expiry": expiry,
        "scopes": list(scopes),
    }
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)
    return target


def _write_client(target: Path, *, client_id: str, client_secret: str, project_id: str) -> None:
    """Persist a Desktop OAuth2 client configuration JSON file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "project_id": project_id,
        }
    }
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)


class _FakeE2eFlow:
    """In-memory InstalledAppFlow double for E2E auth-google execution."""

    def __init__(self, creds: Any) -> None:
        """Initialize fake flow with mock Credentials payload."""
        self.credentials = creds
        self.redirect_uri: str | None = None
        self.code_verifier: str | None = "pkce-e2e"

    def authorization_url(self, **_kw: Any) -> tuple[str, str]:
        """Return synthetic Google consent URL and deterministic state."""
        return ("https://accounts.google.com/o/oauth2/auth?state=e2e_state_1", "e2e_state_1")

    def fetch_token(self, **_kw: Any) -> None:
        """Accept authorization code exchange offline."""

    def run_local_server(self, **_kw: Any) -> Any:
        """Return synthetic credentials for local loopback flow."""
        return self.credentials


def _seed_e2e_auth_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[AlfredPaths, Path, Path]:
    """Seed expired primary & divergent agent tokens plus fake flow for E2E auth tests."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    _write_client(
        paths.secrets_dir / "client_secrets.json",
        client_id="cid-e2e-1",
        client_secret="RAW_E2E_CLIENT_SEC",
        project_id="alfred-e2e-proj-01",
    )
    prim = _write_token(
        paths.secrets_dir / "token.json",
        token="RAW_E2E_OLD_TOK",
        refresh_token="RAW_E2E_OLD_REF",
        expiry="2020-01-01T00:00:00Z",
        client_id="cid-e2e-1",
        client_secret="RAW_E2E_CLIENT_SEC",
        scopes=settings.oauth_scopes,
    )
    ag = _write_token(
        paths.secrets_dir / "agent_token.json",
        token="RAW_E2E_AG_OLD",
        refresh_token="RAW_E2E_AG_REF_DIVERGENT",
        expiry="2099-12-31T23:59:59Z",
        client_id="cid-e2e-1",
        client_secret="RAW_E2E_CLIENT_SEC",
        scopes=settings.oauth_scopes,
    )
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    monkeypatch.setattr(
        Credentials,
        "refresh",
        lambda _s, _r: (_ for _ in ()).throw(_refresh_err("invalid_grant RAW_E2E_OLD_REF")),
    )
    fresh_json = json.dumps({
        "token": "RAW_E2E_FRESH_TOK", "refresh_token": "RAW_E2E_FRESH_REF",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid-e2e-1", "client_secret": "RAW_E2E_CLIENT_SEC",
        "expiry": "2099-12-31T23:59:59Z", "scopes": settings.oauth_scopes,
    })
    fake_creds = MagicMock()
    fake_creds.to_json.return_value = fresh_json
    monkeypatch.setattr(
        gflow.InstalledAppFlow,
        "from_client_secrets_file",
        classmethod(lambda _cls, *_a, **_kw: _FakeE2eFlow(fake_creds)),
    )
    return paths, prim, ag


def test_e2e_auth_status_and_headless_auth_google_sync_and_skip_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify full E2E auth-status -> auth-google -> unified sync -> healthy auth-status."""
    paths, prim, ag = _seed_e2e_auth_env(tmp_path, monkeypatch)

    assert main(["auth-status", "--workspace", "alfred-inbox", "--probe", "--json"]) == 0
    before_raw = capsys.readouterr().out
    before = json.loads(before_raw)
    assert before["healthy"] is False and before["tokens_synchronized"] is False
    assert before["credential_mode"] == "unified_single_token"
    assert before["calling_workspace"] == "alfred-inbox" and before["probed"] is True
    assert before["gcp_project_id"] == "alfred-e2e-proj-01"
    assert not paths.knowledge_dir.exists() or not list(paths.knowledge_dir.glob("*.md"))

    assert main(["auth-google", "--print-url", "--port", "8085"]) == 0
    start_out = json.loads(capsys.readouterr().out)
    assert start_out["status"] == "PENDING_CODE" and "accounts.google.com" in start_out["auth_url"]

    redir_ok = "http://localhost:8085/?state=e2e_state_1&code=4/ok"
    assert main(["auth-google", "--redirect-url", redir_ok]) == 0
    done_out = json.loads(capsys.readouterr().out)
    assert done_out["status"] == "OK" and done_out["tokens_synchronized"] is True
    assert json.loads(prim.read_text(encoding="utf-8"))["refresh_token"] == "RAW_E2E_FRESH_REF"
    assert json.loads(ag.read_text(encoding="utf-8"))["refresh_token"] == "RAW_E2E_FRESH_REF"
    assert (ag.stat().st_mode & 0o777) == 0o600

    assert main(["auth-status", "--workspace", "inbox", "--probe", "--json"]) == 0
    after_raw = capsys.readouterr().out
    after = json.loads(after_raw)
    assert after["healthy"] is True and after["tokens_synchronized"] is True
    assert after["missing_scopes"] == [] and after["broker_agent"] == "auth-broker"
    combined = before_raw + after_raw
    for secret in (
        "RAW_E2E_CLIENT_SEC",
        "RAW_E2E_OLD_TOK",
        "RAW_E2E_FRESH_TOK",
        "RAW_E2E_FRESH_REF",
    ):
        assert secret not in combined


def test_e2e_cli_commands_emit_auth_broker_alert_on_oauth_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit structured AUTH_BROKER_ALERT JSON on stderr with workspace context on OAuth errors."""
    paths = AlfredPaths.from_env(tmp_path)
    for role in ("inbox", "drive"):
        (paths.workspaces_dir / f"alfred-{role}").mkdir(parents=True, exist_ok=True)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(inbox_auto_triage=True, drive_knowledge_sync=True)
    )
    _write_client(
        paths.secrets_dir / "client_secrets.json",
        client_id="cid-e2e-2",
        client_secret="RAW_E2E_SEC_2",
        project_id="alfred-e2e-proj-02",
    )
    _write_token(
        paths.secrets_dir / "token.json",
        token="RAW_E2E_TOK_2",
        refresh_token="RAW_E2E_REF_2",
        expiry="2020-01-01T00:00:00Z",
        client_id="cid-e2e-2",
        client_secret="RAW_E2E_SEC_2",
        scopes=settings.oauth_scopes,
    )
    monkeypatch.setattr(
        Credentials,
        "refresh",
        lambda _s, _r: (_ for _ in ()).throw(
            _refresh_err("invalid_grant on instance/secrets/token.json RAW_E2E_REF_2")
        ),
    )
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="1", drive_page_token="1"))
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=store)

    monkeypatch.chdir(paths.workspaces_dir / "alfred-inbox")
    with pytest.raises(RefreshError):
        ctrl.run(["poll-inbox"])
    err_inbox = capsys.readouterr().err
    alert_inbox = json.loads(err_inbox)
    assert alert_inbox["code"] == "AUTH_BROKER_ALERT"
    assert alert_inbox["calling_workspace"] == "alfred-inbox"
    assert alert_inbox["broker_agent"] == "auth-broker"
    assert alert_inbox["audience_url"] == (
        "https://console.cloud.google.com/auth/audience?project=alfred-e2e-proj-02"
    )
    for secret in ("RAW_E2E_SEC_2", "RAW_E2E_TOK_2", "RAW_E2E_REF_2"):
        assert secret not in err_inbox
    for prot in PROTECTED_SECRET_TOKENS:
        assert prot not in err_inbox.lower()

    monkeypatch.chdir(paths.workspaces_dir / "alfred-drive")
    with pytest.raises(RefreshError):
        ctrl.run(["sync-drive"])
    err_drive = capsys.readouterr().err
    alert_drive = json.loads(err_drive)
    assert alert_drive["code"] == "AUTH_BROKER_ALERT"
    assert alert_drive["calling_workspace"] == "alfred-drive"


def _init_e2e_agy_db(agy_dir: Path) -> Path:
    """Create an isolated conversation_summaries.db for E2E housekeeping checks."""
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    summary_db = agy_dir / "conversation_summaries.db"
    with sqlite3.connect(summary_db) as conn:
        conn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, "
            "status TEXT, step_count INTEGER)"
        )
        conn.commit()
    return summary_db


def _seed_expired_hk_session(agy_dir: Path, summary_db: Path, conv_id: str, keep_id: str) -> None:
    """Seed one >120d expired conversation and backdate both conversations in SQLite/disk."""
    old_ts = (datetime.now(UTC) - timedelta(days=120)).timestamp()
    (agy_dir / "conversations" / f"{conv_id}.db").write_bytes(b"old")
    with sqlite3.connect(summary_db) as c_db:
        c_db.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            (conv_id, "alfred-drive", "Expired Old Session", "CASCADE_RUN_STATUS_IDLE", 1),
        )
        c_db.commit()
    os.utime(agy_dir / "conversations" / f"{keep_id}.db", (old_ts, old_ts))
    os.utime(agy_dir / "conversations" / f"{conv_id}.db", (old_ts, old_ts))


def test_e2e_routine_drive_alert_housekeeping_protection_and_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Protect active workspace-routed OAuth alert sessions from >90d housekeeping purge."""
    paths = AlfredPaths.from_env(tmp_path)
    (paths.workspaces_dir / "alfred-drive").mkdir(parents=True, exist_ok=True)
    agy_dir = tmp_path / "agy_e2e"
    summary_db = _init_e2e_agy_db(agy_dir)
    drive_gate_uuid = "11111111-2222-3333-4444-555555555555"
    old_uuid = "99999999-2222-3333-4444-555555555555"

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Materialize one alfred-drive Gate UUID inside the isolated agy directory."""
        (agy_dir / "conversations" / f"{drive_gate_uuid}.db").write_bytes(b"db")
        with sqlite3.connect(summary_db) as c_db:
            c_db.execute(
                "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                (drive_gate_uuid, "alfred-drive", "", "CASCADE_RUN_STATUS_IDLE", 1),
            )
            c_db.commit()
        out_payload = json.dumps({"conversation_id": drive_gate_uuid})
        return subprocess.CompletedProcess(cmd, 0, out_payload, "")

    settings = AlfredSettings(
        features=FeatureFlagsConfig(drive_knowledge_sync=True, drive_watcher=True),
        routines=RoutinesConfig(spawn_agy=True, cognitive_agy=False),
        agy_sync_daemon_on_changes=False,
    )
    store = StateStore(paths)
    agy = AgySessionManager(
        paths, settings, store, runner_fn=_runner,
        agy_locator_fn=lambda: "/usr/bin/agy", antigravity_data_dir=agy_dir,
    )
    watcher = MagicMock()
    watcher.poll_and_process.side_effect = _refresh_err("invalid_grant")
    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store, agy_manager=agy,
        drive_watcher_service=watcher,
    )

    assert ctrl.run(["run-routines", "--only", "drive"]) == 0
    _ = capsys.readouterr()
    st = store.routines.load()
    assert st.oauth_alert_active is True and st.oauth_alert_workspace == "alfred-drive"
    assert st.oauth_alert_sessions == {"alfred-drive": drive_gate_uuid}

    _seed_expired_hk_session(agy_dir, summary_db, old_uuid, drive_gate_uuid)
    assert ctrl.run(["housekeeping"]) == 0
    _ = capsys.readouterr()
    assert (agy_dir / "conversations" / f"{drive_gate_uuid}.db").is_file()
    assert not (agy_dir / "conversations" / f"{old_uuid}.db").exists()

    watcher.poll_and_process.side_effect = None
    watcher.poll_and_process.return_value = []
    assert ctrl.run(["run-routines", "--only", "drive"]) == 0
    _ = capsys.readouterr()
    cleared = store.routines.load()
    assert cleared.oauth_alert_active is False
    assert cleared.oauth_alert_workspace == "" and cleared.oauth_alert_sessions == {}
