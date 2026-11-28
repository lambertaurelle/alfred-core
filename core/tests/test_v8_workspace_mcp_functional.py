"""Functional, non-regression, and bilingual FR/EN tests for Workspace MCP v1 routing."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from alfred.domain.calendar_models import CalendarSlotProposal
from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    CalendarEventItem,
    DriveEntry,
    DriveMetadataIndex,
)
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.calendar_service import CalendarService
from alfred.services.contacts_service import ContactsService
from alfred.services.drive_governance_service import DriveGovernanceService
from alfred.services.drive_service import DriveService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.google_workspace_suite import GoogleWorkspaceSuiteService
from alfred.services.tasks_service import TasksService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError


def _write_token(target: Path, token: str) -> None:
    """Persist a non-expired synthetic OAuth2 token file with 0600 mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": token,
        "refresh_token": "ref_func",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid",
        "client_secret": "csec",
        "expiry": "2099-12-31T23:59:59Z",
    }
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)


def _b64u(raw: bytes) -> str:
    """Encode raw bytes into unpadded URL-safe base64 text."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _dispatch_mcp_tool(
    url: str, name: str, args: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    """Return realistic structuredContent payloads per Workspace MCP tool."""
    if name == "search_threads":
        return {"threads": [{"id": "th_mcp_1"}]}
    if name == "get_thread":
        hdrs = [{"name": "From", "value": "alice@example.com"}, {"name": "Subject", "value": "MCP"}]
        msg = {
            "id": "m_mcp_1", "threadId": "th_mcp_1", "labelIds": ["INBOX"],
            "payload": {"mimeType": "text/plain", "headers": hdrs, "body": {"data": _b64u(b"Hi")}},
        }
        return {"id": "th_mcp_1", "messages": [msg]}
    if name == "create_draft":
        state["drafts"]["dr_mcp_1"] = dict(args)
        return {"id": "dr_mcp_1"}
    if name == "read_file_content":
        return {"fileContent": "Drive text via MCP", "title": "Doc.txt"}
    if name in {"update_file", "create_file"}:
        is_dir = args.get("contentMimeType") == "application/vnd.google-apps.folder"
        return {
            "id": str(args.get("fileId", "fld_mcp_1")),
            "title": str(args.get("title", "Renamed.pdf")),
            "mimeType": "application/vnd.google-apps.folder" if is_dir else "application/pdf",
            "parentId": str(args.get("parentId", "fld_dest")),
            "modifiedTime": "2026-11-25T10:00:00Z",
        }
    if name == "list_calendars":
        return {"calendars": [{"id": "primary", "summary": "Main", "primary": True}]}
    if name == "create_event":
        return {"id": "ev_mcp_1"}
    if name == "list_task_lists":
        return {"taskLists": [{"id": "~default", "title": "My Tasks"}]}
    if name == "create_task":
        state["tasks"]["t_mcp_1"] = dict(args)
        return {"id": "t_mcp_1", "title": str(args.get("title", "")), "status": "needsAction"}
    if name == "search_contacts":
        person = {
            "resourceName": "people/c1",
            "names": [{"displayName": "Alice Example"}],
            "emailAddresses": [{"value": "alice@example.com"}],
        }
        return {"results": [{"person": person}]}
    if name == "append_values":
        vals = args.get("values")
        row = vals[0] if isinstance(vals, list) and vals else []
        if isinstance(row, list):
            state["sheets"].append(row)
        return {"content": {"updates": {"updatedRows": 1}}}
    if name == "get_values":
        return {"range": str(args.get("range", "")), "values": list(state["sheets"])}
    return {"ok": True, "url": url}


def _make_mcp_transport(
    calls: list[tuple[str, str, dict[str, Any]]], *, fail_http: bool = False
) -> Any:
    """Create a stateful simulated HTTP transport for all 8 Workspace MCP v1 endpoints."""
    state: dict[str, Any] = {
        "drafts": {}, "tasks": {}, "sheets": [["Date", "Topic", "Status"]],
    }

    def _transport(
        url: str, _headers: dict[str, str], body: bytes, _timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Handle initialize, tools/list, and tools/call JSON-RPC payloads."""
        if fail_http:
            return (503, {"Content-Type": "text/plain"}, b"upstream unavailable")
        rpc = json.loads(body.decode("utf-8"))
        method = rpc.get("method")
        if method == "initialize":
            res: dict[str, Any] = {"protocolVersion": "2025-03-26", "capabilities": {}}
        elif method == "tools/list":
            res = {"tools": []}
        else:
            params = rpc.get("params", {})
            t_name, t_args = str(params.get("name", "")), dict(params.get("arguments", {}))
            calls.append((url, t_name, t_args))
            res = {"structuredContent": _dispatch_mcp_tool(url, t_name, t_args, state)}
        payload = json.dumps({"jsonrpc": "2.0", "id": rpc.get("id", 1), "result": res})
        return (200, {"Content-Type": "application/json"}, payload.encode("utf-8"))

    _transport.captured_drafts = state["drafts"]  # type: ignore[attr-defined]
    _transport.captured_tasks = state["tasks"]  # type: ignore[attr-defined]
    return _transport


def _make_gmail_drive_rest_doubles() -> tuple[MagicMock, MagicMock]:
    """Build mocked REST clients for Gmail and Google Drive."""
    gmail = MagicMock()
    gm_u = gmail.users.return_value
    gm_u.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.com", "historyId": "900",
    }
    gm_u.history.return_value.list.return_value.execute.return_value = {
        "historyId": "901", "history": [],
    }
    gm_u.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [{"sendAsEmail": "alias@example.com", "displayName": "Alias"}]
    }
    gm_u.messages.return_value.list.return_value.execute.return_value = {
        "messages": [{"id": "m_rest_1"}]
    }
    gm_u.messages.return_value.get.return_value.execute.return_value = {
        "id": "m_rest_1", "threadId": "th_rest_1", "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Subject", "value": "REST Note"}],
            "body": {"data": _b64u(b"Hello via REST")},
        },
    }
    raw_dr = _b64u(b"From: primary@example.com\r\nTo: dest@example.com\r\nSubject: Hi\r\n\r\nBody")
    gm_u.drafts.return_value.get.return_value.execute.return_value = {
        "id": "dr_rest_1",
        "message": {"id": "m_dr_rest", "threadId": "th_rest_1", "raw": raw_dr},
    }
    gm_u.drafts.return_value.update.return_value.execute.return_value = {"id": "dr_rest_1"}
    gm_u.drafts.return_value.send.return_value.execute.return_value = {
        "id": "sent_rest_1", "threadId": "th_rest_1",
    }
    gm_u.threads.return_value.modify.return_value.execute.return_value = {"id": "th_rest_1"}

    drive = MagicMock()
    drive.files.return_value.list.return_value.execute.return_value = {"files": []}
    drive.files.return_value.get.return_value.execute.return_value = {
        "id": "f_1", "name": "Doc.txt", "mimeType": "text/plain",
        "parents": ["fld_root"], "modifiedTime": "2026-11-01T00:00:00Z",
    }
    drive.files.return_value.get_media.return_value.execute.return_value = b"Drive text via REST"
    drive.files.return_value.update.return_value.execute.return_value = {
        "id": "f_1", "name": "Doc_REST.txt", "mimeType": "text/plain",
        "parents": ["fld_dest"], "modifiedTime": "2026-11-02T00:00:00Z",
    }
    drive.files.return_value.create.return_value.execute.return_value = {
        "id": "sc_rest_1", "name": "Shortcut",
        "mimeType": "application/vnd.google-apps.shortcut", "parents": ["fld_dest"],
    }
    drive.changes.return_value.getStartPageToken.return_value.execute.return_value = {
        "startPageToken": "tok_1"
    }
    drive.changes.return_value.list.return_value.execute.return_value = {
        "newStartPageToken": "tok_2", "changes": [],
    }
    return gmail, drive


def _make_cal_tasks_people_rest() -> tuple[MagicMock, MagicMock, MagicMock]:
    """Build mocked REST clients for Calendar, Tasks, and People Contacts."""
    cal = MagicMock()
    cal.calendarList.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "primary", "summary": "Main", "primary": True}]
    }
    cal.calendars.return_value.insert.return_value.execute.return_value = {"id": "cal_family_1"}
    cal.freebusy.return_value.query.return_value.execute.return_value = {
        "calendars": {"primary": {"busy": []}}
    }
    cal.events.return_value.list.return_value.execute.return_value = {"items": []}
    cal.events.return_value.insert.return_value.execute.return_value = {"id": "ev_rest_1"}
    cal.events.return_value.update.return_value.execute.return_value = {"id": "ev_rest_1"}

    tasks = MagicMock()
    tasks.tasklists.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "@default", "title": "My Tasks"}]
    }
    tasks.tasks.return_value.insert.return_value.execute.return_value = {
        "id": "t_rest_1", "title": "REST Task", "status": "needsAction", "parent": "parent_1",
    }

    people = MagicMock()
    p_res = {
        "resourceName": "people/c_rest",
        "names": [{"displayName": "REST Alice"}],
        "emailAddresses": [{"value": "alice@example.com"}],
    }
    o_res = {
        "resourceName": "otherContacts/o_1",
        "names": [{"displayName": "Other Bob"}],
        "emailAddresses": [{"value": "bob@example.com"}],
    }
    people.people.return_value.searchContacts.return_value.execute.return_value = {
        "results": [{"person": p_res}]
    }
    people.otherContacts.return_value.search.return_value.execute.return_value = {
        "results": [{"person": o_res}]
    }
    people.people.return_value.get.return_value.execute.return_value = {
        "resourceName": "people/c101", "names": [{"displayName": "C101"}],
    }
    people.people.return_value.createContact.return_value.execute.return_value = {
        "resourceName": "people/c_new", "names": [{"displayName": "New"}],
    }
    return cal, tasks, people


def _make_suite_rest() -> dict[str, MagicMock]:
    """Build mocked REST clients for Docs, Sheets, Slides, and Forms."""
    docs, sheets, slides, forms = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    docs.documents.return_value.create.return_value.execute.return_value = {"documentId": "doc_r"}
    sheets.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
        "values": [["REST"]]
    }
    slides.presentations.return_value.create.return_value.execute.return_value = {
        "presentationId": "pres_r"
    }
    forms.forms.return_value.create.return_value.execute.return_value = {"formId": "form_r"}
    forms.forms.return_value.responses.return_value.list.return_value.execute.return_value = {
        "responses": [{"responseId": "r1"}]
    }
    return {"docs": docs, "sheets": sheets, "slides": slides, "forms": forms}


def _make_rest_doubles() -> dict[str, MagicMock]:
    """Build mocked REST clients for all 7 Google Workspace services."""
    gmail, drive = _make_gmail_drive_rest_doubles()
    cal, tasks, people = _make_cal_tasks_people_rest()
    return {
        "gmail": gmail, "drive": drive, "calendar": cal,
        "tasks": tasks, "people": people, **_make_suite_rest(),
    }


def _seed_drive_index(store: StateStore) -> None:
    """Populate drive_metadata_index with a simple root, dest folder, and file."""
    dm = "application/vnd.google-apps.folder"
    entries = {
        "fld_root": DriveEntry(
            file_id="fld_root", name="Root", mime_type=dm, path="/Root", is_folder=True
        ),
        "fld_dest": DriveEntry(
            file_id="fld_dest", name="Dest", mime_type=dm, path="/Dest", is_folder=True
        ),
        "f_1": DriveEntry(
            file_id="f_1", name="Doc.txt", mime_type="text/plain",
            parents=["fld_root"], path="/Root/Doc.txt",
        ),
    }
    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_1", entries=entries))


def _wire_bundle(
    tmp_path: Path,
    mode: WorkspaceMcpMode,
    *,
    with_agent_token: bool,
    fallback_to_rest: bool = True,
    fail_mcp_http: bool = False,
    identity: IdentityConfig | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str, dict[str, Any]]], dict[str, MagicMock], Any]:
    """Wire all 7 services with REST doubles and a simulated WorkspaceMcpClient."""
    paths = AlfredPaths.from_env(tmp_path)
    _write_token(paths.secrets_dir / "token.json", "primary_tok")
    if with_agent_token:
        _write_token(paths.secrets_dir / "agent_token.json", "agent_tok")
    features = FeatureFlagsConfig(
        drive_knowledge_sync=True, inbox_auto_triage=True, gmail_drafts_and_send=True,
        calendar_management=True, tasks_management=True,
        contacts_lookup=True, google_docs_suite=True,
    )
    settings = AlfredSettings(
        features=features,
        identity=identity or IdentityConfig(),
        workspace_mcp=WorkspaceMcpConfig(mode=mode, fallback_to_rest_on_error=fallback_to_rest),
    )
    store = StateStore(paths)
    _seed_drive_index(store)
    oauth = GoogleOAuthService(paths, settings)
    mcp_calls: list[tuple[str, str, dict[str, Any]]] = []
    transport = _make_mcp_transport(mcp_calls, fail_http=fail_mcp_http)
    mcp = WorkspaceMcpClient(settings, oauth, transport_fn=transport)
    r = _make_rest_doubles()
    drive_svc = DriveService(
        paths, settings, store, drive_client=r["drive"],
        sheets_client=r["sheets"], oauth_service=oauth, mcp_client=mcp,
    )
    svcs: dict[str, Any] = {
        "gmail": GmailService(paths, settings, r["gmail"], oauth, mcp_client=mcp),
        "drive": drive_svc,
        "drive_gov": DriveGovernanceService(settings, store, drive_svc, mcp_client=mcp),
        "calendar": CalendarService(paths, settings, r["calendar"], oauth, store, mcp_client=mcp),
        "tasks": TasksService(paths, settings, r["tasks"], oauth, mcp_client=mcp),
        "contacts": ContactsService(paths, settings, r["people"], oauth, mcp_client=mcp),
        "suite": GoogleWorkspaceSuiteService(
            paths, settings, r["docs"], r["sheets"], r["slides"], r["forms"], oauth, mcp_client=mcp
        ),
    }
    return svcs, mcp_calls, r, transport


@pytest.mark.parametrize(
    ("mode", "with_agent", "expect_mcp"),
    [
        (WorkspaceMcpMode.AUTO, False, False),
        (WorkspaceMcpMode.AUTO, True, True),
        (WorkspaceMcpMode.MCP_PREFERRED, False, True),
        (WorkspaceMcpMode.REST_ONLY, True, False),
    ],
)
def test_mode_matrix_across_all_seven_services(
    tmp_path: Path, mode: WorkspaceMcpMode, with_agent: bool, expect_mcp: bool
) -> None:
    """Verify AUTO (without/with agent token), MCP_PREFERRED, and REST_ONLY routing matrix."""
    svcs, mcp_calls, rest, _ = _wire_bundle(
        tmp_path / f"{mode.value}_{with_agent}", mode, with_agent_token=with_agent
    )
    assert len(svcs["gmail"].search_messages("from:alice@example.com")) == 1
    assert "Drive text" in svcs["drive"].read_file_text("f_1")
    assert svcs["drive_gov"].move_file("f_1", "fld_dest").file_id == "f_1"
    assert len(svcs["calendar"].list_calendars()) == 1
    simple_ev = CalendarEventItem(
        summary="Simple", start_iso="2026-12-01T10:00:00Z", end_iso="2026-12-01T11:00:00Z"
    )
    assert svcs["calendar"].insert_event("primary", simple_ev)
    assert len(svcs["tasks"].list_tasklists()) == 1
    assert len(svcs["contacts"].search_contacts("Alice", include_other_contacts=False)) == 1
    assert svcs["suite"].read_sheet_values("sh_1", "A1:B2")

    if expect_mcp:
        surfaces = {url for url, _tool, _args in mcp_calls}
        assert len(mcp_calls) >= 7
        for token in ("gmailmcp", "drivemcp", "calendarmcp", "tasksmcp", "people", "sheetsmcp"):
            assert any(token in u for u in surfaces)
    else:
        assert mcp_calls == []
        assert rest["gmail"].users.return_value.messages.return_value.list.called
        assert rest["drive"].files.return_value.get_media.called
        assert rest["tasks"].tasklists.return_value.list.called


def test_mcp_error_fallback_to_rest_vs_strict_raise(tmp_path: Path) -> None:
    """Verify fallback_to_rest_on_error=True recovers via REST while False raises TransportError."""
    svcs_fb, _, rest_fb, _ = _wire_bundle(
        tmp_path / "fb_true",
        WorkspaceMcpMode.MCP_PREFERRED,
        with_agent_token=True,
        fallback_to_rest=True,
        fail_mcp_http=True,
    )
    assert svcs_fb["gmail"].search_messages("from:alice@example.com")[0].subject == "REST Note"
    assert svcs_fb["drive"].read_file_text("f_1") == "Drive text via REST"
    assert svcs_fb["tasks"].list_tasklists()[0].tasklist_id == "@default"
    c_hit = svcs_fb["contacts"].search_contacts("Alice", include_other_contacts=False)[0]
    assert c_hit.display_name == "REST Alice"
    assert svcs_fb["suite"].read_sheet_values("sh_1", "A1:A1") == [["REST"]]
    assert rest_fb["gmail"].users.return_value.messages.return_value.list.called

    svcs_strict, _, _, _ = _wire_bundle(
        tmp_path / "fb_false",
        WorkspaceMcpMode.MCP_PREFERRED,
        with_agent_token=True,
        fallback_to_rest=False,
        fail_mcp_http=True,
    )
    calls_to_fail: tuple[Callable[[], object], ...] = (
        lambda: svcs_strict["gmail"].search_messages("from:alice@example.com"),
        lambda: svcs_strict["drive"].read_file_text("f_1"),
        lambda: svcs_strict["tasks"].list_tasklists(),
        lambda: svcs_strict["contacts"].search_contacts("Alice", include_other_contacts=False),
        lambda: svcs_strict["suite"].read_sheet_values("sh_1", "A1:A1"),
    )
    for call_fn in calls_to_fail:
        with pytest.raises(WorkspaceMcpTransportError):
            call_fn()


def test_strict_rest_preservation_under_mcp_preferred(tmp_path: Path) -> None:
    """Verify non-MCP / fidelity-critical operations stay strictly on REST under mcp_preferred."""
    ident = IdentityConfig(
        default_send_as_email="alias@example.com", default_send_as_display_name="Alias"
    )
    svcs, mcp_calls, rest, _ = _wire_bundle(
        tmp_path, WorkspaceMcpMode.MCP_PREFERRED, with_agent_token=True, identity=ident
    )
    assert svcs["gmail"].get_current_history_id() == "900"
    assert svcs["gmail"].list_new_messages_since("899")[1] == "901"
    assert len(svcs["gmail"].list_send_as_identities()) == 2
    sent = svcs["gmail"].send_draft_with_archive(
        "dr_rest_1", archive_inbox=True, thread_id="th_rest_1"
    )
    assert sent[0] == "sent_rest_1"
    assert rest["gmail"].users.return_value.drafts.return_value.update.called
    assert rest["gmail"].users.return_value.drafts.return_value.send.called

    svcs["drive"].init_drive()
    svcs["drive"].sync_changes()
    assert svcs["drive_gov"].create_shortcut("f_1", "fld_dest", name="Link").file_id == "sc_rest_1"

    assert svcs["calendar"].ensure_calendar("Famille_New") == "cal_family_1"
    assert svcs["calendar"].query_freebusy("2026-12-01T00:00:00Z", "2026-12-01T23:59:59Z") == []
    slot = CalendarSlotProposal(
        summary="Call", start_iso="2026-12-01T10:00:00Z", end_iso="2026-12-01T11:00:00Z"
    )
    assert svcs["calendar"].create_hold_event("primary", slot) == "ev_rest_1"
    assert svcs["calendar"].confirm_event("primary", slot)[0] == "ev_rest_1"

    subtask = svcs["tasks"].create_task("Subtask", tasklist_id="@default", parent_id="parent_1")
    assert subtask.parent_id == "parent_1"
    assert svcs["contacts"].get_contact("people/c101").display_name == "C101"
    assert svcs["contacts"].create_contact("New").resource_name == "people/c_new"
    hits = svcs["contacts"].search_contacts("Bob", include_other_contacts=True)
    assert any("bob@example.com" in c.emails for c in hits)

    assert svcs["suite"].create_doc("Doc") == "doc_r"
    assert svcs["suite"].create_presentation("Deck") == "pres_r"
    assert svcs["suite"].create_form("Form") == "form_r"
    assert svcs["suite"].list_form_responses("form_r") == [{"responseId": "r1"}]

    mcp_tools = {t for _, t, _ in mcp_calls}
    assert "send_message" not in mcp_tools and "create_task" not in mcp_tools
    assert rest["tasks"].tasks.return_value.insert.called
    assert rest["people"].otherContacts.return_value.search.called


def test_bilingual_fr_en_payload_round_trip_over_mcp(tmp_path: Path) -> None:
    """Verify French accented Gmail drafts/tasks and English Sheets/Calendar round-trip via MCP."""
    svcs, mcp_calls, _, transport = _wire_bundle(
        tmp_path, WorkspaceMcpMode.MCP_PREFERRED, with_agent_token=True
    )
    fr_subj = "Confirmation rendez-vous — Été 2026"
    fr_body = "Bonjour,\nNous confirmons l'attestation d'assurance à 14h30.\nCordialement."
    draft_id = svcs["gmail"].create_draft("th_fr_1", "alice@example.com", fr_subj, fr_body)
    assert draft_id == "dr_mcp_1"
    assert any(t == "create_draft" for _, t, _ in mcp_calls)
    assert fr_subj in json.dumps(transport.captured_drafts["dr_mcp_1"], ensure_ascii=False)

    fr_title = "Vérifier l'échéance notariale — Copropriété"
    fr_task = svcs["tasks"].create_task(fr_title, due_iso="2026-12-10")
    assert fr_task.title == fr_title
    t_args = transport.captured_tasks["t_mcp_1"]
    assert t_args["title"] == fr_title and t_args["taskListId"] == "~default"
    assert t_args["deadlineDate"] == "2026-12-10"

    en_ev = svcs["calendar"].insert_event(
        "primary",
        CalendarEventItem(
            summary="Quarterly Family Office Review",
            start_iso="2026-12-15T09:00:00Z",
            end_iso="2026-12-15T10:00:00Z",
        ),
    )
    assert en_ev == "ev_mcp_1"
    svcs["suite"].append_sheet_row("sh_1", "A:C", ["2026-12-01", "Insurance Renewal", "Approved"])
    rows = svcs["suite"].read_sheet_values("sh_1", "A1:C2")
    assert ["2026-12-01", "Insurance Renewal", "Approved"] in rows
