"""Functional cross-service tests for CLI create-draft, attachment non-regression, and MCP."""

from __future__ import annotations

import argparse
import base64
import email
import email.policy
import json
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError

from alfred.controllers.app_factory import build_cli_controller
from alfred.controllers.attachment_cli import ATTACHMENT_COMMANDS, dispatch_attachment_command
from alfred.controllers.cli_controller import CliController
from alfred.domain.feature_models import IdentityConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, DriveEntry, DriveMetadataIndex
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, GDOC_MIME, DriveService
from alfred.services.evolve_worktree_service import EvolveWorktreeService
from alfred.services.gmail_drive_bridge_service import GmailDriveBridgeService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient


def _b64u(raw: bytes) -> str:
    """Encode raw bytes to unpadded URL-safe base64 ASCII."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode URL-safe base64 RFC 2822 bytes into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


def _build_fake_gmail_cli() -> tuple[MagicMock, list[dict[str, Any]]]:
    """Build mocked Gmail v1 client capturing created draft bodies."""
    gmail_cli = MagicMock()
    created_bodies: list[dict[str, Any]] = []
    users = gmail_cli.users.return_value

    def _create_draft(**kwargs: Any) -> MagicMock:
        """Record draft creation payload and return synthetic draft resource."""
        body = dict(kwargs["body"])
        created_bodies.append(body)
        idx = len(created_bodies)
        th_id = str(body.get("message", {}).get("threadId") or f"th_standalone_{idx}")
        res = {"id": f"dr_func_{idx}", "message": {"id": f"m_func_{idx}", "threadId": th_id}}
        return MagicMock(execute=lambda: res)

    users.drafts.return_value.create.side_effect = _create_draft
    thread_msg = {
        "id": "m_prev_9", "threadId": "th_func_9",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "counsel@example.com"},
                {"name": "To", "value": "office@my-domain.example"},
                {"name": "Subject", "value": "Annual Review"},
                {"name": "Message-ID", "value": "<last-in-thread@example.com>"},
            ],
            "body": {"data": _b64u(b"Merci de transmettre les pieces.")},
        },
    }
    users.threads.return_value.get.return_value.execute.return_value = {
        "id": "th_func_9", "messages": [thread_msg],
    }
    users.messages.return_value.list.return_value.execute.return_value = {
        "messages": [{"id": "m_att_src"}]
    }
    att_part = {
        "mimeType": "text/plain", "filename": "memo.txt",
        "headers": [{"name": "Content-Disposition", "value": "attachment"}],
        "body": {"data": _b64u(b"Contenu memo UTF-8"), "size": 18},
    }
    users.messages.return_value.get.return_value.execute.return_value = {
        "id": "m_att_src", "threadId": "th_att",
        "payload": {"mimeType": "multipart/mixed", "parts": [att_part]},
    }
    return gmail_cli, created_bodies


def _build_fake_drive_cli() -> MagicMock:
    """Build mocked Google Drive v3 client serving folder, Doc, and binary PDF items."""
    drive_cli = MagicMock()
    drive_meta: dict[str, dict[str, Any]] = {
        "fld_1": {
            "id": "fld_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
            "parents": [], "trashed": False,
        },
        "drv_doc_1": {
            "id": "drv_doc_1", "name": "Synthese_2026", "mimeType": GDOC_MIME,
            "parents": ["fld_1"], "trashed": False,
        },
        "drv_pdf_2": {
            "id": "drv_pdf_2", "name": "Bail_Signé.pdf", "mimeType": "application/pdf",
            "parents": ["fld_1"], "trashed": False, "size": "19",
        },
    }
    files = drive_cli.files.return_value
    files.get.side_effect = lambda **kw: MagicMock(
        execute=lambda fid=str(kw["fileId"]): dict(drive_meta[fid])
    )
    files.export.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.4-exported-gdoc")
    files.get_media.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.7-binary-pdf")
    files.list.return_value.execute.return_value = {"files": []}
    files.create.return_value.execute.return_value = {
        "id": "drv_saved_1", "name": "memo.txt", "mimeType": "text/plain",
    }
    return drive_cli


def test_cli_create_draft_standalone_and_lazy_controller_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify standalone create-draft via app_factory and lazy CliController fallback."""
    assert "create-draft" in ATTACHMENT_COMMANDS
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    settings = AlfredSettings(
        identity=IdentityConfig(
            default_send_as_email="office@my-domain.example",
            default_send_as_display_name="Alfred Family Office",
        )
    )
    gmail_cli, created_bodies = _build_fake_gmail_cli()
    drive_cli = _build_fake_drive_cli()
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, settings, store, drive_client=drive_cli)

    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store,
        gmail_service=gmail_svc, drive_service=drive_svc,
    )
    cmd1 = [
        "create-draft", "--to", "advisor@example.com",
        "--subject", "Point trimestriel", "--body", "Bonjour, voici le point.",
    ]
    assert ctrl.run(cmd1) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["draft_id"] == "dr_func_1" and out["attachments"] == []
    assert "threadId" not in created_bodies[0]["message"]

    lazy_ctrl = CliController(
        KnowledgeService(paths, settings, store), drive_svc, MagicMock(), MagicMock(),
        EvolveWorktreeService(paths, settings, store), store,
        gmail_service=gmail_svc, settings=settings, paths=paths, draft_composer=None,
    )
    cmd2 = ["create-draft", "--to", "bob@example.com", "--subject", "Lazy", "--body", "Ok"]
    assert lazy_ctrl.run(cmd2) == 0
    assert json.loads(capsys.readouterr().out)["draft_id"] == "dr_func_2"


def test_cli_create_draft_thread_reply_multiple_cc_send_as_and_drive_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI create-draft with --thread-id, repeatable --cc, sendAs, and Drive files."""
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    settings = AlfredSettings(
        identity=IdentityConfig(
            default_send_as_email="office@my-domain.example",
            default_send_as_display_name="Alfred Family Office",
        )
    )
    gmail_cli, created_bodies = _build_fake_gmail_cli()
    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store,
        gmail_service=GmailService(paths, settings, gmail_client=gmail_cli),
        drive_service=DriveService(paths, settings, store, drive_client=_build_fake_drive_cli()),
    )
    argv = [
        "create-draft", "--to", "counsel@example.com",
        "--cc", "alice@example.com", "--cc", "bob@example.com",
        "--subject", "Re: Annual Review", "--body", "Veuillez trouver les deux pièces.",
        "--thread-id", "th_func_9",
        "--drive-file-id", "drv_doc_1", "--drive-file-id", "drv_pdf_2",
        "--attachment-name", "01_Synthese_2026.pdf", "--attachment-name", "02_Bail_Signé.pdf",
    ]
    assert ctrl.run(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["draft_id"] == "dr_func_1" and payload["thread_id"] == "th_func_9"
    assert payload["cc"] == ["alice@example.com", "bob@example.com"]
    assert [a["filename"] for a in payload["attachments"]] == [
        "01_Synthese_2026.pdf", "02_Bail_Signé.pdf",
    ]

    msg_req = created_bodies[0]["message"]
    assert msg_req["threadId"] == "th_func_9"
    parsed = _decode_mime(str(msg_req["raw"]))
    assert parsed["From"] == "Alfred Family Office <office@my-domain.example>"
    assert parsed["Cc"] == "alice@example.com, bob@example.com"
    assert parsed["In-Reply-To"] == "<last-in-thread@example.com>"
    parts = list(parsed.iter_attachments())
    assert len(parts) == 2
    assert parts[0].get_payload(decode=True) == b"%PDF-1.4-exported-gdoc"
    assert parts[1].get_payload(decode=True) == b"%PDF-1.7-binary-pdf"


def test_attachment_cli_non_regression_and_four_arg_dispatch_compat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify existing attachment commands and 4-arg dispatch_attachment_command compatibility."""
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    fld = DriveEntry(
        file_id="fld_1", name="01_Admin", mime_type=FOLDER_MIME, path="/01_Admin", is_folder=True
    )
    store.drive_index.save(DriveMetadataIndex(entries={"fld_1": fld}, folder_count=1))
    settings = AlfredSettings()
    gmail_cli, _ = _build_fake_gmail_cli()
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, settings, store, drive_client=_build_fake_drive_cli())
    bridge = GmailDriveBridgeService(settings, store, gmail_svc, drive_svc)
    composer = GmailDraftComposerService(settings, gmail_svc, drive_svc)

    ns = argparse.Namespace(message_id="m_att_src")
    assert dispatch_attachment_command("list-attachments", bridge, settings, ns) == 0
    listed_direct = json.loads(capsys.readouterr().out)
    assert len(listed_direct) == 1 and listed_direct[0]["filename"] == "memo.txt"

    ns_draft = argparse.Namespace(
        to="a@example.com", cc=[], subject="S", body="B",
        thread_id="", drive_file_id=[], attachment_name=[],
    )
    assert (
        dispatch_attachment_command(
            "create-draft", bridge, settings, ns_draft, draft_composer=composer
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["draft_id"] == "dr_func_1"

    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store,
        gmail_service=gmail_svc, drive_service=drive_svc, attachment_bridge=bridge,
    )
    assert ctrl.run(["read-attachment", "--message-id", "m_att_src", "--index", "0"]) == 0
    assert "Contenu memo UTF-8" in json.loads(capsys.readouterr().out)["text"]
    save_cmd = ["save-attachment-to-drive", "--message-id", "m_att_src", "--parent-id", "fld_1"]
    assert ctrl.run(save_cmd) == 0
    assert json.loads(capsys.readouterr().out)["drive_file_id"] == "drv_saved_1"


def test_gmail_service_mcp_refresh_error_falls_back_to_rest_in_create_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify RefreshError on WorkspaceMcpClient falls back cleanly to REST APIs."""
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    settings = AlfredSettings(
        workspace_mcp=WorkspaceMcpConfig(
            mode=WorkspaceMcpMode.MCP_PREFERRED, fallback_to_rest_on_error=True,
        )
    )
    refresh_cls: Any = RefreshError
    oauth = GoogleOAuthService(paths, settings)
    oauth.load_mcp_access_token = MagicMock(  # type: ignore[method-assign]
        side_effect=refresh_cls("Agent token expired or revoked")
    )
    mcp_client = WorkspaceMcpClient(settings, oauth, transport_fn=MagicMock())
    gmail_cli, created_bodies = _build_fake_gmail_cli()
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli, mcp_client=mcp_client)
    drive_svc = DriveService(
        paths, settings, store, drive_client=_build_fake_drive_cli(), mcp_client=mcp_client
    )

    hits = gmail_svc.search_messages("in:inbox")
    assert len(hits) == 1 and hits[0].message_id == "m_att_src"

    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store, oauth_service=oauth,
        workspace_mcp_client=mcp_client, gmail_service=gmail_svc, drive_service=drive_svc,
    )
    cmd = [
        "create-draft", "--to", "counsel@example.com", "--subject", "Re: Annual Review",
        "--body", "Fallback REST réussi.", "--thread-id", "th_func_9",
        "--drive-file-id", "drv_pdf_2",
    ]
    assert ctrl.run(cmd) == 0
    assert json.loads(capsys.readouterr().out)["draft_id"] == "dr_func_1"
    parsed = _decode_mime(str(created_bodies[0]["message"]["raw"]))
    assert parsed["In-Reply-To"] == "<last-in-thread@example.com>"
    assert len(list(parsed.iter_attachments())) == 1
