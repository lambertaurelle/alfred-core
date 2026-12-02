"""Pure MIME parsing, base64url decoding, and RFC 2822 encoding helpers for Gmail."""

from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from email.message import EmailMessage as MimeEmailMessage
from typing import Any

from alfred.domain.attachment_models import MimeAttachmentPayload
from alfred.domain.models import EmailMessage
from alfred.services.attachment_extractor import (
    collect_message_mime_summary,
    sanitize_attachment_filename,
)
from alfred.services.email_security_service import extract_visible_html_text

STRICT_IGNORED_GMAIL_LABELS = frozenset({"DRAFT", "SPAM", "TRASH"})
_MIME_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*$")


def _assert_no_crlf(field_name: str, value: str) -> None:
    """Raise ValueError when CR or LF control characters appear in a MIME header input."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"Header injection (CR/LF) is forbidden in '{field_name}'.")


def _split_mime_type(raw_mime: str) -> tuple[str, str]:
    """Split a MIME content type into validated (maintype, subtype) or octet-stream fallback."""
    base = raw_mime.strip().lower().split(";", 1)[0].strip()
    if base.count("/") == 1:
        maintype, subtype = base.split("/", 1)
        if _MIME_TOKEN_RE.fullmatch(maintype) and _MIME_TOKEN_RE.fullmatch(subtype):
            return (maintype, subtype)
    return ("application", "octet-stream")


def is_http_404(exc: BaseException) -> bool:
    """Return True when an exception represents a Google API HTTP 404 response.

    Args:
        exc: Raised exception object from googleapiclient or HTTP double.

    Returns:
        Boolean indicating whether the response status is 404.
    """
    resp = getattr(exc, "resp", None)
    return getattr(resp, "status", None) == 404 or getattr(exc, "status_code", None) == 404


def is_incoming_candidate(labels: set[str], added_in_inbox: bool = False) -> bool:
    """Return True for incoming mail, keeping self-sent (SENT+INBOX) and dropping pure SENT.

    Args:
        labels: Set of uppercase Gmail label IDs on the message.
        added_in_inbox: Whether history.list reported the message inside INBOX.

    Returns:
        True when the message should be evaluated for triage.
    """
    if not STRICT_IGNORED_GMAIL_LABELS.isdisjoint(labels):
        return False
    return not ("SENT" in labels and "INBOX" not in labels and not added_in_inbox)


def decode_base64url(data: str) -> str:
    """Decode an unpadded URL-safe base64 string into UTF-8 text.

    Args:
        data: Unpadded or padded URL-safe base64 string.

    Returns:
        Decoded UTF-8 string.
    """
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def html_to_plain_text(raw_html: str) -> str:
    """Convert an HTML email body into clean readable plain text excluding hidden CSS nodes.

    Args:
        raw_html: Raw HTML string.

    Returns:
        Normalized plain-text body with hidden blocks stripped.
    """
    unescaped = extract_visible_html_text(raw_html)
    lines = [" ".join(line.split()) for line in unescaped.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def find_mime_part_data(payload: dict[str, Any], target_mime: str) -> str:
    """Recursively find base64url body data for target_mime in a Gmail MIME tree.

    Args:
        payload: Gmail MIME payload dictionary.
        target_mime: Target lowercase MIME content type (e.g. 'text/plain').

    Returns:
        Base64url encoded part data string, or empty string when absent.
    """
    mime_type = str(payload.get("mimeType", "")).lower()
    body = payload.get("body")
    body_data = body.get("data") if isinstance(body, dict) else None
    if mime_type == target_mime and body_data:
        return str(body_data)
    parts = payload.get("parts")
    for part in parts if isinstance(parts, list) else []:
        if isinstance(part, dict):
            found = find_mime_part_data(part, target_mime)
            if found:
                return found
    return ""


def parse_raw_gmail_message(raw: dict[str, Any]) -> EmailMessage:
    """Normalize a raw Gmail REST API message dictionary into an EmailMessage.

    Args:
        raw: Gmail REST API message JSON resource.

    Returns:
        Normalized EmailMessage domain model.
    """
    payload = raw.get("payload")
    payload_dict = payload if isinstance(payload, dict) else {}
    raw_headers = payload_dict.get("headers")
    headers = {
        str(h.get("name", "")).lower(): str(h.get("value", ""))
        for h in (raw_headers if isinstance(raw_headers, list) else [])
        if isinstance(h, dict)
    }
    html_b64 = find_mime_part_data(payload_dict, "text/html")
    raw_html = decode_base64url(html_b64) if html_b64 else ""
    plain_b64 = find_mime_part_data(payload_dict, "text/plain")
    fallback_txt = html_to_plain_text(raw_html) if raw_html else ""
    body_text = decode_base64url(plain_b64) if plain_b64 else fallback_txt
    mimes, filenames = collect_message_mime_summary(payload_dict)
    raw_labels = raw.get("labelIds")
    labels = [str(lbl) for lbl in (raw_labels if isinstance(raw_labels, list) else [])]
    return EmailMessage(
        message_id=str(raw.get("id") or raw.get("messageId") or ""),
        thread_id=str(raw.get("threadId") or ""),
        sender=headers.get("from", ""),
        recipient=headers.get("to", ""),
        subject=headers.get("subject", ""),
        snippet=str(raw.get("snippet", "")),
        body_text=body_text,
        raw_html=raw_html,
        headers=headers,
        label_ids=labels,
        mime_types=mimes,
        attachment_filenames=filenames,
    )


def encode_mime_message(
    to_addr: str,
    subject: str,
    body_text: str,
    *,
    in_reply_to: str = "",
    references: str = "",
    from_addr: str = "",
) -> str:
    """Encode an RFC 2822 UTF-8 email message into URL-safe base64.

    Args:
        to_addr: Recipient email address.
        subject: Message subject line.
        body_text: Plain-text email body.
        in_reply_to: Optional RFC 2822 Message-ID of the parent email.
        references: Optional RFC 2822 References header chain.
        from_addr: Optional formatted From header address.

    Returns:
        URL-safe base64 encoded RFC 2822 message string.
    """
    return encode_multipart_mime_message(
        to_addr,
        subject,
        body_text,
        in_reply_to=in_reply_to,
        references=references,
        from_addr=from_addr,
    )


def encode_multipart_mime_message(
    to_addr: str,
    subject: str,
    body_text: str,
    *,
    cc_addrs: Sequence[str] = (),
    in_reply_to: str = "",
    references: str = "",
    from_addr: str = "",
    attachments: Sequence[MimeAttachmentPayload] = (),
) -> str:
    """Encode an RFC 2822 UTF-8 plain-text or multipart message into URL-safe base64.

    Args:
        to_addr: Primary recipient email address.
        subject: Message subject line.
        body_text: Plain-text UTF-8 email body.
        cc_addrs: Optional sequence of Cc recipient email addresses.
        in_reply_to: Optional RFC 2822 Message-ID of the parent email.
        references: Optional RFC 2822 References header chain.
        from_addr: Optional formatted From header address.
        attachments: Optional sequence of MimeAttachmentPayload binary parts.

    Returns:
        URL-safe base64 encoded RFC 2822 message string.

    Raises:
        ValueError: When CR or LF header-injection characters appear in any header or filename.
    """
    _assert_no_crlf("from_addr", from_addr)
    _assert_no_crlf("to_addr", to_addr)
    _assert_no_crlf("subject", subject)
    _assert_no_crlf("in_reply_to", in_reply_to)
    _assert_no_crlf("references", references)
    for raw_cc in cc_addrs:
        _assert_no_crlf("cc_addrs", raw_cc)

    mime = MimeEmailMessage()
    if from_addr:
        mime["From"] = from_addr
    mime["To"] = to_addr
    clean_cc = [addr.strip() for addr in cc_addrs if addr and addr.strip()]
    if clean_cc:
        mime["Cc"] = ", ".join(clean_cc)
    mime["Subject"] = subject
    if in_reply_to:
        mime["In-Reply-To"] = in_reply_to
        mime["References"] = references or in_reply_to
    elif references:
        mime["References"] = references
    mime.set_content(body_text)

    for idx, att in enumerate(attachments):
        _assert_no_crlf("attachment.filename", att.filename)
        _assert_no_crlf("attachment.mime_type", att.mime_type)
        maintype, subtype = _split_mime_type(att.mime_type)
        safe_name = sanitize_attachment_filename(
            att.filename, index=idx, mime_type=f"{maintype}/{subtype}"
        )
        mime.add_attachment(
            att.data,
            maintype=maintype,
            subtype=subtype,
            filename=safe_name,
        )
    return base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")


def extract_send_as_identities(client: Any) -> list[dict[str, Any]]:
    """Discover primary mailbox address and verified sendAs aliases via Gmail REST API.

    Args:
        client: Gmail v1 API discovery resource.

    Returns:
        Sorted list of identity metadata dictionaries.
    """
    identities: dict[str, dict[str, Any]] = {}
    try:
        profile = client.users().getProfile(userId="me").execute()
        raw_addr = profile.get("emailAddress", "") if isinstance(profile, dict) else ""
        primary = str(raw_addr).strip().lower()
        if "@" in primary:
            identities[primary] = {
                "email": primary, "display_name": "", "is_primary": True,
                "is_default": True, "verification_status": "accepted",
            }
    except Exception:
        pass
    try:
        resp = client.users().settings().sendAs().list(userId="me").execute()
        for entry in (resp.get("sendAs", []) if isinstance(resp, dict) else []):
            if not isinstance(entry, dict):
                continue
            addr = str(entry.get("sendAsEmail", "")).strip().lower()
            if "@" not in addr:
                continue
            identities[addr] = {
                "email": addr,
                "display_name": str(entry.get("displayName", "")).strip(),
                "is_primary": bool(entry.get("isPrimary", False)),
                "is_default": bool(entry.get("isDefault", False)),
                "verification_status": str(entry.get("verificationStatus", "accepted")),
            }
    except Exception:
        pass
    return sorted(identities.values(), key=lambda item: (not item["is_primary"], item["email"]))


def rewrite_draft_from_header(client: Any, draft_id: str, eff_from: str) -> None:
    """Update draft MIME From header when identity.default_send_as_email is configured.

    Args:
        client: Gmail v1 API discovery resource.
        draft_id: Target Gmail draft identifier.
        eff_from: Formatted RFC 2822 From header string.
    """
    import email
    import email.policy

    _assert_no_crlf("from_addr", eff_from)
    try:
        draft_obj = client.users().drafts().get(userId="me", id=draft_id, format="raw").execute()
    except Exception:
        return
    msg_obj = draft_obj.get("message") if isinstance(draft_obj, dict) else None
    if not isinstance(msg_obj, dict):
        return
    raw_b64 = msg_obj.get("raw")
    new_raw = ""
    if isinstance(raw_b64, str) and raw_b64:
        padded = raw_b64 + "=" * (-len(raw_b64) % 4)
        parsed = email.message_from_bytes(
            base64.urlsafe_b64decode(padded), policy=email.policy.default
        )
        if "From" in parsed:
            parsed.replace_header("From", eff_from)
        else:
            parsed["From"] = eff_from
        new_raw = base64.urlsafe_b64encode(parsed.as_bytes()).decode("ascii")
    elif isinstance(msg_obj.get("payload"), dict):
        pm = parse_raw_gmail_message(msg_obj)
        cc_val = pm.headers.get("cc", "").strip()
        new_raw = encode_multipart_mime_message(
            pm.recipient,
            pm.subject,
            pm.body_text,
            cc_addrs=[cc_val] if cc_val else (),
            in_reply_to=pm.headers.get("in-reply-to", "").strip(),
            references=pm.headers.get("references", "").strip(),
            from_addr=eff_from,
        )
    if new_raw:
        upd_msg: dict[str, Any] = {"raw": new_raw}
        if msg_obj.get("threadId"):
            upd_msg["threadId"] = str(msg_obj["threadId"])
        body = {"id": draft_id, "message": upd_msg}
        client.users().drafts().update(userId="me", id=draft_id, body=body).execute()

