"""Service composing Gmail drafts with in-memory Google Drive attachments and vault guards."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from alfred.domain.attachment_models import (
    ComposedGmailDraftResult,
    DraftAttachmentSummary,
    MimeAttachmentPayload,
)
from alfred.domain.models import AlfredSettings
from alfred.services.attachment_extractor import sanitize_attachment_filename
from alfred.services.drive_service import (
    FOLDER_MIME,
    GDOC_MIME,
    GSHEET_MIME,
    GSLIDE_MIME,
    PDF_MIME,
    DriveService,
)
from alfred.services.gmail_mime_helpers import encode_multipart_mime_message
from alfred.services.gmail_service import GmailService

_EXPORTABLE_WORKSPACE_MIMES = frozenset({GDOC_MIME, GSHEET_MIME, GSLIDE_MIME})
_CRLF_CLEAN_RE = re.compile(r"[\r\n]+")


def _assert_clean_header_value(field_name: str, value: str) -> None:
    """Raise ValueError if CR or LF control characters appear in an outbound header value."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"Header injection (CR/LF) is forbidden in '{field_name}'.")


def _coerce_bytes(payload: object) -> bytes:
    """Coerce a Google Drive get_media or export response into immutable raw bytes."""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raise ValueError("Google Drive download did not return binary bytes.")


def _validate_attachment_inputs(
    drive_file_ids: Sequence[str],
    attachment_names: Sequence[str],
    attachment_name_overrides: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Validate --drive-file-id, 1-for-1 --attachment-name, and per-ID name overrides."""
    clean_ids: list[str] = []
    for raw_fid in drive_file_ids:
        _assert_clean_header_value("drive_file_id", raw_fid)
        fid = raw_fid.strip()
        if not fid:
            raise ValueError("Each '--drive-file-id' must be a non-empty Drive identifier.")
        clean_ids.append(fid)

    overrides_map: dict[str, str] = {}
    if attachment_name_overrides:
        for raw_key, raw_val in attachment_name_overrides.items():
            _assert_clean_header_value("attachment_name_overrides.key", raw_key)
            _assert_clean_header_value("attachment_name_overrides.value", raw_val)
            key = raw_key.strip()
            if key and raw_val.strip():
                overrides_map[key] = raw_val

    if not attachment_names:
        return (clean_ids, overrides_map)

    if len(attachment_names) != len(clean_ids):
        raise ValueError(
            "When '--attachment-name' is provided, its count must match '--drive-file-id' 1-for-1."
        )
    for idx, raw_name in enumerate(attachment_names):
        _assert_clean_header_value("attachment_name", raw_name)
        if not raw_name.strip():
            raise ValueError("Each '--attachment-name' must be non-empty.")
        overrides_map[clean_ids[idx]] = raw_name
    return (clean_ids, overrides_map)


class GmailDraftComposerService:
    """Compose standalone or threaded Gmail drafts with in-memory Google Drive attachments."""

    def __init__(
        self,
        settings: AlfredSettings,
        gmail_service: GmailService,
        drive_service: DriveService,
    ) -> None:
        """Initialize the Gmail draft composer service.

        Args:
            settings: Runtime structural settings including identity and security vault IDs.
            gmail_service: Gmail v1 connector providing thread lookup and raw draft client.
            drive_service: Google Drive v3 connector providing vault guard and raw files client.
        """
        self._settings = settings
        self._gmail = gmail_service
        self._drive = drive_service

    def compose_draft(
        self,
        to_addr: str,
        subject: str,
        body_text: str,
        cc_addrs: Sequence[str] = (),
        thread_id: str = "",
        drive_file_ids: Sequence[str] = (),
        attachment_names: Sequence[str] = (),
        from_addr: str = "",
        in_reply_to: str = "",
        references: str = "",
        attachment_name_overrides: Mapping[str, str] | None = None,
    ) -> ComposedGmailDraftResult:
        """Create a Gmail draft (never sent automatically) with optional Drive attachments.

        Args:
            to_addr: Primary recipient email address.
            subject: Draft subject line.
            body_text: Plain-text UTF-8 message body.
            cc_addrs: Optional sequence of Cc recipient email addresses.
            thread_id: Optional Gmail threadId for threaded replies.
            drive_file_ids: Optional sequence of Google Drive file IDs to attach in memory.
            attachment_names: Optional 1-for-1 custom attachment filenames matching drive_file_ids.
            from_addr: Optional explicit From header override (defaults to identity sendAs).
            in_reply_to: Optional explicit RFC 2822 In-Reply-To Message-ID header.
            references: Optional explicit RFC 2822 References header chain.
            attachment_name_overrides: Optional mapping from drive_file_id to custom filename.

        Returns:
            ComposedGmailDraftResult describing the created Gmail draft and attached files.

        Raises:
            PermissionError: When any requested Drive file or parent touches signature_vault.
            ValueError: On blank required fields, CRLF injection, arity mismatch, or invalid MIME.
        """
        clean_to, clean_subj, clean_cc, clean_thread, eff_from = self._validate_headers(
            to_addr, subject, cc_addrs, thread_id, from_addr
        )
        _assert_clean_header_value("in_reply_to", in_reply_to)
        _assert_clean_header_value("references", references)
        clean_ids, overrides_map = _validate_attachment_inputs(
            drive_file_ids, attachment_names, attachment_name_overrides
        )
        for fid in clean_ids:
            self._drive.assert_not_protected(fid)

        payloads, summaries = self._load_drive_attachments(clean_ids, overrides_map)
        eff_irt, eff_refs = self._select_reply_headers(clean_thread, in_reply_to, references)
        raw_b64 = encode_multipart_mime_message(
            clean_to, clean_subj, body_text, cc_addrs=clean_cc,
            in_reply_to=eff_irt, references=eff_refs, from_addr=eff_from, attachments=payloads,
        )
        msg_body: dict[str, Any] = {"raw": raw_b64}
        if clean_thread:
            msg_body["threadId"] = clean_thread
        created = (
            self._gmail.get_raw_client()
            .users().drafts().create(userId="me", body={"message": msg_body}).execute()
        )
        return self._build_result(
            created, clean_to, clean_cc, clean_subj, clean_thread, eff_from, summaries
        )

    def _select_reply_headers(
        self, clean_thread: str, in_reply_to: str, references: str
    ) -> tuple[str, str]:
        """Return explicit reply headers when supplied, else resolve from Gmail thread."""
        clean_irt, clean_refs = in_reply_to.strip(), references.strip()
        if clean_irt or clean_refs:
            return (clean_irt, clean_refs or clean_irt)
        return self._resolve_thread_reply_headers(clean_thread) if clean_thread else ("", "")

    def _validate_headers(
        self,
        to_addr: str,
        subject: str,
        cc_addrs: Sequence[str],
        thread_id: str,
        from_addr: str,
    ) -> tuple[str, str, list[str], str, str]:
        """Validate outbound recipient, subject, Cc, threadId, and sendAs From headers."""
        _assert_clean_header_value("to", to_addr)
        _assert_clean_header_value("subject", subject)
        _assert_clean_header_value("thread_id", thread_id)
        _assert_clean_header_value("from_addr", from_addr)
        _assert_clean_header_value(
            "identity.default_send_as_email", self._settings.identity.default_send_as_email
        )
        _assert_clean_header_value(
            "identity.default_send_as_display_name",
            self._settings.identity.default_send_as_display_name,
        )
        for raw_cc in cc_addrs:
            _assert_clean_header_value("cc", raw_cc)

        clean_to = to_addr.strip()
        clean_subj = subject.strip()
        if not clean_to:
            raise ValueError("Recipient '--to' must be non-empty.")
        if not clean_subj:
            raise ValueError("Draft '--subject' must be non-empty.")
        clean_cc = [addr.strip() for addr in cc_addrs if addr and addr.strip()]
        eff_from = from_addr.strip() or self._settings.identity.format_from_header()
        _assert_clean_header_value("from_header", eff_from)
        return (clean_to, clean_subj, clean_cc, thread_id.strip(), eff_from)

    def _load_drive_attachments(
        self,
        file_ids: list[str],
        overrides_map: dict[str, str],
    ) -> tuple[list[MimeAttachmentPayload], list[DraftAttachmentSummary]]:
        """Download or PDF-export all requested Drive files strictly in memory."""
        if not file_ids:
            return ([], [])
        drive_client = self._drive.get_raw_client()
        protected = set(self._settings.security.protected_signature_drive_ids)
        payloads: list[MimeAttachmentPayload] = []
        summaries: list[DraftAttachmentSummary] = []
        for idx, fid in enumerate(file_ids):
            override_name = overrides_map.get(fid, "")
            payload, summary = self._fetch_single_drive_attachment(
                drive_client, protected, idx, fid, override_name
            )
            payloads.append(payload)
            summaries.append(summary)
        return (payloads, summaries)

    def _fetch_single_drive_attachment(
        self,
        drive_client: Any,
        protected: set[str],
        index: int,
        file_id: str,
        override_name: str,
    ) -> tuple[MimeAttachmentPayload, DraftAttachmentSummary]:
        """Inspect Drive metadata, enforce vault/type guards, and fetch attachment bytes."""
        meta = (
            drive_client.files()
            .get(fileId=file_id, fields="id,name,mimeType,parents,trashed,size")
            .execute()
        )
        if not isinstance(meta, Mapping):
            raise ValueError(f"Drive metadata unavailable for file '{file_id}'.")
        self._assert_live_metadata_unprotected(file_id, meta, protected)
        if bool(meta.get("trashed", False)):
            raise ValueError(f"Drive file '{file_id}' is trashed and cannot be attached.")

        raw_mime = str(meta.get("mimeType") or "").strip()
        norm_mime = raw_mime.lower().split(";", 1)[0].strip()
        if norm_mime == FOLDER_MIME:
            raise ValueError(f"Drive item '{file_id}' is a folder and cannot be attached.")

        raw_drive_name = str(meta.get("name") or "")
        if norm_mime in _EXPORTABLE_WORKSPACE_MIMES:
            exported = (
                drive_client.files().export(fileId=file_id, mimeType=PDF_MIME).execute()
            )
            data = _coerce_bytes(exported)
            eff_mime = PDF_MIME
            final_name = self._resolve_exported_pdf_name(index, raw_drive_name, override_name)
        elif norm_mime.startswith("application/vnd.google-apps."):
            raise ValueError(
                f"Unsupported Google Workspace MIME type '{raw_mime}' for '{file_id}'."
            )
        else:
            downloaded = drive_client.files().get_media(fileId=file_id).execute()
            data = _coerce_bytes(downloaded)
            eff_mime = norm_mime or "application/octet-stream"
            final_name = sanitize_attachment_filename(
                override_name or raw_drive_name, index=index, mime_type=eff_mime
            )

        payload = MimeAttachmentPayload(
            filename=final_name, mime_type=eff_mime, data=data, drive_file_id=file_id
        )
        summary = DraftAttachmentSummary(
            drive_file_id=file_id,
            filename=final_name,
            mime_type=eff_mime,
            size_bytes=len(data),
        )
        return (payload, summary)

    def _assert_live_metadata_unprotected(
        self,
        file_id: str,
        meta: Mapping[str, Any],
        protected: set[str],
    ) -> None:
        """Verify live Drive metadata ID and parents do not touch protected signature vault IDs."""
        resolved_id = str(meta.get("id") or file_id).strip()
        if file_id in protected or resolved_id in protected:
            raise PermissionError(
                f"Access denied: Drive file '{file_id}' is protected by signature_vault policy."
            )
        parents = meta.get("parents")
        if not isinstance(parents, list):
            return
        for raw_parent in parents:
            parent_id = str(raw_parent).strip()
            if not parent_id:
                continue
            if parent_id in protected:
                raise PermissionError(
                    f"Access denied: Drive file '{file_id}' has protected parent '{parent_id}'."
                )
            self._drive.assert_not_protected(parent_id)

    def _resolve_exported_pdf_name(
        self,
        index: int,
        raw_drive_name: str,
        override_name: str,
    ) -> str:
        """Resolve sanitized filename for a PDF-exported Google Workspace document."""
        if override_name:
            return sanitize_attachment_filename(override_name, index=index, mime_type=PDF_MIME)
        base_name = sanitize_attachment_filename(raw_drive_name, index=index, mime_type=PDF_MIME)
        if not base_name.lower().endswith(".pdf"):
            return f"{base_name}.pdf"
        return base_name

    def _resolve_thread_reply_headers(self, thread_id: str) -> tuple[str, str]:
        """Fetch latest Message-ID and References chain for a thread on a best-effort basis."""
        try:
            messages = self._gmail.get_thread_messages(thread_id)
        except Exception:
            return ("", "")
        for msg in reversed(messages):
            hdrs = {str(k).lower(): str(v) for k, v in msg.headers.items()}
            raw_mid = _CRLF_CLEAN_RE.sub(" ", hdrs.get("message-id", "")).strip()
            if not raw_mid:
                continue
            raw_refs = _CRLF_CLEAN_RE.sub(" ", hdrs.get("references", "")).strip()
            if raw_refs:
                refs = f"{raw_refs} {raw_mid}".strip() if raw_mid not in raw_refs else raw_refs
            else:
                refs = raw_mid
            return (raw_mid, refs)
        return ("", "")

    def _build_result(
        self,
        created: object,
        clean_to: str,
        clean_cc: list[str],
        clean_subj: str,
        clean_thread: str,
        eff_from: str,
        summaries: list[DraftAttachmentSummary],
    ) -> ComposedGmailDraftResult:
        """Construct ComposedGmailDraftResult from the Gmail drafts.create API response."""
        created_map = created if isinstance(created, Mapping) else {}
        draft_id = str(created_map.get("id") or "")
        msg_raw = created_map.get("message")
        msg_map = msg_raw if isinstance(msg_raw, Mapping) else {}
        message_id = str(msg_map.get("id") or "")
        resolved_thread = clean_thread or str(msg_map.get("threadId") or "")
        return ComposedGmailDraftResult(
            draft_id=draft_id,
            message_id=message_id,
            thread_id=resolved_thread,
            to=clean_to,
            cc=clean_cc,
            subject=clean_subj,
            from_header=eff_from,
            attachments=summaries,
        )
