"""Unit tests for Google Workspace MCP v1 models, HTTP client, adapters, and agent OAuth."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import google_auth_oauthlib.flow as gflow
import pytest
import yaml

from alfred.domain.calendar_models import CalendarListEntry
from alfred.domain.drive_watcher_models import DriveMutationResult
from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, CalendarEventItem, EmailMessage
from alfred.domain.tasks_models import ContactSummary, GoogleTaskItem, GoogleTaskListItem
from alfred.domain.workspace_mcp_models import (
    WORKSPACE_MCP_ENDPOINTS,
    WORKSPACE_MCP_GCP_APIS_MAP,
    WorkspaceMcpConfig,
    WorkspaceMcpMode,
    compute_workspace_mcp_gcp_apis,
)
from alfred.services import workspace_mcp_adapters as mcp_adapters
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError


def _write_valid_token(target: Path, token: str) -> None:
    """Write a non-expired synthetic OAuth2 token JSON file with 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": token,
        "refresh_token": "ref_tok",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid",
        "client_secret": "csec",
        "expiry": "2099-12-31T23:59:59Z",
    }
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)


def _rpc_json(
    result: dict[str, Any] | None = None,
    *,
    error: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Build a synthetic HTTP 200 application/json JSON-RPC 2.0 response tuple."""
    headers = {"Content-Type": "application/json"}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1}
    if error is not None:
        body["error"] = error
    else:
        body["result"] = result or {}
    return (200, headers, json.dumps(body).encode("utf-8"))


class _StubMcpClient:
    """In-memory WorkspaceMcpClient test double capturing tool calls and returning fixtures."""

    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        """Store canned structured responses keyed by (surface, tool_name)."""
        self._responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def call_tool(
        self, surface: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Record tool invocation and return the matching canned response."""
        args = dict(arguments or {})
        self.calls.append((surface, tool_name, args))
        val = self._responses.get((surface, tool_name))
        return val(args) if callable(val) else val


class _FakeAgentFlow:
    """Minimal InstalledAppFlow double recording secret file path and PKCE state."""

    def __init__(self, creds: Any, secret_path: str) -> None:
        """Store synthetic credentials and client secret source path."""
        self.credentials = creds
        self.secret_path = secret_path
        self.redirect_uri: str | None = None
        self.code_verifier: str | None = "agent_pkce_verifier"

    def authorization_url(self, **_kwargs: Any) -> tuple[str, str]:
        """Return synthetic Google consent URL and anti-CSRF state."""
        return ("https://accounts.google.com/o/oauth2/auth?state=agent_state_1", "agent_state_1")

    def fetch_token(self, **_kwargs: Any) -> None:
        """No-op token exchange hook."""
        return None


def test_workspace_mcp_mode_endpoints_and_gcp_apis_map() -> None:
    """Verify WorkspaceMcpMode values, 8 /mcp/v1 endpoints, and GCP API projection helper."""
    assert WorkspaceMcpMode.AUTO.value == "auto"
    assert WorkspaceMcpMode.MCP_PREFERRED.value == "mcp_preferred"
    assert WorkspaceMcpMode.REST_ONLY.value == "rest_only"
    assert dict(WORKSPACE_MCP_ENDPOINTS) == {
        "gmail": "https://gmailmcp.googleapis.com/mcp/v1",
        "drive": "https://drivemcp.googleapis.com/mcp/v1",
        "calendar": "https://calendarmcp.googleapis.com/mcp/v1",
        "tasks": "https://tasksmcp.googleapis.com/mcp/v1",
        "contacts": "https://people.googleapis.com/mcp/v1",
        "docs": "https://docsmcp.googleapis.com/mcp/v1",
        "sheets": "https://sheetsmcp.googleapis.com/mcp/v1",
        "slides": "https://slidesmcp.googleapis.com/mcp/v1",
    }
    assert isinstance(WORKSPACE_MCP_GCP_APIS_MAP, dict)

    all_features = FeatureFlagsConfig(
        drive_knowledge_sync=True, inbox_auto_triage=True, gmail_drafts_and_send=True,
        calendar_management=True, tasks_management=True, contacts_lookup=True,
        google_docs_suite=True,
    )
    rest_only_cfg = WorkspaceMcpConfig(mode=WorkspaceMcpMode.REST_ONLY)
    assert compute_workspace_mcp_gcp_apis(all_features, rest_only_cfg) == []

    minimal = FeatureFlagsConfig(
        drive_knowledge_sync=True, tasks_management=True, inbox_auto_triage=False,
        gmail_drafts_and_send=False, calendar_management=False,
        contacts_lookup=False, google_docs_suite=False,
    )
    assert compute_workspace_mcp_gcp_apis(minimal, WorkspaceMcpConfig()) == [
        "drivemcp.googleapis.com",
        "tasksmcp.googleapis.com",
    ]

    full_apis = compute_workspace_mcp_gcp_apis(
        all_features, WorkspaceMcpConfig(mode=WorkspaceMcpMode.MCP_PREFERRED)
    )
    for required in (
        "gmailmcp.googleapis.com", "drivemcp.googleapis.com", "calendarmcp.googleapis.com",
        "tasksmcp.googleapis.com", "people.googleapis.com", "docsmcp.googleapis.com",
        "sheetsmcp.googleapis.com", "slidesmcp.googleapis.com",
    ):
        assert required in full_apis


def test_workspace_mcp_config_defaults_from_dict_and_settings_load(tmp_path: Path) -> None:
    """Verify WorkspaceMcpConfig defaults, from_dict, resolve_endpoint, and YAML loading."""
    cfg = WorkspaceMcpConfig()
    assert cfg.mode == WorkspaceMcpMode.AUTO
    assert cfg.use_separate_agent_oauth is True
    assert cfg.fallback_to_rest_on_error is True
    assert cfg.timeout_seconds == 30.0
    assert cfg.endpoint_overrides == {}
    assert cfg.resolve_endpoint("gmail") == "https://gmailmcp.googleapis.com/mcp/v1"
    assert WorkspaceMcpConfig.from_dict(None) == cfg

    custom = WorkspaceMcpConfig.from_dict(
        {
            "mode": "mcp_preferred",
            "use_separate_agent_oauth": False,
            "fallback_to_rest_on_error": False,
            "timeout_seconds": 12.5,
            "endpoint_overrides": {"gmail": "https://gmailmcp.googleapis.com/mcp/v1"},
        }
    )
    assert custom.mode == WorkspaceMcpMode.MCP_PREFERRED
    assert custom.use_separate_agent_oauth is False
    assert custom.fallback_to_rest_on_error is False
    assert custom.timeout_seconds == 12.5
    assert custom.resolve_endpoint("gmail") == "https://gmailmcp.googleapis.com/mcp/v1"
    assert custom.resolve_endpoint("drive") == "https://drivemcp.googleapis.com/mcp/v1"

    paths = AlfredPaths.from_env(tmp_path)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    paths.settings_path.write_text(
        yaml.safe_dump({"workspace_mcp": {"mode": "mcp_preferred", "timeout_seconds": 18.0}}),
        encoding="utf-8",
    )
    loaded = AlfredSettings.load(paths)
    assert loaded.workspace_mcp.mode == WorkspaceMcpMode.MCP_PREFERRED
    assert loaded.workspace_mcp.timeout_seconds == 18.0


def test_workspace_mcp_client_json_sse_session_and_errors(tmp_path: Path) -> None:
    """Verify JSON-RPC 2.0 requests, JSON/SSE parsing, Mcp-Session-Id caching, and errors."""
    paths = AlfredPaths.from_env(tmp_path)
    rest_cfg = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.REST_ONLY))
    _write_valid_token(paths.secrets_dir / "agent_token.json", "tok_agent_1")
    assert WorkspaceMcpClient(rest_cfg, GoogleOAuthService(paths, rest_cfg)).is_enabled() is False

    cfg = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO))
    oauth = GoogleOAuthService(paths, cfg)
    requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    sse_body = (
        b'event: message\ndata: {"jsonrpc": "2.0", "id": 5, "result": '
        b'{"structuredContent": {"content": "hello"}}}\n\n'
    )
    queue: list[tuple[int, dict[str, str], bytes]] = [
        _rpc_json({"protocolVersion": "2025-03-26"}, session_id="sess-gm-1"),
        _rpc_json({"tools": [{"name": "search_threads"}]}),
        _rpc_json({"structuredContent": {"threads": [{"id": "t1"}]}}),
        _rpc_json({"content": [{"type": "text", "text": '{"id": "m1"}'}]}),
        (200, {"Content-Type": "text/event-stream", "Mcp-Session-Id": "sess-dr-9"}, sse_body),
        (500, {"Content-Type": "text/plain"}, b"server error"),
        _rpc_json(error={"code": -32601, "message": "bad"}),
        _rpc_json({"isError": True, "content": [{"type": "text", "text": "fail"}]}),
    ]

    def _transport(
        url: str, headers: dict[str, str], body: bytes, _timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Record HTTP request metadata and pop the next canned HTTP response."""
        requests.append((url, dict(headers), json.loads(body.decode("utf-8"))))
        return queue.pop(0)

    client = WorkspaceMcpClient(cfg, oauth, transport_fn=_transport)
    assert client.is_enabled() is True
    assert client.initialize("gmail")["protocolVersion"] == "2025-03-26"
    assert client.list_tools("gmail") == [{"name": "search_threads"}]
    assert client.call_tool("gmail", "search_threads", {"query": "from:alice@example.com"}) == {
        "threads": [{"id": "t1"}]
    }
    assert client.call_tool("gmail", "get_message", {"id": "m1"}) == {"id": "m1"}
    assert client.call_tool("drive", "read_file_content", {"fileId": "f1"}) == {"content": "hello"}

    assert requests[2][1]["Authorization"] == "Bearer tok_agent_1"
    assert "application/json" in requests[2][1]["Accept"]
    assert "text/event-stream" in requests[2][1]["Accept"]
    assert requests[2][1]["Mcp-Session-Id"] == "sess-gm-1"
    assert requests[2][2]["method"] == "tools/call"
    assert requests[2][2]["params"] == {
        "name": "search_threads",
        "arguments": {"query": "from:alice@example.com"},
    }
    assert "Mcp-Session-Id" not in requests[4][1]

    for _ in range(3):
        with pytest.raises(WorkspaceMcpTransportError):
            client.call_tool("gmail", "search_threads", {"query": "x"})


def test_workspace_mcp_adapters_tasklist_and_gmail() -> None:
    """Verify tasklist ID mapping and Gmail MCP adapters normalizing into EmailMessage."""
    assert mcp_adapters.to_mcp_tasklist_id("@default") == "~default"
    assert mcp_adapters.from_mcp_tasklist_id("~default") == "@default"
    assert mcp_adapters.to_mcp_tasklist_id("tl_custom_1") == "tl_custom_1"
    assert mcp_adapters.from_mcp_tasklist_id("tl_custom_1") == "tl_custom_1"

    b64_body = base64.urlsafe_b64encode(b"Bonjour famille").decode("ascii").rstrip("=")
    raw_msg = {
        "id": "m_gm_1", "threadId": "th_gm_1", "snippet": "Bonjour",
        "labelIds": ["INBOX", "UNREAD"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "To", "value": "owner@example.com"},
                {"name": "Subject", "value": "Point hebdo"},
            ],
            "body": {"data": b64_body},
        },
    }
    stub = _StubMcpClient(
        {
            ("gmail", "search_threads"): {"threads": [{"id": "th_gm_1"}]},
            ("gmail", "get_thread"): {"id": "th_gm_1", "messages": [raw_msg]},
            ("gmail", "get_message"): raw_msg,
            ("gmail", "create_draft"): {"id": "dr_1"},
            ("gmail", "update_draft"): {"id": "dr_1"},
            ("gmail", "send_message"): {"id": "sent_1"},
            ("gmail", "unlabel_thread"): {"id": "th_gm_1"},
            ("gmail", "update_message_labels"): {"id": "m_gm_1"},
        }
    )

    assert len(mcp_adapters.search_threads(stub, "from:alice@example.com", max_results=5)) == 1
    th_msgs = mcp_adapters.get_thread(stub, "th_gm_1")
    assert len(th_msgs) == 1 and isinstance(th_msgs[0], EmailMessage)
    assert th_msgs[0].subject == "Point hebdo" and "Bonjour famille" in th_msgs[0].body_text
    one = mcp_adapters.get_message(stub, "m_gm_1")
    assert isinstance(one, EmailMessage) and one.message_id == "m_gm_1"
    gm_call = next(c for c in stub.calls if c[1] == "get_message")
    assert gm_call[2]["messageId"] == "m_gm_1"
    assert gm_call[2]["messageFormat"] == "FULL_CONTENT"
    assert mcp_adapters.create_draft(stub, "th_gm_1", "alice@example.com", "Re", "Oui") == "dr_1"
    dr_call = next(c for c in stub.calls if c[1] == "create_draft")
    assert dr_call[2]["to"] == ["alice@example.com"]
    assert dr_call[2]["subject"] == "Re" and dr_call[2]["body"] == "Oui"
    upd = mcp_adapters.update_draft(stub, "dr_1", "th_gm_1", "alice@example.com", "Re", "Maj")
    assert upd == "dr_1"
    sent = mcp_adapters.send_message(stub, "alice@example.com", "Hi", "Body", thread_id="th_gm_1")
    assert sent == "sent_1"
    mcp_adapters.unlabel_thread(stub, "th_gm_1", ["INBOX", "UNREAD"])
    mcp_adapters.update_message_labels(stub, "m_gm_1", add_label_ids=["STARRED"])


def test_workspace_mcp_adapters_drive() -> None:
    """Verify Drive MCP adapters call real drivemcp tools and return DriveMutationResult."""
    dir_mime = "application/vnd.google-apps.folder"
    stub = _StubMcpClient(
        {
            ("drive", "read_file_content"): {"fileContent": "Contenu Drive UTF-8", "title": "Doc"},
            ("drive", "download_file_content"): {"content": base64.b64encode(b"PDF").decode()},
            ("drive", "search_files"): lambda a: (
                {"files": [{"id": "fld_ref_1"}]} if "_ALFRED_REFERENTIEL_" in str(a)
                else {"files": []}
            ),
            ("drive", "upload_file_revision"): {"id": "f_bak_1", "title": "01_ref.md"},
            ("drive", "create_file"): lambda a: {
                "id": "fld_new" if a.get("contentMimeType") == dir_mime else "f_bak_1",
                "title": str(a.get("title", "")),
                "mimeType": str(a.get("contentMimeType", "text/markdown")),
                "parentId": str(a.get("parentId", "fld_root")),
            },
            ("drive", "update_file"): lambda a: {
                "id": str(a.get("fileId", "f_mv_1")),
                "title": str(a.get("title", "Facture.pdf")),
                "mimeType": "application/pdf",
                "parentId": str(a.get("parentId", "fld_2")),
                "modifiedTime": "2026-11-20T10:05:00Z",
            },
        }
    )

    assert mcp_adapters.read_file_content(stub, "f1") == "Contenu Drive UTF-8"
    assert mcp_adapters.download_file_content(stub, "f1") == b"PDF"
    bak = mcp_adapters.backup_markdown_to_drive(stub, "01_ref.md", "---\nid: r\n---\nBody\n")
    assert bak == "f_bak_1"
    moved = mcp_adapters.move_drive_file(stub, "f_mv_1", "fld_2")
    renamed = mcp_adapters.rename_drive_file(stub, "f_mv_1", "Facture_2026.pdf")
    folder = mcp_adapters.create_drive_folder(stub, "Assurances", parent_id="fld_root")
    assert all(isinstance(r, DriveMutationResult) for r in (moved, renamed, folder))
    assert moved.parent_id == "fld_2" and renamed.name == "Facture_2026.pdf"
    assert folder.file_id == "fld_new"
    drive_tools = [name for _, name, _ in stub.calls]
    assert "update_file" in drive_tools and "create_file" in drive_tools


def test_workspace_mcp_adapters_calendar_and_tasks() -> None:
    """Verify Calendar and Tasks MCP adapters use real tool names and schemas."""
    ev_raw = {
        "id": "ev_1", "summary": "Dentist",
        "start": {"dateTime": "2026-12-01T10:00:00+01:00"},
        "end": {"dateTime": "2026-12-01T11:00:00+01:00"},
    }
    stub = _StubMcpClient(
        {
            ("calendar", "list_calendars"): {
                "calendars": [{"id": "primary", "summary": "Main", "primary": True}]
            },
            ("calendar", "list_events"): {"events": [ev_raw]},
            ("calendar", "create_event"): {"id": "ev_new"},
            ("calendar", "delete_event"): {},
            ("tasks", "list_task_lists"): {"taskLists": [{"id": "~default", "title": "My Tasks"}]},
            ("tasks", "list_tasks"): {
                "tasks": [{"id": "t_1", "title": "Payer facture", "status": "needsAction"}]
            },
            ("tasks", "create_task"): {"id": "t_2", "title": "Nouvelle", "status": "needsAction"},
            ("tasks", "complete_task"): {"id": "t_1", "title": "Payer", "status": "completed"},
            ("tasks", "update_task"): {"id": "t_1", "title": "Titre maj", "status": "needsAction"},
            ("tasks", "delete_task"): {},
        }
    )

    cals = mcp_adapters.list_calendars(stub)
    assert len(cals) == 1 and isinstance(cals[0], CalendarListEntry) and cals[0].primary is True
    evs = mcp_adapters.list_events(stub, "primary", "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z")
    assert len(evs) == 1 and isinstance(evs[0], CalendarEventItem) and evs[0].event_id == "ev_1"
    ev = CalendarEventItem(
        summary="Call", start_iso="2026-12-01T14:00:00Z", end_iso="2026-12-01T14:30:00Z"
    )
    assert mcp_adapters.insert_simple_event(stub, "primary", ev) == "ev_new"
    mcp_adapters.delete_event(stub, "primary", "ev_new")

    tls = mcp_adapters.list_tasklists(stub)
    assert len(tls) == 1 and isinstance(tls[0], GoogleTaskListItem)
    tasks = mcp_adapters.list_tasks(stub, tasklist_id="@default")
    assert len(tasks) == 1 and isinstance(tasks[0], GoogleTaskItem)
    assert tasks[0].tasklist_id == "@default"
    lt_call = next(c for c in stub.calls if c[1] == "list_tasks")
    assert lt_call[2]["filter"]["taskListId"] == "~default"
    cr = mcp_adapters.create_task(stub, "Nouvelle", due_iso="2026-12-10", tasklist_id="@default")
    assert cr.task_id == "t_2"
    ct_call = next(c for c in stub.calls if c[1] == "create_task")
    assert ct_call[2]["taskListId"] == "~default" and ct_call[2]["deadlineDate"] == "2026-12-10"
    assert mcp_adapters.complete_task(stub, "t_1", tasklist_id="@default").status == "completed"
    upd = mcp_adapters.update_task(stub, "t_1", title="Titre maj", tasklist_id="@default")
    assert upd.title == "Titre maj"
    mcp_adapters.delete_task(stub, "t_1", tasklist_id="@default")
    assert any(c[1] == "create_event" for c in stub.calls)
    assert any(c[1] == "list_task_lists" for c in stub.calls)


def test_workspace_mcp_adapters_contacts_and_suite() -> None:
    """Verify Contacts and Docs/Sheets Suite MCP adapters call real docsmcp/sheetsmcp tools."""
    person = {
        "resourceName": "people/c1",
        "names": [{"displayName": "Alice Example"}],
        "emailAddresses": [{"value": "alice@example.com"}],
    }
    stub = _StubMcpClient(
        {
            ("contacts", "search_contacts"): {"results": [{"person": person}]},
            ("docs", "read_doc"): {"body": {"content": [{"endIndex": 5}]}},
            ("docs", "update_doc"): {"documentId": "doc_1"},
            ("sheets", "get_values"): {
                "range": "A1:B2", "values": [["Item", "Amount"], ["Rent", "1200"]],
            },
            ("sheets", "append_values"): {"content": {"updates": {"updatedRows": 1}}},
            ("sheets", "update_values"): {"content": {"updatedCells": 2}},
        }
    )

    contacts = mcp_adapters.search_contacts(stub, "Alice")
    assert len(contacts) == 1 and isinstance(contacts[0], ContactSummary)
    assert contacts[0].emails == ["alice@example.com"]

    mcp_adapters.append_doc_text(stub, "doc_1", "Hello Docs")
    assert any(c[1] == "update_doc" for c in stub.calls)
    assert mcp_adapters.read_sheet_values(stub, "sh_1", "A1:B2") == [
        ["Item", "Amount"], ["Rent", "1200"],
    ]
    app = mcp_adapters.append_sheet_row(stub, "sh_1", "A:B", ["Tax", "300"])
    assert app["updates"]["updatedRows"] == 1
    up_s = mcp_adapters.update_sheet_values(stub, "sh_1", "A2:B2", [["Rent", "1250"]])
    assert up_s["updatedCells"] == 2
    sheet_tools = {c[1] for c in stub.calls if c[0] == "sheets"}
    assert {"get_values", "append_values", "update_values"}.issubset(sheet_tools)


def test_google_oauth_agent_credentials_separation_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify separate agent_ OAuth client/token lifecycle, 0600 mode, and MCP activation."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO))
    oauth = GoogleOAuthService(paths, settings)
    assert not oauth.has_agent_oauth_client()
    assert not oauth.has_agent_token()
    assert not oauth.is_mcp_active()

    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    agent_client = paths.secrets_dir / "agent_client_secrets.json"
    agent_client.write_text(
        '{"installed": {"client_id": "ag_cid", "client_secret": "ag_sec"}}', encoding="utf-8"
    )
    _write_valid_token(paths.secrets_dir / "token.json", "primary_user_tok")
    assert oauth.has_agent_oauth_client() is True
    assert oauth.has_agent_token() is False
    assert oauth.is_mcp_active() is False

    agent_creds_payload = json.dumps(
        {
            "token": "agent_secret_tok", "refresh_token": "agent_ref",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "ag_cid", "client_secret": "ag_sec", "expiry": "2099-12-31T23:59:59Z",
        }
    )
    fake_creds = MagicMock()
    fake_creds.to_json.return_value = agent_creds_payload
    seen_secrets: list[str] = []

    def _from_secrets(
        _cls: type[Any], /, secrets_path: str | Path, _scopes: object, **_kw: Any
    ) -> _FakeAgentFlow:
        """Record which OAuth client file was opened and return synthetic flow."""
        seen_secrets.append(str(secrets_path))
        return _FakeAgentFlow(fake_creds, str(secrets_path))

    monkeypatch.setattr(
        gflow.InstalledAppFlow, "from_client_secrets_file", classmethod(_from_secrets)
    )
    assert "agent_state_1" in oauth.start_headless_auth(port=8085, agent=True)
    pending = paths.secrets_dir / "agent_oauth_pending.json"
    assert pending.is_file() and (pending.stat().st_mode & 0o777) == 0o600
    assert not (paths.secrets_dir / "oauth_pending.json").exists()

    redir = "http://localhost:8085/?state=agent_state_1&code=4/agent_ok"
    token_path = oauth.complete_headless_auth(redir, agent=True)
    assert token_path == paths.secrets_dir / "agent_token.json"
    assert (token_path.stat().st_mode & 0o777) == 0o600
    assert all(Path(p).name == "agent_client_secrets.json" for p in seen_secrets)
    primary_data = json.loads((paths.secrets_dir / "token.json").read_text(encoding="utf-8"))
    assert primary_data["token"] == "primary_user_tok"
    assert oauth.has_agent_token() is True and oauth.is_mcp_active() is True
    assert oauth.load_credentials(agent=True).token == "agent_secret_tok"
    assert oauth.load_mcp_access_token() == "agent_secret_tok"
