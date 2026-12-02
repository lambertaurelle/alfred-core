"""Unit tests for Gmail draft Drive attachment models, MIME helpers, composer, and MCP auth."""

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
from pydantic import ValidationError

from alfred.domain.feature_models import IdentityConfig, SecurityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveEntry,
    DriveMetadataIndex,
    EmailMessage,
)
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import (
    FOLDER_MIME,
    GDOC_MIME,
    GSHEET_MIME,
    GSLIDE_MIME,
    DriveService,
)
from alfred.services.gmail_mime_helpers import encode_mime_message, rewrite_draft_from_header
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError


def _decode_raw_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode a URL-safe base64 RFC 2822 string into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


class _ExecResult:
    """Wrap an in-memory payload or exception behind a Google API execute method."""

    def __init__(self, value: Any) -> None:
        """Store response payload or exception."""
        self._value = value

    def execute(self) -> Any:
        """Return stored response or raise stored exception."""
        if isinstance(self._value, BaseException):
            raise self._value
        return self._value


class _FakeDriveFilesApi:
    """In-memory Google Drive v3 files resource recording get, get_media, and export calls."""

    def __init__(
        self,
        metadata_by_id: dict[str, dict[str, Any]],
        media_by_id: dict[str, bytes],
        exported_by_id: dict[str, bytes],
    ) -> None:
        """Initialize fake Drive files storage maps and call logs."""
        self._meta = metadata_by_id
        self._media = media_by_id
        self._exported = exported_by_id
        self.get_calls: list[tuple[str, str]] = []
        self.get_media_calls: list[str] = []
        self.export_calls: list[tuple[str, str]] = []

    def get(self, **kwargs: Any) -> _ExecResult:
        """Return stored file metadata and record requested fields."""
        fid = str(kwargs["fileId"])
        fields = str(kwargs.get("fields", ""))
        self.get_calls.append((fid, fields))
        return _ExecResult(dict(self._meta[fid]))

    def get_media(self, **kwargs: Any) -> _ExecResult:
        """Return binary file bytes and record download call."""
        fid = str(kwargs["fileId"])
        self.get_media_calls.append(fid)
        return _ExecResult(self._media[fid])

    def export(self, **kwargs: Any) -> _ExecResult:
        """Return exported PDF bytes for Workspace native documents."""
        fid = str(kwargs["fileId"])
        mime = str(kwargs["mimeType"])
        self.export_calls.append((fid, mime))
        return _ExecResult(self._exported[fid])


class _FakeDriveClient:
    """Minimal Google Drive v3 discovery double exposing files()."""

    def __init__(self, files_api: _FakeDriveFilesApi) -> None:
        """Bind fake files API resource."""
        self._files_api = files_api

    def files(self) -> _FakeDriveFilesApi:
        """Return fake Drive files resource."""
        return self._files_api


def _build_composer_unit_fixture(
    tmp_path: Path,
) -> tuple[AlfredPaths, StateStore, _FakeDriveFilesApi, MagicMock, AlfredSettings]:
    """Create unit-test paths, state store, fake Drive client, and mocked Gmail client."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    meta = {
        "bin_pdf": {
            "id": "bin_pdf", "name": "Contrat_Cadre_2026.pdf", "mimeType": "application/pdf",
            "parents": ["fld_contracts"], "trashed": False, "size": "18",
        },
        "doc_1": {
            "id": "doc_1", "name": "Note_Synthese", "mimeType": GDOC_MIME,
            "parents": ["fld_contracts"], "trashed": False,
        },
        "sheet_1": {
            "id": "sheet_1", "name": "Tableau_2026.PDF", "mimeType": GSHEET_MIME,
            "parents": ["fld_contracts"], "trashed": False,
        },
        "slide_1": {
            "id": "slide_1", "name": "Présentation_Été", "mimeType": GSLIDE_MIME,
            "parents": ["fld_contracts"], "trashed": False,
        },
    }
    exported = {
        "doc_1": b"%PDF-1.4-doc-export",
        "sheet_1": b"%PDF-1.4-sheet-export",
        "slide_1": b"%PDF-1.4-slide-export",
    }
    files_api = _FakeDriveFilesApi(meta, {"bin_pdf": b"%PDF-1.7-binary-ok"}, exported)
    gmail_cli = MagicMock()
    gmail_cli.users.return_value.drafts.return_value.create.side_effect = lambda **kw: _ExecResult(
        {
            "id": "dr_unit_1",
            "message": {
                "id": "msg_unit_1",
                "threadId": str(kw["body"]["message"].get("threadId", "th_generated_1")),
            },
        }
    )
    settings = AlfredSettings(
        identity=IdentityConfig(
            default_send_as_email="office@my-domain.example",
            default_send_as_display_name="Alfred Chief",
        ),
        security=SecurityConfig(protected_signature_drive_ids=["vault_root"]),
    )
    return paths, store, files_api, gmail_cli, settings


def test_attachment_domain_models_immutability_and_defaults() -> None:
    """Verify frozen Pydantic domain models and default field factories."""
    from alfred.domain.attachment_models import (
        ComposedGmailDraftResult,
        DraftAttachmentSummary,
        MimeAttachmentPayload,
    )

    payload = MimeAttachmentPayload(
        filename="report.pdf",
        mime_type="application/pdf",
        data=b"%PDF-1.4",
    )
    assert payload.drive_file_id == ""
    with pytest.raises(ValidationError):
        payload.filename = "mutated.pdf"

    summary = DraftAttachmentSummary(
        drive_file_id="drv_1",
        filename="report.pdf",
        mime_type="application/pdf",
        size_bytes=8,
    )
    with pytest.raises(ValidationError):
        summary.size_bytes = 99

    result = ComposedGmailDraftResult(
        draft_id="dr_1",
        to="alice@example.com",
        subject="Quarterly update",
    )
    assert result.message_id == ""
    assert result.thread_id == ""
    assert result.cc == []
    assert result.from_header == ""
    assert result.attachments == []
    with pytest.raises(ValidationError):
        result.subject = "Changed"


def test_encode_multipart_mime_message_bilingual_utf8_cc_and_threading() -> None:
    """Verify RFC 2822 multipart encoding with UTF-8 FR/EN text, Cc, threading, and fallback."""
    from alfred.domain.attachment_models import MimeAttachmentPayload
    from alfred.services.gmail_mime_helpers import encode_multipart_mime_message

    atts = [
        MimeAttachmentPayload(
            filename="Relevé_Échéancier_2026.pdf",
            mime_type="application/pdf",
            data=b"%PDF-1.4 accented",
            drive_file_id="f_pdf",
        ),
        MimeAttachmentPayload(
            filename="../unsafe_dir/archive.bin",
            mime_type="malformed_without_slash",
            data=b"\x00\x01\xfe\xff",
            drive_file_id="f_bin",
        ),
    ]
    raw_b64 = encode_multipart_mime_message(
        "counsel@example.com",
        "Suivi échéancier — Annual Review",
        "Bonjour,\nVeuillez vérifier l'échéancier ci-joint.\nBest regards,",
        cc_addrs=["alice@example.com", "   ", " bob@example.com "],
        in_reply_to="<parent-9@example.com>",
        references="<root-1@example.com> <parent-9@example.com>",
        from_addr="Alfred Chief <office@my-domain.example>",
        attachments=atts,
    )
    parsed = _decode_raw_mime(raw_b64)
    assert parsed["From"] == "Alfred Chief <office@my-domain.example>"
    assert parsed["To"] == "counsel@example.com"
    assert parsed["Cc"] == "alice@example.com, bob@example.com"
    assert parsed["Subject"] == "Suivi échéancier — Annual Review"
    assert parsed["In-Reply-To"] == "<parent-9@example.com>"
    assert parsed["References"] == "<root-1@example.com> <parent-9@example.com>"
    body_part = parsed.get_body(preferencelist=("plain",))
    assert body_part is not None
    assert "Veuillez vérifier l'échéancier ci-joint." in body_part.get_content()

    extracted = list(parsed.iter_attachments())
    assert len(extracted) == 2
    assert extracted[0].get_filename() == "Relevé_Échéancier_2026.pdf"
    assert extracted[0].get_content_type() == "application/pdf"
    assert extracted[0].get_payload(decode=True) == b"%PDF-1.4 accented"
    assert extracted[1].get_filename() == "archive.bin"
    assert extracted[1].get_content_type() == "application/octet-stream"
    assert extracted[1].get_payload(decode=True) == b"\x00\x01\xfe\xff"

    reply_only = _decode_raw_mime(
        encode_multipart_mime_message("a@example.com", "Re: Test", "Ok", in_reply_to="<m1@ex>")
    )
    assert reply_only["In-Reply-To"] == "<m1@ex>" and reply_only["References"] == "<m1@ex>"
    refs_only = _decode_raw_mime(
        encode_multipart_mime_message("a@example.com", "Fwd: Test", "Ok", references="<r0@ex>")
    )
    assert refs_only["In-Reply-To"] is None and refs_only["References"] == "<r0@ex>"


def test_encode_mime_backward_compat_and_rewrite_draft_preserves_multipart() -> None:
    """Verify encode_mime_message compatibility and rewrite_draft_from_header attachment safety."""
    from alfred.domain.attachment_models import MimeAttachmentPayload
    from alfred.services.gmail_mime_helpers import encode_multipart_mime_message

    legacy_b64 = encode_mime_message(
        "alice@example.com",
        "Legacy Subject",
        "Plain body text",
        in_reply_to="<id-1@example.com>",
        from_addr="owner@example.com",
    )
    legacy_msg = _decode_raw_mime(legacy_b64)
    assert legacy_msg["To"] == "alice@example.com"
    assert legacy_msg["From"] == "owner@example.com"
    assert legacy_msg["References"] == "<id-1@example.com>"

    multi_b64 = encode_multipart_mime_message(
        "counsel@example.com",
        "Multipart Rewrite Check",
        "Texte principal conservé.",
        cc_addrs=["cc1@example.com", "cc2@example.com"],
        from_addr="old@example.com",
        attachments=[
            MimeAttachmentPayload(
                filename="Annexe_Signée.pdf",
                mime_type="application/pdf",
                data=b"%PDF-1.5-annexe-intact",
            )
        ],
    )
    fake_cli = MagicMock()
    drafts_res = fake_cli.users.return_value.drafts.return_value
    drafts_res.get.return_value.execute.return_value = {
        "id": "dr_rw_1",
        "message": {"threadId": "th_rw_1", "raw": multi_b64},
    }
    rewrite_draft_from_header(fake_cli, "dr_rw_1", "New Alias <alias@my-domain.example>")
    upd_kwargs = drafts_res.update.call_args.kwargs
    assert upd_kwargs["body"]["message"]["threadId"] == "th_rw_1"
    rewritten = _decode_raw_mime(str(upd_kwargs["body"]["message"]["raw"]))
    assert rewritten["From"] == "New Alias <alias@my-domain.example>"
    assert rewritten["Cc"] == "cc1@example.com, cc2@example.com"
    att_parts = list(rewritten.iter_attachments())
    assert len(att_parts) == 1
    assert att_parts[0].get_filename() == "Annexe_Signée.pdf"
    assert att_parts[0].get_payload(decode=True) == b"%PDF-1.5-annexe-intact"


def test_drive_service_public_assert_not_protected(tmp_path: Path) -> None:
    """Verify DriveService.assert_not_protected blocks direct and nested vault entries."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    settings = AlfredSettings(
        security=SecurityConfig(protected_signature_drive_ids=["vault_root"])
    )
    store.drive_index.save(
        DriveMetadataIndex(
            entries={
                "vault_root": DriveEntry(
                    file_id="vault_root", name="Vault", mime_type=FOLDER_MIME, is_folder=True
                ),
                "vault_sub": DriveEntry(
                    file_id="vault_sub",
                    name="Sub",
                    mime_type=FOLDER_MIME,
                    parents=["vault_root"],
                    is_folder=True,
                ),
                "sig_scan": DriveEntry(
                    file_id="sig_scan",
                    name="sig.png",
                    mime_type="image/png",
                    parents=["vault_sub"],
                ),
                "public_doc": DriveEntry(
                    file_id="public_doc", name="note.pdf", mime_type="application/pdf"
                ),
            }
        )
    )
    drive_svc = DriveService(paths, settings, store, drive_client=MagicMock())
    drive_svc.assert_not_protected("public_doc")
    with pytest.raises(PermissionError):
        drive_svc.assert_not_protected("vault_root")
    with pytest.raises(PermissionError):
        drive_svc.assert_not_protected("sig_scan")


def test_draft_composer_binary_get_media_and_workspace_pdf_exports(tmp_path: Path) -> None:
    """Verify GmailDraftComposerService binary download and Docs/Sheets/Slides PDF export."""
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    paths, store, files_api, gmail_cli, settings = _build_composer_unit_fixture(tmp_path)
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, settings, store, drive_client=_FakeDriveClient(files_api))
    composer = GmailDraftComposerService(settings, gmail_svc, drive_svc)

    res = composer.compose_draft(
        "recipient@example.com",
        "Envoi groupé documents",
        "Bonjour, voici les quatre pièces.",
        cc_addrs=["copy@example.com"],
        drive_file_ids=["bin_pdf", "doc_1", "sheet_1", "slide_1"],
    )
    assert res.draft_id == "dr_unit_1"
    assert res.message_id == "msg_unit_1"
    assert res.to == "recipient@example.com"
    assert res.cc == ["copy@example.com"]
    assert "office@my-domain.example" in res.from_header
    assert [a.filename for a in res.attachments] == [
        "Contrat_Cadre_2026.pdf",
        "Note_Synthese.pdf",
        "Tableau_2026.PDF",
        "Présentation_Été.pdf",
    ]
    assert all(a.mime_type == "application/pdf" for a in res.attachments)
    assert res.attachments[0].size_bytes == len(b"%PDF-1.7-binary-ok")
    assert files_api.get_media_calls == ["bin_pdf"]
    assert files_api.export_calls == [
        ("doc_1", "application/pdf"),
        ("sheet_1", "application/pdf"),
        ("slide_1", "application/pdf"),
    ]
    drafts_res = gmail_cli.users.return_value.drafts.return_value
    drafts_res.send.assert_not_called()
    gmail_cli.users.return_value.messages.return_value.send.assert_not_called()


def test_draft_composer_custom_names_and_thread_reply_best_effort(tmp_path: Path) -> None:
    """Verify custom attachment_names override and resilient thread In-Reply-To resolution."""
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    paths, store, files_api, gmail_cli, settings = _build_composer_unit_fixture(tmp_path)
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    drive_svc = DriveService(paths, settings, store, drive_client=_FakeDriveClient(files_api))
    composer = GmailDraftComposerService(settings, gmail_svc, drive_svc)

    gmail_svc.get_thread_messages = MagicMock(  # type: ignore[method-assign]
        return_value=[
            EmailMessage(
                message_id="m_1",
                thread_id="th_42",
                sender="counsel@example.com",
                subject="Thread Follow-Up",
                headers={"message-id": "<first@example.com>"},
            ),
            EmailMessage(
                message_id="m_2",
                thread_id="th_42",
                sender="counsel@example.com",
                subject="Re: Thread Follow-Up",
                headers={
                    "message-id": "<second@example.com>",
                    "references": "<first@example.com>",
                },
            ),
        ]
    )
    res = composer.compose_draft(
        "counsel@example.com",
        "Re: Thread Follow-Up",
        "Ci-joint les versions renommées.",
        thread_id="th_42",
        drive_file_ids=["bin_pdf", "doc_1"],
        attachment_names=["01_Accord_Signe.pdf", "02_Note_Finale.pdf"],
    )
    assert res.thread_id == "th_42"
    assert [a.filename for a in res.attachments] == ["01_Accord_Signe.pdf", "02_Note_Finale.pdf"]
    create_body = gmail_cli.users.return_value.drafts.return_value.create.call_args.kwargs["body"]
    assert create_body["message"]["threadId"] == "th_42"
    mime_msg = _decode_raw_mime(str(create_body["message"]["raw"]))
    assert mime_msg["In-Reply-To"] == "<second@example.com>"
    assert "<second@example.com>" in str(mime_msg["References"])

    gmail_svc.get_thread_messages = MagicMock(return_value=[])  # type: ignore[method-assign]
    empty_res = composer.compose_draft("a@example.com", "Re: Empty", "Body", thread_id="th_empty")
    assert empty_res.thread_id == "th_empty"

    gmail_svc.get_thread_messages = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("Transient thread read failure")
    )
    err_res = composer.compose_draft("a@example.com", "Re: Resilient", "Body", thread_id="th_err")
    assert err_res.thread_id == "th_err"


def test_workspace_mcp_client_wraps_refresh_and_google_auth_errors(tmp_path: Path) -> None:
    """Verify WorkspaceMcpClient._rpc_call wraps RefreshError and GoogleAuthError."""
    paths = AlfredPaths.from_env(tmp_path)
    cfg = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.MCP_PREFERRED))
    oauth = GoogleOAuthService(paths, cfg)
    transport = MagicMock()
    client = WorkspaceMcpClient(cfg, oauth, transport_fn=transport)

    refresh_cls: Any = RefreshError
    auth_err_cls: Any = GoogleAuthError
    for auth_exc in (
        refresh_cls("Token has been expired or revoked."),
        auth_err_cls("Transport credentials unavailable."),
    ):
        oauth.load_mcp_access_token = MagicMock(side_effect=auth_exc)  # type: ignore[method-assign]
        with pytest.raises(WorkspaceMcpTransportError) as exc_info:
            client.call_tool("gmail", "search_threads", {"query": "in:inbox"})
        assert exc_info.value.__cause__ is auth_exc
    transport.assert_not_called()
