"""End-to-end CLI workflow tests for Drive search, multipart create-draft, and send-draft."""

from __future__ import annotations

import base64
import email
import email.policy
import json
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from alfred.domain.models import AlfredPaths, DriveEntry, DriveMetadataIndex
from alfred.main import main
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, GSHEET_MIME
from alfred.services.google_auth import GoogleOAuthService


def _b64u(raw: bytes) -> str:
    """Encode raw bytes into unpadded URL-safe base64 ASCII."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_raw_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode URL-safe base64 RFC 2822 bytes into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    parsed = email.message_from_bytes(
        base64.urlsafe_b64decode(padded), policy=email.policy.default
    )
    assert isinstance(parsed, ParsedEmailMessage)
    return parsed


class _Exec:
    """Wrap a dict or bytes value behind a Google discovery execute method."""

    def __init__(self, payload: Any) -> None:
        """Store in-memory response object."""
        self._payload = payload

    def execute(self) -> Any:
        """Return stored response object."""
        return self._payload


class _StatefulE2EGmailDrafts:
    """In-memory Gmail drafts resource tracking create, get, update, and send transitions."""

    def __init__(self, parent: _StatefulE2EGmailUsers) -> None:
        """Bind drafts resource to parent users state."""
        self._u = parent

    def create(self, **kwargs: Any) -> _Exec:
        """Persist a newly composed draft in memory without sending."""
        body = dict(kwargs["body"])
        msg = dict(body.get("message", {}))
        self._u.seq += 1
        draft_id = f"dr_e2e_{self._u.seq}"
        thread_id = str(msg.get("threadId") or f"th_new_{self._u.seq}")
        stored = {
            "id": draft_id,
            "message": {
                "id": f"m_draft_{self._u.seq}",
                "threadId": thread_id,
                "raw": str(msg.get("raw", "")),
            },
        }
        self._u.drafts_store[draft_id] = stored
        return _Exec(dict(stored))

    def get(self, **kwargs: Any) -> _Exec:
        """Return stored draft resource including raw RFC 2822 payload."""
        did = str(kwargs["id"])
        return _Exec(dict(self._u.drafts_store[did]))

    def update(self, **kwargs: Any) -> _Exec:
        """Update stored draft raw MIME message in place."""
        did = str(kwargs["id"])
        upd_msg = dict(kwargs["body"].get("message", {}))
        cur_msg = dict(self._u.drafts_store[did]["message"])
        cur_msg.update(upd_msg)
        self._u.drafts_store[did] = {"id": did, "message": cur_msg}
        return _Exec(dict(self._u.drafts_store[did]))

    def send(self, **kwargs: Any) -> _Exec:
        """Record sent draft snapshot and return sent Gmail message metadata."""
        did = str(kwargs["body"]["id"])
        snap = dict(self._u.drafts_store[did]["message"])
        self._u.sent_messages.append(snap)
        return _Exec({"id": f"sent_{did}", "threadId": str(snap.get("threadId", ""))})


class _StatefulE2EGmailThreads:
    """In-memory Gmail threads resource supporting get and archive label modifications."""

    def __init__(self, parent: _StatefulE2EGmailUsers) -> None:
        """Bind threads resource to parent users state."""
        self._u = parent

    def get(self, **kwargs: Any) -> _Exec:
        """Return chronological messages for target thread."""
        tid = str(kwargs["id"])
        return _Exec({"id": tid, "messages": list(self._u.thread_messages.get(tid, []))})

    def modify(self, **kwargs: Any) -> _Exec:
        """Apply removeLabelIds to target thread label set."""
        tid = str(kwargs["id"])
        rem = {str(lbl) for lbl in kwargs["body"].get("removeLabelIds", [])}
        self._u.thread_labels[tid] = self._u.thread_labels.get(tid, set()) - rem
        return _Exec({"id": tid})


class _StatefulE2EGmailUsers:
    """In-memory Gmail users() resource exposing drafts() and threads()."""

    def __init__(self) -> None:
        """Initialize draft map, sent log, and thread state."""
        self.seq = 0
        self.drafts_store: dict[str, dict[str, Any]] = {}
        self.sent_messages: list[dict[str, Any]] = []
        self.thread_labels: dict[str, set[str]] = {"th_e2e_100": {"INBOX", "UNREAD"}}
        inbound = {
            "id": "m_inbound_100", "threadId": "th_e2e_100", "labelIds": ["INBOX", "UNREAD"],
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "counsel@example.com"},
                    {"name": "To", "value": "chief@my-domain.example"},
                    {"name": "Subject", "value": "Dossier immobilier 2026"},
                    {"name": "Message-ID", "value": "<inbound-100@example.com>"},
                    {"name": "References", "value": "<root-100@example.com>"},
                ],
                "body": {"data": _b64u(b"Merci de nous adresser le contrat et le suivi.")},
            },
        }
        self.thread_messages: dict[str, list[dict[str, Any]]] = {"th_e2e_100": [inbound]}

    def drafts(self) -> _StatefulE2EGmailDrafts:
        """Return stateful drafts resource."""
        return _StatefulE2EGmailDrafts(self)

    def threads(self) -> _StatefulE2EGmailThreads:
        """Return stateful threads resource."""
        return _StatefulE2EGmailThreads(self)


class _StatefulE2EGmailClient:
    """Minimal Gmail v1 client exposing stateful users()."""

    def __init__(self, users_res: _StatefulE2EGmailUsers) -> None:
        """Bind users resource."""
        self._users = users_res

    def users(self) -> _StatefulE2EGmailUsers:
        """Return stateful users resource."""
        return self._users


def _seed_e2e_settings_and_index(tmp_path: Path) -> AlfredPaths:
    """Write settings.yaml and populate DriveMetadataIndex in tmp_path."""
    paths = AlfredPaths.from_env(tmp_path)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_yaml: dict[str, Any] = {
        "archive_processed_emails_by_default": True,
        "antigravity": {"sync_daemon_on_changes": False},
        "identity": {
            "default_send_as_email": "chief@my-domain.example",
            "default_send_as_display_name": "Cabinet Familial",
        },
        "security": {"protected_signature_drive_ids": ["vault_sig_dir"]},
        "workspace_mcp": {"mode": "rest_only"},
        "mcp": {"public_url": "https://alfred.my-domain.example"},
    }
    paths.settings_path.write_text(
        yaml.safe_dump(settings_yaml, sort_keys=False), encoding="utf-8"
    )
    entries = {
        "fld_pat": DriveEntry(
            file_id="fld_pat", name="02_Patrimoine", mime_type=FOLDER_MIME,
            path="/02_Patrimoine", is_folder=True,
        ),
        "drv_contract_pdf": DriveEntry(
            file_id="drv_contract_pdf", name="Contrat_Bail_Signé.pdf",
            mime_type="application/pdf", parents=["fld_pat"],
            path="/02_Patrimoine/Contrat_Bail_Signé.pdf",
        ),
        "drv_budget_sheet": DriveEntry(
            file_id="drv_budget_sheet", name="Échéancier_Prévisionnel_2026",
            mime_type=GSHEET_MIME, parents=["fld_pat"],
            path="/02_Patrimoine/Échéancier_Prévisionnel_2026",
        ),
    }
    StateStore(paths).drive_index.save(
        DriveMetadataIndex(entries=entries, folder_count=1, file_count=2)
    )
    return paths


def _setup_e2e_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pdf_bytes: bytes,
    sheet_pdf_bytes: bytes,
) -> tuple[_StatefulE2EGmailUsers, MagicMock]:
    """Wire environment variables and Google OAuth/discovery mocks for E2E CLI runs."""
    _seed_e2e_settings_and_index(tmp_path)
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    drive_meta: dict[str, dict[str, Any]] = {
        "drv_contract_pdf": {
            "id": "drv_contract_pdf", "name": "Contrat_Bail_Signé.pdf",
            "mimeType": "application/pdf", "parents": ["fld_pat"],
            "trashed": False, "size": str(len(pdf_bytes)),
        },
        "drv_budget_sheet": {
            "id": "drv_budget_sheet", "name": "Échéancier_Prévisionnel_2026",
            "mimeType": GSHEET_MIME, "parents": ["fld_pat"], "trashed": False,
        },
    }
    drive_cli = MagicMock()
    files_api = drive_cli.files.return_value
    files_api.get.side_effect = lambda **kw: _Exec(dict(drive_meta[str(kw["fileId"])]))
    files_api.get_media.side_effect = lambda **_kw: _Exec(pdf_bytes)
    files_api.export.side_effect = lambda **_kw: _Exec(sheet_pdf_bytes)

    gmail_users = _StatefulE2EGmailUsers()
    gmail_cli = _StatefulE2EGmailClient(gmail_users)
    monkeypatch.setattr(GoogleOAuthService, "load_credentials", lambda self: MagicMock())
    monkeypatch.setattr(
        GoogleOAuthService, "build_api_client",
        lambda self, name, _ver: gmail_cli if name == "gmail" else drive_cli,
    )
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda name, _ver, credentials=None: drive_cli if name == "drive" else MagicMock(),
    )
    return gmail_users, drive_cli


def _assert_sent_e2e_mime(
    raw_b64: str, pdf_bytes: bytes, sheet_pdf_bytes: bytes
) -> None:
    """Assert headers, French UTF-8 body, and multipart attachments on sent message."""
    sent_mime = _decode_raw_mime(raw_b64)
    assert sent_mime["From"] == "Cabinet Familial <chief@my-domain.example>"
    assert sent_mime["To"] == "counsel@example.com"
    assert sent_mime["Cc"] == "co-owner@example.com, auditor@example.com"
    assert sent_mime["In-Reply-To"] == "<inbound-100@example.com>"
    sent_body = sent_mime.get_body(preferencelist=("plain",))
    assert sent_body is not None and "échéancier 2026" in sent_body.get_content()

    sent_atts = list(sent_mime.iter_attachments())
    assert len(sent_atts) == 2
    assert sent_atts[0].get_filename() == "Contrat_Bail_Signé.pdf"
    assert sent_atts[0].get_payload(decode=True) == pdf_bytes
    assert sent_atts[1].get_filename() == "Échéancier_Prévisionnel_2026.pdf"
    assert sent_atts[1].get_payload(decode=True) == sheet_pdf_bytes


def test_e2e_search_drive_create_multipart_draft_and_send_draft_archives_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify full E2E pipeline: search-drive -> create-draft -> inspect raw -> send-draft."""
    pdf_bytes = b"%PDF-1.7-signed-lease-contract-bytes"
    sheet_pdf_bytes = b"%PDF-1.4-exported-schedule-spreadsheet"
    gmail_users, drive_cli = _setup_e2e_environment(
        tmp_path, monkeypatch, pdf_bytes, sheet_pdf_bytes
    )

    assert main(["search-drive", "--query", "02_patrimoine"]) == 0
    hits = json.loads(capsys.readouterr().out)
    hit_ids = {item["name"]: item["file_id"] for item in hits if not item["is_folder"]}
    pdf_id, sheet_id = hit_ids["Contrat_Bail_Signé.pdf"], hit_ids["Échéancier_Prévisionnel_2026"]

    french_body = (
        "Bonjour Maître,\n\n"
        "Veuillez trouver ci-joint le contrat signé ainsi que l'échéancier 2026.\n\n"
        "Bien cordialement,"
    )
    draft_argv = [
        "create-draft", "--to", "counsel@example.com",
        "--cc", "co-owner@example.com", "--cc", "auditor@example.com",
        "--subject", "Re: Dossier immobilier 2026 — Pièces validées", "--body", french_body,
        "--thread-id", "th_e2e_100", "--drive-file-id", pdf_id, "--drive-file-id", sheet_id,
    ]
    assert main(draft_argv) == 0
    draft_out = json.loads(capsys.readouterr().out)
    draft_id = str(draft_out["draft_id"])
    assert draft_id == "dr_e2e_1" and draft_out["thread_id"] == "th_e2e_100"
    assert draft_out["cc"] == ["co-owner@example.com", "auditor@example.com"]
    assert [a["filename"] for a in draft_out["attachments"]] == [
        "Contrat_Bail_Signé.pdf", "Échéancier_Prévisionnel_2026.pdf",
    ]
    assert gmail_users.sent_messages == []
    assert "INBOX" in gmail_users.thread_labels["th_e2e_100"]

    pre_mime = _decode_raw_mime(str(gmail_users.drafts_store[draft_id]["message"]["raw"]))
    assert pre_mime["From"] == "Cabinet Familial <chief@my-domain.example>"
    assert pre_mime["In-Reply-To"] == "<inbound-100@example.com>"

    assert main(["send-draft", "--draft-id", draft_id, "--thread-id", "th_e2e_100"]) == 0
    send_out = json.loads(capsys.readouterr().out)
    assert send_out["sent_message_id"] == f"sent_{draft_id}" and send_out["thread_archived"] is True
    assert "INBOX" not in gmail_users.thread_labels["th_e2e_100"]
    assert len(gmail_users.sent_messages) == 1
    _assert_sent_e2e_mime(str(gmail_users.sent_messages[0]["raw"]), pdf_bytes, sheet_pdf_bytes)
    assert drive_cli.files.return_value.get_media.call_count == 1
    assert drive_cli.files.return_value.export.call_count == 1
