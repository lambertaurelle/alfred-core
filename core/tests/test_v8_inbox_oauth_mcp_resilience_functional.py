"""Functional & non-regression tests for OAuth routine alerts, draft MIME routing, & triage."""

from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
from email import message_from_bytes
from email.policy import default as email_policy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError

from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    EmailMessage,
    GoogleSyncBookmarks,
    InboxOutputType,
)
from alfred.domain.routine_models import RoutinesConfig
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import DriveService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.prompt_loader import PromptTemplateLoader
from alfred.services.routine_service import RoutineService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient


def _refresh_err(message: str) -> BaseException:
    """Construct a google.auth RefreshError without mypy untyped-call noise."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _write_token(target: Path, token: str) -> None:
    """Persist a non-expired synthetic OAuth2 token JSON file with 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "token": token,
                "refresh_token": "ref_func",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "cid",
                "client_secret": "csec",
                "expiry": "2099-12-31T23:59:59Z",
            }
        ),
        encoding="utf-8",
    )
    target.chmod(0o600)


def _decode_raw_mime(raw_b64url: str) -> Any:
    """Decode Gmail URL-safe base64 raw MIME payload into an email Message."""
    padded = raw_b64url + "=" * (-len(raw_b64url) % 4)
    return message_from_bytes(base64.urlsafe_b64decode(padded), policy=email_policy)


def _make_mcp_transport(calls: list[tuple[str, str, dict[str, Any]]]) -> Any:
    """Build an in-memory HTTP transport capturing Workspace MCP draft tool calls."""

    def _transport(
        url: str, _headers: dict[str, str], body: bytes, _timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """Handle JSON-RPC initialize and tools/call for Gmail MCP draft endpoints."""
        rpc = json.loads(body.decode("utf-8"))
        method = str(rpc.get("method", ""))
        if method == "initialize":
            res: dict[str, Any] = {"protocolVersion": "2025-03-26", "capabilities": {}}
        else:
            params = rpc.get("params", {})
            t_name = str(params.get("name", ""))
            t_args = dict(params.get("arguments", {}))
            calls.append((url, t_name, t_args))
            ret_id = (
                str(t_args.get("draftId") or f"mcp_{t_name}_1")
                if t_name == "update_draft"
                else f"mcp_{t_name}_1"
            )
            res = {"structuredContent": {"id": ret_id}}
        raw = json.dumps({"jsonrpc": "2.0", "id": rpc.get("id", 1), "result": res}).encode("utf-8")
        return (200, {"Content-Type": "application/json"}, raw)

    return _transport


def _build_gmail_with_mcp(
    tmp_path: Path, identity: IdentityConfig | None = None
) -> tuple[GmailService, MagicMock, list[tuple[str, str, dict[str, Any]]], list[dict[str, Any]]]:
    """Wire GmailService with active MCP transport and REST draft capture."""
    paths = AlfredPaths.from_env(tmp_path)
    _write_token(paths.secrets_dir / "agent_token.json", "agent_tok_1")
    settings = AlfredSettings(
        identity=identity or IdentityConfig(),
        workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.MCP_PREFERRED),
    )
    mcp_calls: list[tuple[str, str, dict[str, Any]]] = []
    mcp = WorkspaceMcpClient(
        settings, GoogleOAuthService(paths, settings), transport_fn=_make_mcp_transport(mcp_calls)
    )
    rest_drafts: list[dict[str, Any]] = []
    rest_client = MagicMock()
    drafts_api = rest_client.users.return_value.drafts.return_value

    def _rest_create(*, body: dict[str, Any], **_kw: Any) -> MagicMock:
        """Capture REST drafts.create payload and return a mock execute handle."""
        rest_drafts.append({"op": "create", "body": body})
        return MagicMock(execute=lambda: {"id": f"rest_dr_{len(rest_drafts)}"})

    def _rest_update(*, id: str, body: dict[str, Any], **_kw: Any) -> MagicMock:
        """Capture REST drafts.update payload and return a mock execute handle."""
        rest_drafts.append({"op": "update", "id": id, "body": body})
        return MagicMock(execute=lambda: {"id": id})

    drafts_api.create.side_effect = _rest_create
    drafts_api.update.side_effect = _rest_update
    svc = GmailService(paths, settings, gmail_client=rest_client, mcp_client=mcp)
    return svc, rest_client, mcp_calls, rest_drafts


def _build_routine_oauth_env(
    tmp_path: Path,
) -> tuple[RoutineService, StateStore, dict[str, str]]:
    """Build RoutineService with a toggleable Gmail history failure/recovery stub."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="100"))
    settings = AlfredSettings(
        features=FeatureFlagsConfig(inbox_auto_triage=True),
        routines=RoutinesConfig(spawn_agy=False, cognitive_agy=False),
    )
    mode = {"state": "fail"}
    gmail_client = MagicMock()
    users = gmail_client.users.return_value
    users.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.com",
        "historyId": "100",
    }

    def _history_list(**_kw: Any) -> MagicMock:
        """Raise RefreshError when failing, return empty or 1 email on recovery ticks."""
        if mode["state"] == "fail":
            raise _refresh_err("invalid_grant: Token has been expired or revoked.")
        if mode["state"] == "ok":
            added = [{"messagesAdded": [{"message": {"id": "m_rec_1", "labelIds": ["INBOX"]}}]}]
            return MagicMock(execute=lambda: {"historyId": "102", "history": added})
        return MagicMock(execute=lambda: {"historyId": "101", "history": []})

    users.history.return_value.list.side_effect = _history_list
    users.messages.return_value.get.return_value.execute.return_value = {
        "id": "m_rec_1",
        "threadId": "th_rec_1",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "News <noreply@example.com>"},
                {"name": "Subject", "value": "Newsletter"},
            ],
            "body": {"data": "TmV3c2xldHRlcg=="},
        },
    }
    gmail = GmailService(paths, settings, gmail_client=gmail_client)
    drive = DriveService(paths, settings, store, drive_client=MagicMock())
    agy = AgySessionManager(paths, settings, store)
    inbox = InboxTriageService(
        store, gmail, KnowledgeService(paths, settings, store), drive, agy, settings=settings
    )
    return RoutineService(paths, settings, store, inbox, drive, agy), store, mode


def test_routine_inbox_oauth_refresh_error_alerts_dedupes_and_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open 1 alfred-inbox Gate on RefreshError without host spawns, dedupe, & clear."""
    spawn_calls: list[list[str]] = []

    def _spy_run(cmd: list[str], **_kw: Any) -> MagicMock:
        """Record any unexpected subprocess.run invocation."""
        spawn_calls.append(list(cmd))
        return MagicMock()

    monkeypatch.setattr(subprocess, "run", _spy_run)
    routines, store, mode = _build_routine_oauth_env(tmp_path)
    assert routines._agy is not None
    expected_sandbox = AlfredPaths.from_env(tmp_path).state_dir / "_pytest_agy_sandbox"
    assert routines._agy.agy_data_dir == expected_sandbox
    assert routines._agy._locate_agy_binary() is None

    tick1 = routines.run_routines("inbox")
    assert tick1.jobs[0].status == "ERROR"
    st1 = store.routines.load()
    assert st1.oauth_alert_active is True
    assert st1.oauth_alert_workspace == "alfred-inbox"
    assert st1.oauth_alert_sessions == {"alfred-inbox": st1.oauth_alert_session_id}
    inbox_1 = [
        r for r in store.conversations.load().sessions.values() if r.workspace == "alfred-inbox"
    ]
    assert len(inbox_1) == 1
    assert inbox_1[0].title == "[Action] Google OAuth2 Re-authentication Required"
    assert not [
        r for r in store.conversations.load().sessions.values() if r.workspace == "alfred-onboard"
    ]

    tick2 = routines.run_routines("inbox")
    assert tick2.jobs[0].status == "ERROR"
    inbox_2 = [
        r for r in store.conversations.load().sessions.values() if r.workspace == "alfred-inbox"
    ]
    assert len(inbox_2) == 1
    assert store.routines.load().oauth_alert_session_id == st1.oauth_alert_session_id

    mode["state"] = "no_changes"
    assert routines.run_routines("inbox").jobs[0].status == "NO_CHANGES"
    st_clr = store.routines.load()
    assert st_clr.oauth_alert_active is False and st_clr.oauth_alert_workspace == ""
    assert st_clr.oauth_alert_sessions == {}

    mode["state"] = "fail"
    routines.run_routines("inbox")
    assert store.routines.load().oauth_alert_active is True
    mode["state"] = "ok"
    assert routines.run_routines("inbox").jobs[0].status == "OK"
    assert store.routines.load().oauth_alert_active is False
    assert spawn_calls == []


def test_gmail_draft_routes_to_rest_mime_when_identity_or_threading_set(tmp_path: Path) -> None:
    """Bypass MCP for REST raw MIME when sendAs, from_addr, in_reply_to, or references is set."""
    ident = IdentityConfig(
        default_send_as_email="alias@example.eu", default_send_as_display_name="Owner"
    )
    gmail_id, _, mcp_id, rest_id = _build_gmail_with_mcp(tmp_path / "id", identity=ident)
    dr1 = gmail_id.create_draft(
        "th_1",
        "owner.support@support.example.fr",
        "Re: Backorder",
        "Bonjour, je patiente.",
        in_reply_to="<msg-parent@support.example.fr>",
        references="<msg-root@support.example.fr> <msg-parent@support.example.fr>",
    )
    assert dr1 == "rest_dr_1"
    upd1 = gmail_id.update_draft(
        dr1,
        "th_1",
        "owner.support@support.example.fr",
        "Re: Backorder",
        "Bonjour, merci de patienter.",
        in_reply_to="<msg-parent@support.example.fr>",
        references="<msg-root@support.example.fr> <msg-parent@support.example.fr>",
    )
    assert upd1 == dr1 and mcp_id == [] and len(rest_id) == 2
    mime_created = _decode_raw_mime(rest_id[0]["body"]["message"]["raw"])
    assert mime_created["From"] == "Owner <alias@example.eu>"
    assert mime_created["In-Reply-To"] == "<msg-parent@support.example.fr>"
    assert "<msg-root@support.example.fr>" in mime_created["References"]

    for idx, kwargs in enumerate(
        (
            {"from_addr": "Owner <alias@example.eu>"},
            {"in_reply_to": "<parent-only@example.com>"},
            {"references": "<ref-only@example.com>"},
        )
    ):
        svc, _, mcp_calls, rest_calls = _build_gmail_with_mcp(tmp_path / f"case_{idx}")
        c_id = svc.create_draft("th_x", "contact@example.com", "Re: Subj", "Body", **kwargs)
        u_id = svc.update_draft(c_id, "th_x", "contact@example.com", "Re: Subj", "Body2", **kwargs)
        assert c_id == "rest_dr_1" and u_id == "rest_dr_1"
        assert mcp_calls == [] and len(rest_calls) == 2

    gmail_plain, _, mcp_plain, rest_plain = _build_gmail_with_mcp(tmp_path / "plain")
    c_plain = gmail_plain.create_draft("th_p", "contact@example.com", "Hi", "P")
    assert c_plain == "mcp_create_draft_1"
    assert gmail_plain.update_draft("dr_p", "th_p", "contact@example.com", "Hi", "P2") == "dr_p"
    assert [t for _, t, _ in mcp_plain] == ["create_draft", "update_draft"]
    assert rest_plain == []


def _build_triage_for_support_test(
    tmp_path: Path, fail_flag: dict[str, bool]
) -> tuple[InboxTriageService, StateStore, list[dict[str, Any]]]:
    """Wire InboxTriageService with bilingual support agy double and failure toggle."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(
            inbox_auto_triage=True, gmail_drafts_and_send=True, calendar_management=False
        ),
        agy_sync_daemon_on_changes=False,
    )
    store = StateStore(paths)
    gmail_client = MagicMock()
    users = gmail_client.users.return_value
    users.getProfile.return_value.execute.return_value = {"emailAddress": "owner@example.com"}
    users.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {}
    created_drafts: list[dict[str, Any]] = []

    def _record_draft(*, body: dict[str, Any], **_kw: Any) -> MagicMock:
        """Capture created Gmail draft body and return synthetic draft ID."""
        created_drafts.append(body)
        return MagicMock(execute=lambda: {"id": f"dr_{len(created_drafts)}"})

    users.drafts.return_value.create.side_effect = _record_draft

    def _agy_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Return DRAFT_REPLY for bilingual support queries or fail CLI for fallback test."""
        if fail_flag["fail"]:
            return subprocess.CompletedProcess(cmd, 1, "", "agy cli failure")
        if "--json-schema" in cmd:
            is_fr = "patienter" in cmd[cmd.index("--print") + 1].lower()
            body = (
                "Bonjour, je souhaite patienter jusqu'au réapprovisionnement."
                if is_fr
                else "Hello, I prefer to wait for the restock."
            )
            payload = {
                "conversation_id": "conv-cls-1",
                "structured_output": {
                    "output_type": "DRAFT_REPLY",
                    "reason": "Customer support asked user to reply by email with preference.",
                    "draft_body": body,
                },
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"conversation_id": "gate-1"}), "")

    agy = AgySessionManager(
        paths, settings, store, runner_fn=_agy_runner,
        agy_locator_fn=lambda: "/usr/bin/agy", antigravity_data_dir=tmp_path / "agy_data",
    )
    triage = InboxTriageService(
        store,
        GmailService(paths, settings, gmail_client=gmail_client),
        KnowledgeService(paths, settings, store),
        DriveService(paths, settings, store, drive_client=MagicMock()),
        agy,
        settings=settings,
    )
    return triage, store, created_drafts


def test_prompt_template_and_inbox_triage_bilingual_customer_support_vs_noreply_fallback(
    tmp_path: Path,
) -> None:
    """Ensure inbox_triage.md routes support choice emails to DRAFT_REPLY & blocks noreply."""
    paths = AlfredPaths.from_env(tmp_path)
    tpl = PromptTemplateLoader(paths).load_template("inbox_triage.md")
    sec_start = tpl.index("2. `DRAFT_REPLY`:")
    sec_end = tpl.index("3. `USER_ACTION_REQUIRED`:")
    draft_sec = tpl[sec_start:sec_end].lower()
    assert "support" in draft_sec and "reply" in draft_sec and "email" in draft_sec
    assert any(tok in draft_sec for tok in ("option", "preference", "decision"))
    assert any(tok in draft_sec for tok in ("wait", "cancel", "refund"))

    fail_flag = {"fail": False}
    triage, store, created_drafts = _build_triage_for_support_test(tmp_path, fail_flag)

    fr_msg = EmailMessage(
        message_id="m_sup_fr",
        thread_id="th_sup_fr",
        sender="Support Client <owner.support@support.example.fr>",
        recipient="owner@example.com",
        subject="Commande #CMD-4821 — article en rupture temporaire",
        body_text=(
            "Bonjour, votre article est temporairement en rupture. Souhaitez-vous patienter "
            "jusqu'au 15 décembre ou préférez-vous annuler et recevoir un remboursement ? "
            "Merci de nous répondre par email."
        ),
        label_ids=["INBOX"],
    )
    en_msg = EmailMessage(
        message_id="m_sup_en",
        thread_id="th_sup_en",
        sender="Customer Care <owner.support@support.example.fr>",
        recipient="owner@example.com",
        subject="Order #ORD-912 — backorder preference needed",
        body_text=(
            "Hello, an item is on backorder. Please reply to this email to confirm whether you "
            "prefer waiting or cancelling for a refund."
        ),
        label_ids=["INBOX"],
    )
    dec_fr = triage.process_message(fr_msg, spawn_live_agy=False, use_cognitive_agy=True)
    dec_en = triage.process_message(en_msg, spawn_live_agy=False, use_cognitive_agy=True)
    assert dec_fr.output_type == InboxOutputType.DRAFT_REPLY and dec_fr.draft_id == "dr_1"
    assert dec_en.output_type == InboxOutputType.DRAFT_REPLY and dec_en.draft_id == "dr_2"
    assert store.conversations.load().sessions[dec_fr.session_id or ""].title.startswith("[Draft]")

    fail_flag["fail"] = True
    auto_msg = EmailMessage(
        message_id="m_auto_fail",
        thread_id="th_auto_fail",
        sender="Service Commandes <confirmation-commande@example.fr>",
        recipient="owner@example.com",
        subject="Confirmation de votre billet — visite le 18 décembre 2026 à 14h30",
        body_text="Votre réservation est confirmée pour le 18 décembre 2026 à 14h30.",
        label_ids=["INBOX"],
    )
    dec_auto = triage.process_message(auto_msg, spawn_live_agy=False, use_cognitive_agy=True)
    assert dec_auto.output_type == InboxOutputType.USER_ACTION_REQUIRED
    assert dec_auto.draft_id is None and len(created_drafts) == 2


def _init_summary_db(agy_dir: Path) -> Path:
    """Create a conversation_summaries.db file matching AgyArchiveStore schema."""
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
    return summary_db


def test_agy_create_session_retries_once_purges_stub_and_succeeds(tmp_path: Path) -> None:
    """Retry _spawn_live_plan_session once after purging attempt-1 0-step RUNNING stub."""
    paths = AlfredPaths.from_env(tmp_path)
    agy_dir = tmp_path / "agy_data"
    summary_db = _init_summary_db(agy_dir)
    stub_uuid = "aaaaaaaa-1111-2222-3333-000000000001"
    real_uuid = "bbbbbbbb-1111-2222-3333-000000000002"
    attempts: list[list[str]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Simulate a timed-out 0-step stub on attempt 1 and clean UUID on attempt 2."""
        attempts.append(cmd)
        db_conn = sqlite3.connect(summary_db)
        if len(attempts) == 1:
            (agy_dir / "conversations" / f"{stub_uuid}.db").write_bytes(b"stub")
            db_conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                (stub_uuid, "alfred-inbox", "", "CASCADE_RUN_STATUS_RUNNING", 0),
            )
            db_conn.commit()
            db_conn.close()
            return subprocess.CompletedProcess(cmd, 1, "", "spawn timeout")
        (agy_dir / "conversations" / f"{real_uuid}.db").write_bytes(b"live")
        db_conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            (real_uuid, "alfred-inbox", "", "CASCADE_RUN_STATUS_IDLE", 2),
        )
        db_conn.commit()
        db_conn.close()
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"conversation_id": real_uuid}), "")

    agy = AgySessionManager(
        paths,
        AlfredSettings(agy_sync_daemon_on_changes=False),
        StateStore(paths),
        runner_fn=_runner,
        agy_locator_fn=lambda: "/usr/bin/agy",
        antigravity_data_dir=agy_dir,
    )
    record = agy.create_session(
        workspace="alfred-inbox",
        source_message_id="m_retry_1",
        implementation_plan_md="# Gate Plan\nBody\n",
        spawn_live=True,
        title="[Draft] Order Follow-up",
    )
    assert len(attempts) == 2
    assert record.session_id == real_uuid and record.status == "ACTIVE"
    assert not (agy_dir / "conversations" / f"{stub_uuid}.db").exists()
    assert stub_uuid not in agy.archive_store.list_summary_conversation_ids()
    assert (agy_dir / "annotations" / f"{real_uuid}.pbtxt").is_file()
