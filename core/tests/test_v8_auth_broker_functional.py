"""Functional integration tests for auth broker, MCP sync, routine alerts, CLI, and hooks."""

from __future__ import annotations

import json
import subprocess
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
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import DriveService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.routine_service import RoutineService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient
from scripts.security_pre_tool_hook import PROTECTED_SECRET_TOKENS, evaluate_pre_tool_event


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
    expiry: str = "2099-12-31T23:59:59Z",
    client_id: str = "cid-func-1",
    client_secret: str = "csec-func-1",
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


def _write_client(
    target: Path,
    *,
    client_id: str = "cid-func-1",
    client_secret: str = "csec-func-1",
    project_id: str = "alfred-func-proj-01",
) -> Path:
    """Write a synthetic Google OAuth2 client configuration JSON file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {"client_id": client_id, "client_secret": client_secret, "project_id": project_id}
    target.write_text(json.dumps({"installed": body}), encoding="utf-8")
    target.chmod(0o600)
    return target


class _FakeFlow:
    """In-memory InstalledAppFlow stub returning controlled credentials payloads."""

    def __init__(self, creds: Any) -> None:
        """Initialize fake InstalledAppFlow with predetermined credentials."""
        self.credentials = creds
        self.redirect_uri: str | None = None
        self.code_verifier: str | None = "pkce-func"

    def authorization_url(self, **_kw: Any) -> tuple[str, str]:
        """Return synthetic consent URL and fixed anti-CSRF state."""
        return ("https://accounts.google.com/o/oauth2/auth?state=func_state", "func_state")

    def fetch_token(self, **_kw: Any) -> None:
        """Accept authorization code exchange without network calls."""

    def run_local_server(self, **_kw: Any) -> Any:
        """Return predetermined credentials object for local server flow."""
        return self.credentials


def test_functional_primary_auth_auto_syncs_legacy_agent_token_and_respects_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-sync secondary agent_token on primary auth unless distinct agent client exists."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    _write_client(paths.secrets_dir / "client_secrets.json")
    ag_tok = _write_token(
        paths.secrets_dir / "agent_token.json",
        token="stale_ag_tok",
        refresh_token="stale_ag_ref",
        scopes=settings.oauth_scopes,
    )
    ag_tok.chmod(0o644)

    token_payload = {"val": json.dumps({
        "token": "new_prim_tok_1", "refresh_token": "new_prim_ref_1",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid-func-1", "client_secret": "csec-func-1",
        "expiry": "2099-12-31T23:59:59Z", "scopes": settings.oauth_scopes,
    })}
    fake_creds = MagicMock()
    fake_creds.to_json.side_effect = lambda: token_payload["val"]
    monkeypatch.setattr(
        gflow.InstalledAppFlow,
        "from_client_secrets_file",
        classmethod(lambda _cls, *_a, **_kw: _FakeFlow(fake_creds)),
    )
    oauth = GoogleOAuthService(paths, settings)
    oauth.start_headless_auth(port=8085)
    oauth.complete_headless_auth("http://localhost:8085/?state=func_state&code=4/ok1")
    assert json.loads(ag_tok.read_text(encoding="utf-8"))["refresh_token"] == "new_prim_ref_1"
    assert (ag_tok.stat().st_mode & 0o777) == 0o600

    token_payload["val"] = json.dumps({
        "token": "new_prim_tok_2", "refresh_token": "new_prim_ref_2",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid-func-1", "client_secret": "csec-func-1",
        "expiry": "2099-12-31T23:59:59Z", "scopes": settings.oauth_scopes,
    })
    oauth_ssh = GoogleOAuthService(
        paths, settings, input_fn=lambda _p: "http://localhost:8085/?state=func_state&code=4/ok2"
    )
    oauth_ssh.bootstrap_interactive_token(port=8085, open_browser=False)
    assert json.loads(ag_tok.read_text(encoding="utf-8"))["refresh_token"] == "new_prim_ref_2"

    _write_client(
        paths.secrets_dir / "agent_client_secrets.json",
        client_id="cid-distinct-ag",
        client_secret="csec-distinct-ag",
    )
    _write_token(
        ag_tok, token="distinct_ag", refresh_token="distinct_ref", client_id="cid-distinct-ag"
    )
    oauth.start_headless_auth(port=8085)
    oauth.complete_headless_auth("http://localhost:8085/?state=func_state&code=4/ok3")
    assert json.loads(ag_tok.read_text(encoding="utf-8"))["refresh_token"] == "distinct_ref"


def test_functional_stale_agent_token_does_not_break_mcp_after_primary_reauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use fresh primary token for MCP calls & sync stale agent_token via AuthBrokerService."""
    from alfred.services.auth_broker_service import AuthBrokerService

    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO))
    _write_client(paths.secrets_dir / "client_secrets.json")
    _write_token(
        paths.secrets_dir / "token.json",
        token="fresh_primary_mcp_tok",
        refresh_token="fresh_primary_ref",
        scopes=settings.oauth_scopes,
    )
    _write_token(
        paths.secrets_dir / "agent_token.json",
        token="expired_agent_tok",
        refresh_token="broken_agent_ref",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )

    def _fail_broken_agent(self: Credentials, _req: Any) -> None:
        """Fail loudly if stale agent refresh token is ever selected under unified mode."""
        if self.refresh_token == "broken_agent_ref":
            raise _refresh_err("invalid_grant: stale agent token should not be used")

    monkeypatch.setattr(Credentials, "refresh", _fail_broken_agent)
    seen_headers: list[dict[str, str]] = []

    def _mcp_transport(
        _url: str, headers: dict[str, str], body: bytes, _timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Record Bearer header sent to Workspace MCP endpoint."""
        seen_headers.append(dict(headers))
        rpc = json.loads(body.decode("utf-8"))
        res: dict[str, Any] = {"protocolVersion": "2025-03-26", "capabilities": {}}
        if rpc.get("method") == "tools/call":
            res = {"structuredContent": {"threads": []}}
        raw = json.dumps({"jsonrpc": "2.0", "id": rpc.get("id", 1), "result": res}).encode("utf-8")
        return (200, {"Content-Type": "application/json"}, raw)

    oauth = GoogleOAuthService(paths, settings)
    mcp = WorkspaceMcpClient(settings, oauth, transport_fn=_mcp_transport)
    assert mcp.call_tool("gmail", "search_threads", {"query": "from:alice@example.com"}) == {
        "threads": []
    }
    assert seen_headers[-1]["Authorization"] == "Bearer fresh_primary_mcp_tok"

    broker = AuthBrokerService(paths, settings, StateStore(paths), oauth)
    before = broker.inspect_status(calling_workspace="alfred-inbox", probe=True)
    assert before.healthy is True and before.tokens_synchronized is False
    assert broker.sync_unified_credentials() is True
    after = broker.inspect_status(calling_workspace="alfred-inbox", probe=True)
    assert after.healthy is True and after.tokens_synchronized is True


def _build_functional_routine_env(
    tmp_path: Path, mode: dict[str, bool]
) -> tuple[AlfredPaths, StateStore, AgySessionManager, RoutineService]:
    """Wire RoutineService with toggleable inbox & drive OAuth failures and un-mocked agy."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="10", drive_page_token="tok_10"))
    settings = AlfredSettings(
        features=FeatureFlagsConfig(
            inbox_auto_triage=True, drive_knowledge_sync=True, drive_watcher=True
        ),
        routines=RoutinesConfig(spawn_agy=True, cognitive_agy=False),
    )
    gmail_client, drive_client = MagicMock(), MagicMock()
    gmail_client.users.return_value.history.return_value.list.side_effect = (
        lambda **_kw: (_ for _ in ()).throw(_refresh_err("invalid_grant"))
        if mode["inbox_fail"]
        else MagicMock(execute=lambda: {"historyId": "11", "history": []})
    )
    watcher = MagicMock()
    watcher.poll_and_process.side_effect = (
        lambda **_kw: (_ for _ in ()).throw(_refresh_err("invalid_grant"))
        if mode["drive_fail"]
        else []
    )
    agy = AgySessionManager(paths, settings, store)
    gmail = GmailService(paths, settings, gmail_client=gmail_client)
    drive = DriveService(paths, settings, store, drive_client=drive_client)
    inbox = InboxTriageService(
        store, gmail, KnowledgeService(paths, settings, store), drive, agy, settings=settings
    )
    routines = RoutineService(
        paths, settings, store, inbox, drive, agy, drive_watcher_service=watcher
    )
    return paths, store, agy, routines


def test_functional_routine_oauth_alert_routing_and_pytest_spawn_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route drive/multi-domain OAuth alerts cleanly and block live host agy spawns."""
    spawned_cmds: list[list[str]] = []

    def _spy_run(cmd: list[str], **_kw: Any) -> MagicMock:
        """Record any unexpected subprocess.run invocation."""
        spawned_cmds.append(list(cmd))
        return MagicMock()

    monkeypatch.setattr(subprocess, "run", _spy_run)
    mode = {"drive_fail": True, "inbox_fail": False}
    paths, store, agy, routines = _build_functional_routine_env(tmp_path, mode)

    routines.run_routines("drive")
    st_drv = store.routines.load()
    assert st_drv.oauth_alert_active is True
    assert st_drv.oauth_alert_workspace == "alfred-drive"
    assert st_drv.oauth_alert_sessions == {"alfred-drive": st_drv.oauth_alert_session_id}
    plan_txt = Path(store.conversations.load().sessions[st_drv.oauth_alert_session_id].plan_path)
    plan_md = plan_txt.read_text(encoding="utf-8")
    assert "alfred-drive" in plan_md and "auth-broker" in plan_md
    assert "alfred auth-status" in plan_md

    mode["drive_fail"] = False
    routines.run_routines("drive")
    st_clear = store.routines.load()
    assert st_clear.oauth_alert_active is False and st_clear.oauth_alert_workspace == ""
    assert st_clear.oauth_alert_sessions == {}

    mode["drive_fail"] = True
    mode["inbox_fail"] = True
    routines.run_routines("all")
    assert store.routines.load().oauth_alert_workspace == "alfred-onboard"
    assert spawned_cmds == []
    assert agy.agy_data_dir == paths.state_dir / "_pytest_agy_sandbox"


def test_functional_auth_cli_dispatch_and_controller_oauth_stderr_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify auth-status CLI skip-templates, JSON report, & OAuth stderr AUTH_BROKER_ALERT."""
    from alfred.controllers.auth_cli import AUTH_COMMANDS

    assert isinstance(AUTH_COMMANDS, frozenset)
    assert set(AUTH_COMMANDS) == {"auth-google", "auth-status"}
    paths = AlfredPaths.from_env(tmp_path)
    _write_client(
        paths.secrets_dir / "client_secrets.json",
        client_secret="RAW_FUNC_CLIENT_SEC",
        project_id="alfred-func-proj-01",
    )
    _write_token(
        paths.secrets_dir / "token.json",
        token="RAW_FUNC_ACCESS_TOK",
        refresh_token="RAW_FUNC_REFRESH_TOK",
        expiry="2020-01-01T00:00:00Z",
    )
    monkeypatch.setattr(
        Credentials,
        "refresh",
        lambda _self, _req: (_ for _ in ()).throw(
            _refresh_err("invalid_grant token.json RAW_FUNC_REFRESH_TOK")
        ),
    )
    settings = AlfredSettings(
        features=FeatureFlagsConfig(inbox_auto_triage=True, drive_knowledge_sync=False)
    )
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="10"))
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=store)

    assert ctrl.run(["auth-status", "--workspace", "drive", "--probe", "--json"]) == 0
    captured = capsys.readouterr()
    rep = json.loads(captured.out)
    assert rep["calling_workspace"] == "alfred-drive" and rep["probed"] is True
    assert rep["healthy"] is False and rep["broker_agent"] == "auth-broker"
    assert not list(paths.knowledge_dir.glob("*.md"))

    with pytest.raises(RefreshError):
        ctrl.run(["poll-inbox"])
    err_out = capsys.readouterr().err
    alert = json.loads(err_out)
    assert alert["code"] == "AUTH_BROKER_ALERT"
    assert alert["broker_agent"] == "auth-broker"
    assert "https://console.cloud.google.com/auth/audience?project=alfred-func-proj-01" in (
        alert["audience_url"]
    )
    for forbidden in ("RAW_FUNC_CLIENT_SEC", "RAW_FUNC_ACCESS_TOK", "RAW_FUNC_REFRESH_TOK"):
        assert forbidden not in err_out
    for prot in PROTECTED_SECRET_TOKENS:
        assert prot not in err_out.lower()

    with pytest.raises(FileNotFoundError):
        ctrl.run(["load-knowledge", "--doc", "nonexistent_doc"])
    assert "AUTH_BROKER_ALERT" not in capsys.readouterr().err


def test_functional_security_pre_tool_hook_allows_auth_commands_and_blocks_secrets() -> None:
    """Allow auth-status in inbox/drive and auth-google in drive while denying secrets."""
    inbox_cwd = "/root/Alfred/core/workspaces/alfred-inbox"
    drive_cwd = "/root/Alfred/core/workspaces/alfred-drive"

    for cwd, cmd in (
        (inbox_cwd, "/root/Alfred/.venv/bin/alfred auth-status --workspace alfred-inbox --json"),
        (inbox_cwd, "alfred auth-status --probe"),
        (drive_cwd, "/root/Alfred/.venv/bin/alfred auth-status --workspace alfred-drive --json"),
        (drive_cwd, "/root/Alfred/.venv/bin/alfred auth-google --print-url"),
        (drive_cwd, 'alfred auth-google --redirect-url "http://localhost:8085/?state=s&code=c"'),
    ):
        verdict = evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
        )
        assert verdict["decision"] == "allow", f"Expected allow for {cmd} in {cwd}: {verdict}"

    for cwd, cmd in (
        (inbox_cwd, "alfred auth-status && cat /root/Alfred/instance/secrets/token.json"),
        (drive_cwd, "alfred auth-google --print-url; id"),
        (drive_cwd, "cat /root/Alfred/instance/secrets/agent_token.json"),
    ):
        verdict = evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
        )
        assert verdict["decision"] == "deny"
