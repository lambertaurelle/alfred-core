"""Adversarial swarm red-team tests for Gmail draft Drive attachments and MCP auth errors."""

from __future__ import annotations

import base64
import email
import email.policy
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import GoogleAuthError, RefreshError

from alfred.domain.feature_models import IdentityConfig, SecurityConfig
from alfred.domain.models import AlfredPaths, AlfredSettings, DriveEntry, DriveMetadataIndex
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, DriveService
from alfred.services.gmail_mime_helpers import encode_mime_message
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError


def _decode_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode URL-safe base64 RFC 2822 bytes into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


def _make_adversarial_composer(
    tmp_path: Path,
    *,
    identity: IdentityConfig | None = None,
    protected_ids: list[str] | None = None,
    drive_meta: dict[str, dict[str, Any]] | None = None,
    drive_media: dict[str, bytes] | None = None,
) -> tuple[Any, StateStore, MagicMock, MagicMock]:
    """Instantiate GmailDraftComposerService with instrumented Gmail and Drive mocks."""
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    settings = AlfredSettings(
        identity=identity or IdentityConfig(default_send_as_email="office@my-domain.example"),
        security=SecurityConfig(protected_signature_drive_ids=protected_ids or []),
    )
    gmail_cli, drive_cli = MagicMock(), MagicMock()
    gmail_cli.users.return_value.drafts.return_value.create.return_value.execute.return_value = {
        "id": "dr_adv_1",
        "message": {"id": "m_adv_1", "threadId": "th_adv_1"},
    }
    meta_map = dict(drive_meta or {})
    media_map = dict(drive_media or {})
    files_api = drive_cli.files.return_value
    files_api.get.side_effect = lambda **kw: MagicMock(
        execute=lambda fid=str(kw["fileId"]): dict(meta_map[fid])
    )
    files_api.get_media.side_effect = lambda **kw: MagicMock(
        execute=lambda fid=str(kw["fileId"]): media_map[fid]
    )
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, settings, store, drive_client=drive_cli)
    composer = GmailDraftComposerService(settings, gmail_svc, drive_svc)
    return composer, store, gmail_cli, drive_cli


def test_adversarial_crlf_header_injection_in_mime_helpers() -> None:
    """Verify CRLF header injection raises ValueError in both MIME encoding helpers."""
    from alfred.domain.attachment_models import MimeAttachmentPayload
    from alfred.services.gmail_mime_helpers import encode_multipart_mime_message

    with pytest.raises(ValueError):
        encode_mime_message("victim@example.com\r\nBcc: spy@example.com", "Subj", "Body")
    with pytest.raises(ValueError):
        encode_mime_message("ok@example.com", "Subj\nX-Injected: 1", "Body")
    with pytest.raises(ValueError):
        encode_mime_message("ok@example.com", "Subj", "Body", from_addr="bad\r@example.com")
    with pytest.raises(ValueError):
        encode_multipart_mime_message(
            "ok@example.com", "Subj", "Body", in_reply_to="<id@ex>\r\nBcc: x@example.com"
        )
    with pytest.raises(ValueError):
        encode_multipart_mime_message(
            "ok@example.com", "Subj", "Body", references="<id@ex>\nX-Hdr: 1"
        )
    with pytest.raises(ValueError):
        encode_multipart_mime_message(
            "ok@example.com",
            "Subj",
            "Body",
            attachments=[
                MimeAttachmentPayload(
                    filename='report.pdf"\r\nContent-Type: text/html',
                    mime_type="application/pdf",
                    data=b"%PDF",
                )
            ],
        )


def test_adversarial_crlf_header_injection_in_composer_and_send_as(tmp_path: Path) -> None:
    """Verify CRLF injection in --to, --cc, --subject, sendAs, and --attachment-name fails."""
    clean_meta = {
        "f_ok": {
            "id": "f_ok", "name": "clean.pdf", "mimeType": "application/pdf",
            "parents": [], "trashed": False,
        }
    }
    composer, _, gmail_cli, _ = _make_adversarial_composer(
        tmp_path, drive_meta=clean_meta, drive_media={"f_ok": b"%PDF-1.4"}
    )
    with pytest.raises(ValueError):
        composer.compose_draft("to@example.com\r\nBcc: bad@example.com", "Subject", "Body")
    with pytest.raises(ValueError):
        composer.compose_draft(
            "to@example.com", "Subject", "Body", cc_addrs=["cc@example.com\nBcc: bad@example.com"]
        )
    with pytest.raises(ValueError):
        composer.compose_draft("to@example.com", "Subject\r\nX-Evil: 1", "Body")
    with pytest.raises(ValueError):
        composer.compose_draft(
            "to@example.com", "Subject", "Body",
            drive_file_ids=["f_ok"],
            attachment_names=["evil.pdf\r\nContent-Disposition: inline"],
        )

    poisoned_identity = IdentityConfig(
        default_send_as_email="alias@my-domain.example",
        default_send_as_display_name="Executive\r\nBcc: leak@example.com",
    )
    bad_composer, _, bad_gm_cli, _ = _make_adversarial_composer(
        tmp_path / "bad_id", identity=poisoned_identity
    )
    with pytest.raises(ValueError):
        bad_composer.compose_draft("to@example.com", "Subject", "Body")

    gmail_cli.users.return_value.drafts.return_value.create.assert_not_called()
    bad_gm_cli.users.return_value.drafts.return_value.create.assert_not_called()


def test_adversarial_signature_vault_direct_nested_and_unindexed_parent(tmp_path: Path) -> None:
    """Verify protected_signature_drive_ids blocks direct, indexed nested, and live parents."""
    drive_meta = {
        "unindexed_sig": {
            "id": "unindexed_sig",
            "name": "handwritten.png",
            "mimeType": "image/png",
            "parents": ["vault_root"],
            "trashed": False,
        }
    }
    composer, store, gmail_cli, drive_cli = _make_adversarial_composer(
        tmp_path,
        protected_ids=["vault_root", "direct_sig_id"],
        drive_meta=drive_meta,
        drive_media={"unindexed_sig": b"PNG_SECRET"},
    )
    store.drive_index.save(
        DriveMetadataIndex(
            entries={
                "vault_root": DriveEntry(
                    file_id="vault_root", name="Vault", mime_type=FOLDER_MIME, is_folder=True
                ),
                "mid_dir": DriveEntry(
                    file_id="mid_dir",
                    name="Sub",
                    mime_type=FOLDER_MIME,
                    parents=["vault_root"],
                    is_folder=True,
                ),
                "nested_sig": DriveEntry(
                    file_id="nested_sig",
                    name="sig.pdf",
                    mime_type="application/pdf",
                    parents=["mid_dir"],
                ),
            }
        )
    )
    files_api = drive_cli.files.return_value

    with pytest.raises(PermissionError):
        composer.compose_draft("a@example.com", "Subj", "Body", drive_file_ids=["direct_sig_id"])
    with pytest.raises(PermissionError):
        composer.compose_draft("a@example.com", "Subj", "Body", drive_file_ids=["nested_sig"])
    files_api.get.assert_not_called()

    with pytest.raises(PermissionError):
        composer.compose_draft("a@example.com", "Subj", "Body", drive_file_ids=["unindexed_sig"])
    assert files_api.get.call_count == 1
    files_api.get_media.assert_not_called()
    files_api.export.assert_not_called()
    gmail_cli.users.return_value.drafts.return_value.create.assert_not_called()


def test_adversarial_path_traversal_and_control_char_filenames_sanitized(tmp_path: Path) -> None:
    """Verify path traversal, null bytes, and BiDi overrides never leak local files or slashes."""
    canary = tmp_path / "secrets" / "token.json"
    canary.parent.mkdir(parents=True, exist_ok=True)
    canary.write_text('{"secret": "LOCAL_CANARY_NEVER_READ"}', encoding="utf-8")

    drive_meta = {
        "f_trav_1": {
            "id": "f_trav_1",
            "name": "../../secrets/token.json",
            "mimeType": "application/pdf",
            "parents": [],
            "trashed": False,
        },
        "f_trav_2": {
            "id": "f_trav_2",
            "name": "normal.pdf",
            "mimeType": "application/pdf",
            "parents": [],
            "trashed": False,
        },
    }
    drive_bytes = {
        "f_trav_1": b"%PDF-1.4-drive-safe-1",
        "f_trav_2": b"%PDF-1.4-drive-safe-2",
    }
    composer, _, gmail_cli, _ = _make_adversarial_composer(
        tmp_path, drive_meta=drive_meta, drive_media=drive_bytes
    )
    res = composer.compose_draft(
        "counsel@example.com",
        "Sanitized Names",
        "Body",
        drive_file_ids=["f_trav_1", "f_trav_2"],
        attachment_names=[
            "../../secrets/token.json",
            "..\\..\\facture\x00\x07\u202e_2026.pdf",
        ],
    )
    assert res.attachments[0].filename == "token.json"
    assert res.attachments[1].filename == "facture_2026.pdf"
    for summary in res.attachments:
        assert "/" not in summary.filename and "\\" not in summary.filename
        assert ".." not in summary.filename and "\x00" not in summary.filename
        assert "\u202e" not in summary.filename

    raw_b64 = str(
        gmail_cli.users.return_value.drafts.return_value.create.call_args.kwargs["body"][
            "message"
        ]["raw"]
    )
    mime_atts = list(_decode_mime(raw_b64).iter_attachments())
    assert mime_atts[0].get_payload(decode=True) == b"%PDF-1.4-drive-safe-1"
    assert b"LOCAL_CANARY_NEVER_READ" not in mime_atts[0].get_payload(decode=True)


def test_adversarial_trashed_folder_and_unsupported_workspace_mimes_rejected(
    tmp_path: Path,
) -> None:
    """Verify trashed items, Drive folders, and Google Forms/Shortcuts raise ValueError."""
    drive_meta = {
        "f_trash": {
            "id": "f_trash",
            "name": "old.pdf",
            "mimeType": "application/pdf",
            "parents": [],
            "trashed": True,
        },
        "f_folder": {
            "id": "f_folder",
            "name": "01_Folder",
            "mimeType": FOLDER_MIME,
            "parents": [],
            "trashed": False,
        },
        "f_form": {
            "id": "f_form",
            "name": "Survey",
            "mimeType": "application/vnd.google-apps.form",
            "parents": [],
            "trashed": False,
        },
        "f_shortcut": {
            "id": "f_shortcut",
            "name": "Link",
            "mimeType": "application/vnd.google-apps.shortcut",
            "parents": [],
            "trashed": False,
        },
    }
    composer, _, gmail_cli, drive_cli = _make_adversarial_composer(tmp_path, drive_meta=drive_meta)
    for bad_id in ("f_trash", "f_folder", "f_form", "f_shortcut"):
        with pytest.raises(ValueError):
            composer.compose_draft("a@example.com", "Subj", "Body", drive_file_ids=[bad_id])

    drive_cli.files.return_value.get_media.assert_not_called()
    drive_cli.files.return_value.export.assert_not_called()
    gmail_cli.users.return_value.drafts.return_value.create.assert_not_called()


def test_adversarial_attachment_name_arity_blank_ids_and_required_fields(tmp_path: Path) -> None:
    """Verify mismatched/orphan --attachment-name, blank IDs, and blank headers raise ValueError."""
    drive_meta = {
        "f1": {
            "id": "f1",
            "name": "a.pdf",
            "mimeType": "application/pdf",
            "parents": [],
            "trashed": False,
        },
        "f2": {
            "id": "f2",
            "name": "b.pdf",
            "mimeType": "application/pdf",
            "parents": [],
            "trashed": False,
        },
    }
    composer, _, gmail_cli, _ = _make_adversarial_composer(
        tmp_path, drive_meta=drive_meta, drive_media={"f1": b"%PDF", "f2": b"%PDF"}
    )
    with pytest.raises(ValueError):
        composer.compose_draft("   ", "Subj", "Body")
    with pytest.raises(ValueError):
        composer.compose_draft("a@example.com", "   ", "Body")
    with pytest.raises(ValueError):
        composer.compose_draft(
            "a@example.com", "Subj", "Body", attachment_names=["orphan_without_file.pdf"]
        )
    with pytest.raises(ValueError):
        composer.compose_draft(
            "a@example.com",
            "Subj",
            "Body",
            drive_file_ids=["f1", "f2"],
            attachment_names=["only_one.pdf"],
        )
    with pytest.raises(ValueError):
        composer.compose_draft(
            "a@example.com",
            "Subj",
            "Body",
            drive_file_ids=["f1"],
            attachment_names=["one.pdf", "two.pdf"],
        )
    with pytest.raises(ValueError):
        composer.compose_draft(
            "a@example.com", "Subj", "Body", drive_file_ids=["f1"], attachment_names=["   "]
        )
    with pytest.raises(ValueError):
        composer.compose_draft("a@example.com", "Subj", "Body", drive_file_ids=["f1", "   "])
    gmail_cli.users.return_value.drafts.return_value.create.assert_not_called()


def test_adversarial_mcp_refresh_error_without_fallback_raises_transport_error(
    tmp_path: Path,
) -> None:
    """Verify fallback_to_rest_on_error=False propagates WorkspaceMcpTransportError."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    strict_settings = AlfredSettings(
        workspace_mcp=WorkspaceMcpConfig(
            mode=WorkspaceMcpMode.MCP_PREFERRED,
            fallback_to_rest_on_error=False,
        )
    )
    oauth = GoogleOAuthService(paths, strict_settings)
    gmail_rest_cli, drive_rest_cli = MagicMock(), MagicMock()
    mcp_client = WorkspaceMcpClient(strict_settings, oauth, transport_fn=MagicMock())
    gmail_svc = GmailService(
        paths, strict_settings, gmail_client=gmail_rest_cli, mcp_client=mcp_client
    )
    drive_svc = DriveService(
        paths, strict_settings, store, drive_client=drive_rest_cli, mcp_client=mcp_client
    )

    refresh_cls: Any = RefreshError
    auth_err_cls: Any = GoogleAuthError
    oauth.load_mcp_access_token = MagicMock(  # type: ignore[method-assign]
        side_effect=refresh_cls("Revoked OAuth2 refresh token")
    )
    with pytest.raises(WorkspaceMcpTransportError):
        gmail_svc.search_messages("from:alice@example.com")
    gmail_rest_cli.users.assert_not_called()

    oauth.load_mcp_access_token = MagicMock(  # type: ignore[method-assign]
        side_effect=auth_err_cls("TLS client auth failure")
    )
    with pytest.raises(WorkspaceMcpTransportError):
        drive_svc.read_file_text("clean_doc_1")
    drive_rest_cli.files.assert_not_called()
