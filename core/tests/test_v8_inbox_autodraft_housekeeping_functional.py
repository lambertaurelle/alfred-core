"""Functional cross-service and non-regression tests for inbox auto-draft and housekeeping."""

from __future__ import annotations

import argparse
import base64
import email
import email.policy
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from alfred.controllers.app_factory import build_cli_controller
from alfred.controllers.routine_cli import handle_send_draft
from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig, SecurityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveEntry,
    DriveMetadataIndex,
    EmailMessage,
    InboxOutputType,
)
from alfred.domain.routine_models import RoutinesConfig
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import GDOC_MIME, DriveService
from alfred.services.gmail_draft_composer_service import GmailDraftComposerService
from alfred.services.gmail_service import GmailService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.routine_service import RoutineService

WORKTREE_ROOT = Path(__file__).resolve().parents[2]


class _Http404Error(Exception):
    """Fake Google API error carrying HTTP 404 status."""

    def __init__(self) -> None:
        """Attach status_code=404 for is_http_404 detection."""
        super().__init__("Draft not found")
        self.status_code = 404


def _decode_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode URL-safe base64 RFC 2822 bytes into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


def _build_functional_gmail_mock() -> tuple[MagicMock, list[dict[str, Any]], list[str]]:
    """Build recording Gmail v1 discovery mock capturing created drafts and starred IDs."""
    created_bodies: list[dict[str, Any]] = []
    starred_ids: list[str] = []
    gmail_cli = MagicMock()
    users = gmail_cli.users.return_value
    users.getProfile.return_value.execute.return_value = {"emailAddress": "owner@my-domain.example"}
    users.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [{"sendAsEmail": "office@my-domain.example", "isPrimary": False}]
    }
    def _mod_msg(**kw: Any) -> MagicMock:
        """Record STARRED additions and return synthetic message response."""
        if "STARRED" in kw.get("body", {}).get("addLabelIds", []):
            starred_ids.append(str(kw["id"]))
        return MagicMock(execute=lambda: {"id": kw["id"]})

    users.messages.return_value.modify.side_effect = _mod_msg

    def _create_draft(**kw: Any) -> MagicMock:
        """Record created draft payload and return synthetic draft metadata."""
        body = dict(kw["body"])
        created_bodies.append(body)
        idx = len(created_bodies)
        return MagicMock(
            execute=lambda: {
                "id": f"dr_fn_{idx}",
                "message": {"id": f"m_fn_{idx}", "threadId": "th_fn"},
            }
        )

    users.drafts.return_value.create.side_effect = _create_draft
    return gmail_cli, created_bodies, starred_ids


def _build_functional_services(
    tmp_path: Path, *, settings: AlfredSettings | None = None
) -> tuple[
    AlfredPaths, StateStore, AlfredSettings, GmailService, DriveService,
    GmailDraftComposerService, list[dict[str, Any]], list[str],
]:
    """Build wired Gmail, Drive, and DraftComposer services over recording mocks."""
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    cfg = settings or AlfredSettings(
        identity=IdentityConfig(
            default_send_as_email="office@my-domain.example",
            default_send_as_display_name="Cabinet Familial",
        ),
        security=SecurityConfig(protected_signature_drive_ids=["vault_protected_99"]),
    )
    gmail_cli, created_bodies, starred_ids = _build_functional_gmail_mock()
    drive_meta: dict[str, dict[str, Any]] = {
        "drv_pdf_1": {
            "id": "drv_pdf_1", "name": "Bail_Signé_2026.pdf", "mimeType": "application/pdf",
            "parents": ["fld_1"], "trashed": False, "size": "18",
        },
        "drv_doc_2": {
            "id": "drv_doc_2", "name": "Note_Fiscale", "mimeType": GDOC_MIME,
            "parents": ["fld_1"], "trashed": False,
        },
        "drv_trashed": {
            "id": "drv_trashed", "name": "Old.pdf", "mimeType": "application/pdf",
            "parents": ["fld_1"], "trashed": True,
        },
        "vault_protected_99": {
            "id": "vault_protected_99", "name": "sig.png", "mimeType": "image/png",
            "parents": [], "trashed": False,
        },
    }
    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_fn", entries={
        "drv_pdf_1": DriveEntry(
            file_id="drv_pdf_1", name="Bail_Signé_2026.pdf",
            mime_type="application/pdf", path="/Patrimoine/Bail_Signé_2026.pdf",
        ),
        "drv_doc_2": DriveEntry(
            file_id="drv_doc_2", name="Note_Fiscale",
            mime_type=GDOC_MIME, path="/Patrimoine/Note_Fiscale",
        ),
    }))
    drive_cli = MagicMock()
    files = drive_cli.files.return_value
    files.get.side_effect = lambda **kw: MagicMock(
        execute=lambda fid=str(kw["fileId"]): dict(drive_meta[fid])
    )
    files.get_media.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.7-lease-bytes")
    files.export.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.4-note-export")
    gmail_svc = GmailService(paths, cfg, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, cfg, store, drive_client=drive_cli)
    return (
        paths, store, cfg, gmail_svc, drive_svc,
        GmailDraftComposerService(cfg, gmail_svc, drive_svc), created_bodies, starred_ids,
    )


def _make_agy_with_output(
    paths: AlfredPaths,
    cfg: AlfredSettings,
    store: StateStore,
    tmp_path: Path,
    payload: dict[str, Any],
) -> AgySessionManager:
    """Create AgySessionManager returning a deterministic cognitive triage JSON output."""
    out = json.dumps({"conversation_id": "conv-cls-1", "structured_output": payload})
    return AgySessionManager(
        paths, cfg, store,
        runner_fn=lambda cmd: subprocess.CompletedProcess(cmd, 0, out, ""),
        agy_locator_fn=lambda: "/usr/bin/agy",
        antigravity_data_dir=tmp_path / "agy_fn",
    )


def test_triage_draft_reply_with_drive_attachments_and_cc_bilingual(tmp_path: Path) -> None:
    """Verify DRAFT_REPLY attaches Drive files in memory, filters owner Cc, and updates plan."""
    paths, store, cfg, gmail_svc, drive_svc, composer, created, _ = _build_functional_services(
        tmp_path
    )
    agy = _make_agy_with_output(paths, cfg, store, tmp_path, {
        "output_type": "DRAFT_REPLY",
        "reason": "Send signed lease and tax note",
        "draft_body": "Bonjour Maître,\nVeuillez trouver ci-joint le bail signé et la note.",
        "draft_drive_attachments": [
            {"drive_file_id": "drv_pdf_1"},
            {"drive_file_id": "drv_doc_2", "attachment_name": "02_Note_Fiscale.pdf"},
        ],
        "draft_cc": [
            "partner@example.org", "owner@my-domain.example", "office@my-domain.example",
        ],
    })
    triage = InboxTriageService(
        store, gmail_svc, KnowledgeService(paths, cfg, store), drive_svc, agy,
        settings=cfg, draft_composer=composer,
    )
    msg = EmailMessage(
        message_id="m_dr_1", thread_id="th_dr_1", sender="Maître <counsel@example.com>",
        recipient="office@my-domain.example", subject="Demande bail signé 2026",
        body_text="Bonjour, merci de nous transmettre le bail signé.",
        headers={"message-id": "<in-1@example.com>"}, label_ids=["INBOX"],
    )
    decision = triage.process_message(msg, use_cognitive_agy=True)

    assert decision.output_type == InboxOutputType.DRAFT_REPLY
    assert decision.draft_id == "dr_fn_1" and decision.draft_attachment_warning == ""
    assert [a.filename for a in decision.draft_attachments] == [
        "Bail_Signé_2026.pdf", "02_Note_Fiscale.pdf",
    ]
    assert decision.implementation_plan_markdown is not None
    assert "Bail_Signé_2026.pdf" in decision.implementation_plan_markdown
    assert "02_Note_Fiscale.pdf" in decision.implementation_plan_markdown

    mime = _decode_mime(str(created[0]["message"]["raw"]))
    assert mime["Cc"] == "partner@example.org"
    assert mime["In-Reply-To"] == "<in-1@example.com>"
    assert len(list(mime.iter_attachments())) == 2


def test_triage_user_action_required_replyable_precreates_v1_draft(tmp_path: Path) -> None:
    """Verify replyable USER_ACTION_REQUIRED with cognitive draft_body pre-creates v1 draft."""
    paths, store, cfg, gmail_svc, drive_svc, composer, created, starred = (
        _build_functional_services(tmp_path)
    )
    agy = _make_agy_with_output(paths, cfg, store, tmp_path, {
        "output_type": "USER_ACTION_REQUIRED",
        "reason": "Execute wire transfer on bank portal then send confirmation",
        "draft_body": "Bonjour,\nLe virement a bien été exécuté ce jour, ci-joint le bail.",
        "research_brief": ["Execute wire transfer on bank portal", "Send confirmation draft"],
        "draft_drive_attachments": [{"drive_file_id": "drv_pdf_1"}],
    })
    triage = InboxTriageService(
        store, gmail_svc, KnowledgeService(paths, cfg, store), drive_svc, agy,
        settings=cfg, draft_composer=composer,
    )
    msg = EmailMessage(
        message_id="m_act_1", thread_id="th_act_1", sender="Advisor <advisor@example.com>",
        recipient="office@my-domain.example", subject="Action requise : règlement loyer",
        body_text="Merci de procéder au virement et de nous confirmer par retour.",
        headers={"message-id": "<act-1@example.com>"}, label_ids=["INBOX"],
    )
    decision = triage.process_message(msg, use_cognitive_agy=True)

    assert decision.output_type == InboxOutputType.USER_ACTION_REQUIRED
    assert decision.starred is True and "m_act_1" in starred
    assert decision.draft_id == "dr_fn_1"
    assert decision.draft_body is not None and "virement" in decision.draft_body
    assert [a.filename for a in decision.draft_attachments] == ["Bail_Signé_2026.pdf"]
    plan_md = decision.implementation_plan_markdown or ""
    assert "dr_fn_1" in plan_md and "Bail_Signé_2026.pdf" in plan_md
    assert "alfred send-draft --draft-id dr_fn_1 --thread-id th_act_1 --unstar" in plan_md
    assert len(created) == 1


def test_triage_non_regression_action_required_without_draft_self_and_noreply(
    tmp_path: Path,
) -> None:
    """Verify USER_ACTION_REQUIRED without draft, from self, or from noreply keeps draft_id=None."""
    paths, store, cfg, gmail_svc, drive_svc, composer, created, _ = _build_functional_services(
        tmp_path
    )
    know = KnowledgeService(paths, cfg, store)

    agy_no_draft = _make_agy_with_output(paths, cfg, store, tmp_path / "a1", {
        "output_type": "USER_ACTION_REQUIRED", "reason": "Portal login only",
        "research_brief": ["Log into tax portal"],
    })
    triage_1 = InboxTriageService(
        store, gmail_svc, know, drive_svc, agy_no_draft, settings=cfg, draft_composer=composer
    )
    human_msg = EmailMessage(
        message_id="m_nr_1", thread_id="th_nr_1", sender="advisor@example.com",
        subject="Tax portal validation", body_text="Please validate online.", label_ids=["INBOX"],
    )
    dec_1 = triage_1.process_message(human_msg, use_cognitive_agy=True)
    assert dec_1.output_type == InboxOutputType.USER_ACTION_REQUIRED and dec_1.draft_id is None
    assert "alfred archive-email --thread-id th_nr_1 --unstar" in (
        dec_1.implementation_plan_markdown or ""
    )

    agy_with_draft = _make_agy_with_output(paths, cfg, store, tmp_path / "a2", {
        "output_type": "USER_ACTION_REQUIRED", "reason": "Follow up",
        "draft_body": "Should never be created for self or noreply.",
    })
    triage_2 = InboxTriageService(
        store, gmail_svc, know, drive_svc, agy_with_draft, settings=cfg, draft_composer=composer
    )
    self_msg = EmailMessage(
        message_id="m_nr_2", thread_id="th_nr_2", sender="owner@my-domain.example",
        recipient="advisor@example.com", subject="Note", body_text="Memo", label_ids=["INBOX"],
    )
    noreply_msg = EmailMessage(
        message_id="m_nr_3", thread_id="th_nr_3", sender="noreply@portal.example.com",
        subject="Action required on portal", body_text="Document to sign.", label_ids=["INBOX"],
    )
    assert triage_2.process_message(self_msg, use_cognitive_agy=True).draft_id is None
    assert triage_2.process_message(noreply_msg, use_cognitive_agy=True).draft_id is None
    assert created == []


def test_triage_drive_attachment_failure_falls_back_to_plain_draft_with_warning(
    tmp_path: Path,
) -> None:
    """Verify vault PermissionError, trashed ValueError, and disabled Drive fall back to plain."""
    paths, store, cfg, gmail_svc, drive_svc, composer, created, _ = _build_functional_services(
        tmp_path
    )
    know = KnowledgeService(paths, cfg, store)
    for idx, bad_fid in enumerate(("vault_protected_99", "drv_trashed"), start=1):
        agy = _make_agy_with_output(paths, cfg, store, tmp_path / f"fb_{idx}", {
            "output_type": "DRAFT_REPLY", "reason": "Reply with attachment",
            "draft_body": "Bonjour, voici ma réponse.",
            "draft_drive_attachments": [{"drive_file_id": bad_fid}],
        })
        triage = InboxTriageService(
            store, gmail_svc, know, drive_svc, agy, settings=cfg, draft_composer=composer
        )
        msg = EmailMessage(
            message_id=f"m_fb_{idx}", thread_id=f"th_fb_{idx}", sender="alice@example.com",
            subject="Question", body_text="Hello", label_ids=["INBOX"],
        )
        dec = triage.process_message(msg, use_cognitive_agy=True)
        assert dec.draft_id == f"dr_fn_{idx}" and dec.draft_attachments == []
        assert dec.draft_attachment_warning != ""
        assert dec.draft_attachment_warning in (dec.implementation_plan_markdown or "")

    no_drive_cfg = cfg.model_copy(
        update={"features": FeatureFlagsConfig(drive_knowledge_sync=False, drive_watcher=False)}
    )
    agy_dis = _make_agy_with_output(paths, no_drive_cfg, store, tmp_path / "fb_dis", {
        "output_type": "USER_ACTION_REQUIRED", "reason": "Action + reply",
        "draft_body": "Plain fallback body.",
        "draft_drive_attachments": [{"drive_file_id": "drv_pdf_1"}],
    })
    triage_dis = InboxTriageService(
        store, gmail_svc, know, drive_svc, agy_dis, settings=no_drive_cfg, draft_composer=composer
    )
    dec_dis = triage_dis.process_message(
        EmailMessage(
            message_id="m_fb_3", thread_id="th_fb_3", sender="alice@example.com",
            subject="Action", body_text="Check", label_ids=["INBOX"],
        ),
        use_cognitive_agy=True,
    )
    assert dec_dis.draft_id == "dr_fn_3" and dec_dis.draft_attachments == []
    assert dec_dis.draft_attachment_warning != "" and len(created) == 3


def test_handle_send_draft_404_already_sent_in_gmail_archives_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify HTTP 404 on send-draft returns 0, archives unless keep-in-inbox, and flags JSON."""
    paths, settings = AlfredPaths.from_env(tmp_path), AlfredSettings()
    gmail_cli = MagicMock()
    users = gmail_cli.users.return_value
    users.drafts.return_value.send.return_value.execute.side_effect = _Http404Error()
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)

    ns_arch = argparse.Namespace(
        draft_id="dr_missing_1", thread_id="th_404_1", to="", subject="", body="",
        keep_in_inbox=False, unstar=True,
    )
    assert handle_send_draft(gmail_svc, settings, ns_arch) == 0
    out_arch = json.loads(capsys.readouterr().out)
    assert out_arch["already_sent_or_missing"] is True and out_arch["thread_archived"] is True
    mod_kw = users.threads.return_value.modify.call_args.kwargs
    assert mod_kw["id"] == "th_404_1"
    assert set(mod_kw["body"]["removeLabelIds"]) == {"INBOX", "UNREAD", "STARRED"}

    users.threads.return_value.modify.reset_mock()
    ns_keep = argparse.Namespace(
        draft_id="dr_missing_2", thread_id="th_404_2", to="", subject="", body="",
        keep_in_inbox=True, unstar=False,
    )
    assert handle_send_draft(gmail_svc, settings, ns_keep) == 0
    out_keep = json.loads(capsys.readouterr().out)
    assert out_keep["already_sent_or_missing"] is True and out_keep["thread_archived"] is False
    users.threads.return_value.modify.assert_not_called()


def test_pre_tool_hook_allows_inbox_create_draft_and_blocks_protected_drive_id(
    tmp_path: Path,
) -> None:
    """Verify PreToolUse hook allows create-draft in alfred-inbox but denies protected Drive IDs."""
    cfg_file = tmp_path / "instance" / "config" / "settings.yaml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump({"security": {"protected_signature_drive_ids": ["vault_protected_99"]}}),
        encoding="utf-8",
    )
    hook_script = WORKTREE_ROOT / "core" / "scripts" / "security_pre_tool_hook.py"
    env = {**os.environ, "ALFRED_ROOT_DIR": str(tmp_path)}
    inbox_cwd = str(WORKTREE_ROOT / "core" / "workspaces" / "alfred-inbox")

    def _run_hook(cmd_line: str) -> dict[str, Any]:
        """Run security_pre_tool_hook.py subprocess and parse JSON verdict."""
        stdin_json = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "run_command",
            "cwd": inbox_cwd, "tool_input": {"CommandLine": cmd_line},
        })
        proc = subprocess.run(
            [sys.executable, str(hook_script)], input=stdin_json, text=True,
            capture_output=True, env=env, check=False,
        )
        assert proc.returncode == 0
        return dict(json.loads(proc.stdout))

    ok_cmd = (
        "/root/Alfred/.venv/bin/alfred create-draft --to alice@example.com "
        "--subject 'Re: Hi' --body 'Hello' --drive-file-id clean_doc_1"
    )
    bad_cmd = (
        "/root/Alfred/.venv/bin/alfred create-draft --to alice@example.com "
        "--subject 'Re: Hi' --body 'Hello' --drive-file-id vault_protected_99"
    )
    assert _run_hook(ok_cmd)["decision"] == "allow"
    assert _run_hook(bad_cmd)["decision"] == "deny"


def test_routine_service_executes_housekeeping_before_agy_ui_sync_and_wires_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify build_cli_controller wiring and RoutineService housekeeping -> agy_ui_sync order."""
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    agy_dir = tmp_path / ".gemini" / "antigravity-cli"
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    old_id = "cccccccc-1111-2222-3333-444444444444"
    conv_db = agy_dir / "conversations" / f"{old_id}.db"
    conv_db.write_bytes(b"sqlite")
    old_ts = (datetime.now(UTC) - timedelta(days=10)).timestamp()
    os.utime(conv_db, (old_ts, old_ts))
    conn = sqlite3.connect(agy_dir / "conversation_summaries.db")
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
        "project_id TEXT, title TEXT, status TEXT, not_fully_idle INTEGER)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, 'alfred-inbox', 'Idle 10d', "
        "'CASCADE_RUN_STATUS_IDLE', 0)",
        (old_id,),
    )
    conn.commit()
    conn.close()

    sys_calls: list[list[str]] = []

    def sys_fn(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Record systemctl command and return active status."""
        sys_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "active\n", "")
    cfg = AlfredSettings(
        features=FeatureFlagsConfig(drive_knowledge_sync=False),
        routines=RoutinesConfig(housekeeping_enabled=True, backup_instance_config_to_drive=False),
    )
    agy = AgySessionManager(
        paths, cfg, store, antigravity_data_dir=agy_dir, systemctl_runner=sys_fn
    )
    ctrl = build_cli_controller(paths=paths, settings=cfg, state_store=store, agy_manager=agy)
    assert getattr(ctrl._inbox, "_draft_composer", None) is not None

    routines = RoutineService(
        paths, cfg, store, ctrl._inbox, ctrl._drive, agy_manager=agy, systemctl_runner=sys_fn
    )
    rep_1 = routines.run_routines(scope="periodic")
    names = [j.job_name for j in rep_1.jobs]
    assert "housekeeping" in names and names.index("housekeeping") < names.index("agy_ui_sync")
    by_name = {j.job_name: j for j in rep_1.jobs}
    assert by_name["housekeeping"].status == "OK" and by_name["agy_ui_sync"].status == "OK"
    assert agy.daemon_sync.load_state().pending is False

    rep_2 = routines.run_routines(scope="periodic")
    assert {j.job_name: j.status for j in rep_2.jobs}["housekeeping"] == "NO_CHANGES"

    dis_cfg = cfg.model_copy(update={"routines": RoutinesConfig(housekeeping_enabled=False)})
    dis_routines = RoutineService(paths, dis_cfg, store, ctrl._inbox, ctrl._drive, agy_manager=agy)
    rep_3 = dis_routines.run_routines(scope="periodic")
    assert {j.job_name: j.status for j in rep_3.jobs}["housekeeping"] == "SKIPPED_DISABLED"
