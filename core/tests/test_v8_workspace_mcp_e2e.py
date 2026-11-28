"""End-to-end CLI tests for Google Workspace MCP v1 onboarding, agent OAuth, & tool calls."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import google_auth_oauthlib.flow as gflow
import pytest

from alfred.controllers.app_factory import build_cli_controller
from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient


def _write_valid_token(target: Path, token: str) -> None:
    """Persist a non-expired synthetic OAuth2 token JSON file with 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "token": token,
                "refresh_token": "ref_e2e",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "cid",
                "client_secret": "csec",
                "expiry": "2099-12-31T23:59:59Z",
            }
        ),
        encoding="utf-8",
    )
    target.chmod(0o600)


def _b64u(raw: bytes) -> str:
    """Encode raw bytes into unpadded URL-safe base64 text."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _install_fake_gcloud(fake_home: Path, log_file: Path) -> Path:
    """Install a fake gcloud script logging every invocation to log_file."""
    gcloud_bin = fake_home / ".local" / "google-cloud-sdk" / "bin" / "gcloud"
    gcloud_bin.parent.mkdir(parents=True, exist_ok=True)
    gcloud_bin.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'case "$*" in\n'
        '  *"get-value account"*) echo "alice@example.com" ;;\n'
        '  *"get-value project"*) echo "alfred-mcp-e2e" ;;\n'
        '  *"projects describe"*) exit 0 ;;\n'
        '  *) exit 0 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    gcloud_bin.chmod(0o755)
    return gcloud_bin


def _e2e_tool_payload(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return structuredContent fixture for a simulated E2E Workspace MCP tool call."""
    msg_payload = {
        "id": "m_e2e_1",
        "threadId": "th_e2e_1",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": "Quarterly Update"},
            ],
            "body": {"data": _b64u(b"Quarterly details attached.")},
        },
    }
    if tool_name == "search_threads":
        return {"threads": [{"id": "th_e2e_1"}]}
    if tool_name == "get_thread":
        return {"id": "th_e2e_1", "messages": [msg_payload]}
    if tool_name == "list_calendars":
        return {"calendars": [{"id": "primary", "summary": "Main", "primary": True}]}
    if tool_name == "create_task":
        return {"id": "t_e2e_1", "title": str(args.get("title", "")), "status": "needsAction"}
    if tool_name == "search_contacts":
        person = {
            "resourceName": "people/c_e2e",
            "names": [{"displayName": "Alice Example"}],
            "emailAddresses": [{"value": "alice@example.com"}],
        }
        return {"results": [{"person": person}]}
    if tool_name == "get_values":
        return {
            "range": str(args.get("range", "")),
            "values": [["Year", "Status"], ["2026", "Active"]],
        }
    if tool_name == "append_values":
        return {"content": {"updates": {"updatedRows": 1}}}
    return {"ok": True}


def _make_e2e_transport(calls: list[tuple[str, str, dict[str, Any]]]) -> Any:
    """Create simulated HTTP transport returning MCP v1 JSON-RPC payloads for CLI subcommands."""

    def _transport(
        url: str, _headers: dict[str, str], body: bytes, _timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Handle JSON-RPC initialize, tools/list, and tools/call requests."""
        rpc = json.loads(body.decode("utf-8"))
        method = str(rpc.get("method", ""))
        if method == "initialize":
            res: dict[str, Any] = {"protocolVersion": "2025-03-26", "capabilities": {}}
        elif method == "tools/list":
            res = {"tools": []}
        else:
            params = rpc.get("params", {})
            t_name = str(params.get("name", ""))
            t_args = dict(params.get("arguments", {}))
            calls.append((url, t_name, t_args))
            res = {"structuredContent": _e2e_tool_payload(t_name, t_args)}
        raw = json.dumps({"jsonrpc": "2.0", "id": rpc.get("id", 1), "result": res}).encode("utf-8")
        return (200, {"Content-Type": "application/json", "Mcp-Session-Id": "sess-e2e"}, raw)

    return _transport


class _FakeE2EFlow:
    """InstalledAppFlow double for E2E auth-google --agent tests."""

    def __init__(self, creds: Any) -> None:
        """Initialize synthetic PKCE state and credentials."""
        self.credentials = creds
        self.redirect_uri: str | None = None
        self.code_verifier: str | None = "e2e_pkce_verifier"

    def authorization_url(self, **_kwargs: Any) -> tuple[str, str]:
        """Return synthetic Google consent URL and anti-CSRF state."""
        return ("https://accounts.google.com/o/oauth2/auth?state=ag_st_e2e", "ag_st_e2e")

    def fetch_token(self, **_kwargs: Any) -> None:
        """No-op authorization code exchange."""
        return None


def test_e2e_onboarding_status_guide_and_apply_mcp_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify status-onboarding, oauth-guide, and apply-onboarding --workspace-mcp-mode."""
    paths = AlfredPaths.from_env(tmp_path)
    paths.knowledge_dir.mkdir(parents=True, exist_ok=True)
    kn_file = paths.knowledge_dir / "01_profil_et_contacts_cles.md"
    kn_bytes = b"---\nid: profil\n---\n# Contenu intact\n"
    kn_file.write_bytes(kn_bytes)

    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    (paths.secrets_dir / "agent_client_secrets.json").write_text(
        '{"installed": {"client_id": "ag_cid", "client_secret": "ag_sec"}}', encoding="utf-8"
    )
    settings = AlfredSettings(
        features=FeatureFlagsConfig(google_docs_suite=True),
        workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO),
    )
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=StateStore(paths))

    assert ctrl.run(["status-onboarding", "--json"]) == 0
    status_out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert status_out["workspace_mcp_mode"] == "auto"
    assert "gmailmcp.googleapis.com" in status_out["mcp_apis_required"]
    assert status_out["agent_oauth_client_configured"] is True
    assert status_out["agent_token_present"] is False

    assert ctrl.run(["oauth-guide"]) == 0
    guide_out = capsys.readouterr().out
    assert "gmailmcp.googleapis.com" in guide_out
    assert "drivemcp.googleapis.com" in guide_out
    assert "AI-powered agent" in guide_out

    assert ctrl.run(["apply-onboarding", "--workspace-mcp-mode", "mcp_preferred"]) == 0
    applied_out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert applied_out["status"] == "APPLIED"
    reloaded = AlfredSettings.load(paths)
    assert reloaded.workspace_mcp.mode == WorkspaceMcpMode.MCP_PREFERRED
    assert kn_file.read_bytes() == kn_bytes


def test_e2e_auth_google_agent_creates_isolated_0600_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify auth-google --agent --print-url and --redirect-url isolate agent_ credentials."""
    paths = AlfredPaths.from_env(tmp_path)
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    (paths.secrets_dir / "agent_client_secrets.json").write_text(
        '{"installed": {"client_id": "ag_cid", "client_secret": "ag_sec"}}', encoding="utf-8"
    )
    _write_valid_token(paths.secrets_dir / "token.json", "primary_tok_intact")

    creds = MagicMock()
    creds.to_json.return_value = json.dumps({"token": "agent_e2e_tok", "refresh_token": "ag_ref"})
    monkeypatch.setattr(
        gflow.InstalledAppFlow,
        "from_client_secrets_file",
        classmethod(lambda _cls, *_a, **_kw: _FakeE2EFlow(creds)),
    )
    ctrl = build_cli_controller(
        paths=paths, settings=AlfredSettings(), state_store=StateStore(paths)
    )

    assert ctrl.run(["auth-google", "--agent", "--print-url", "--port", "8085"]) == 0
    url_out = json.loads(capsys.readouterr().out)
    assert "ag_st_e2e" in url_out["auth_url"]
    pending = paths.secrets_dir / "agent_oauth_pending.json"
    assert pending.is_file() and (pending.stat().st_mode & 0o777) == 0o600

    assert (
        ctrl.run(
            [
                "auth-google",
                "--agent",
                "--redirect-url",
                "http://localhost:8085/?state=ag_st_e2e&code=4/ag_ok",
            ]
        )
        == 0
    )
    tok_out = json.loads(capsys.readouterr().out)
    agent_tok = paths.secrets_dir / "agent_token.json"
    assert tok_out["status"] == "OK" and Path(tok_out["token_path"]) == agent_tok
    assert agent_tok.is_file() and (agent_tok.stat().st_mode & 0o777) == 0o600
    prim_tok = json.loads((paths.secrets_dir / "token.json").read_text(encoding="utf-8"))["token"]
    assert prim_tok == "primary_tok_intact"


def test_e2e_bootstrap_gcp_agent_oauth_enables_rest_and_mcp_apis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify bootstrap-gcp --agent-oauth enables REST + *mcp.googleapis.com APIs."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    gcloud_log = tmp_path / "gcloud_calls.log"
    _install_fake_gcloud(fake_home, gcloud_log)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    paths = AlfredPaths.from_env(tmp_path / "repo")
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    (paths.secrets_dir / "client_secrets.json").write_text(
        '{"installed": {"client_id": "cid", "client_secret": "csec"}}', encoding="utf-8"
    )
    (paths.secrets_dir / "agent_client_secrets.json").write_text(
        '{"installed": {"client_id": "ag_cid", "client_secret": "ag_sec"}}', encoding="utf-8"
    )
    _write_valid_token(paths.secrets_dir / "token.json", "primary_tok")

    settings = AlfredSettings(
        features=FeatureFlagsConfig(google_docs_suite=True),
        workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO),
    )
    ctrl = build_cli_controller(paths=paths, settings=settings, state_store=StateStore(paths))
    rc = ctrl.run(
        ["bootstrap-gcp", "--agent-oauth", "--non-interactive", "--skip-oauth-token"]
    )
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert "gmail.googleapis.com" in out["apis_enabled"]
    assert "gmailmcp.googleapis.com" in out["mcp_apis_enabled"]
    assert "drivemcp.googleapis.com" in out["mcp_apis_enabled"]
    assert out["agent_oauth_client_configured"] is True
    assert out["agent_token_present"] is False

    logged = gcloud_log.read_text(encoding="utf-8")
    assert "gmail.googleapis.com" in logged and "gmailmcp.googleapis.com" in logged


def test_e2e_cli_subcommands_execute_via_workspace_mcp_transport(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify search-gmail, read-thread, list-calendars, tasks, contacts, & sheets over MCP."""
    paths = AlfredPaths.from_env(tmp_path)
    _write_valid_token(paths.secrets_dir / "agent_token.json", "agent_cli_tok")
    settings = AlfredSettings(
        features=FeatureFlagsConfig(
            drive_knowledge_sync=True,
            inbox_auto_triage=True,
            gmail_drafts_and_send=True,
            calendar_management=True,
            tasks_management=True,
            contacts_lookup=True,
            google_docs_suite=True,
        ),
        workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.MCP_PREFERRED),
    )
    oauth = GoogleOAuthService(paths, settings)
    mcp_calls: list[tuple[str, str, dict[str, Any]]] = []
    mcp_client = WorkspaceMcpClient(settings, oauth, transport_fn=_make_e2e_transport(mcp_calls))
    ctrl = build_cli_controller(
        paths=paths,
        settings=settings,
        state_store=StateStore(paths),
        oauth_service=oauth,
        workspace_mcp_client=mcp_client,
    )

    commands = [
        ["search-gmail", "--query", "from:alice@example.com"],
        ["read-thread", "--thread-id", "th_e2e_1"],
        ["list-calendars"],
        ["create-task", "--title", "Préparer dossier", "--no-archive-trace"],
        ["search-contacts", "--query", "Alice", "--no-other-contacts"],
        ["read-sheet", "--spreadsheet-id", "sh_e2e_1", "--range", "Budget!A1:B2"],
        [
            "append-sheet", "--spreadsheet-id", "sh_e2e_1", "--range", "Budget!A:B",
            "--value", "2026", "--value", "OK", "--no-archive-trace",
        ],
    ]
    for argv in commands:
        assert ctrl.run(argv) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload

    called_tools = [tool for _url, tool, _args in mcp_calls]
    for expected in (
        "search_threads", "get_thread", "list_calendars",
        "create_task", "search_contacts", "get_values", "append_values",
    ):
        assert expected in called_tools
