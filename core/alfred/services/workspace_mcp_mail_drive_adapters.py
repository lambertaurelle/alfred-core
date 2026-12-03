"""Typed Gmail and Google Drive adapters for official Google Workspace MCP v1 tools."""

from __future__ import annotations

import base64
from email.utils import parseaddr
from typing import Any

from alfred.domain.drive_watcher_models import DriveGovernanceActionType, DriveMutationResult
from alfred.domain.models import EmailMessage
from alfred.services.drive_extract_helpers import FOLDER_MIME, escape_drive_query_literal
from alfred.services.gmail_mime_helpers import html_to_plain_text, parse_raw_gmail_message


def _reject_crlf(value: str, field_name: str) -> str:
    """Reject CR/LF header injection characters in Workspace MCP string fields."""
    if "\r" in value or "\n" in value:
        raise ValueError(f"Invalid {field_name}: CR/LF characters are forbidden.")
    return value


def _extract_clean_mcp_email(raw_addr: str) -> str:
    """Extract and validate a clean email address before sending Workspace MCP calls."""
    _reject_crlf(raw_addr, "recipient")
    _, addr = parseaddr(raw_addr.strip())
    cleaned = addr.strip()
    if not cleaned or "@" not in cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Invalid email recipient address: {raw_addr!r}")
    local, _, domain = cleaned.partition("@")
    if not local or not domain:
        raise ValueError(f"Invalid email recipient address: {raw_addr!r}")
    return cleaned


def _format_recipients(raw_val: Any) -> str:
    """Normalize flat recipient strings or recipient lists into a comma-separated header."""
    if isinstance(raw_val, str):
        return raw_val
    if isinstance(raw_val, list):
        items: list[str] = []
        for entry in raw_val:
            if isinstance(entry, dict):
                addr = str(entry.get("email") or entry.get("address") or "").strip()
                if addr:
                    items.append(addr)
            elif str(entry).strip():
                items.append(str(entry).strip())
        return ", ".join(items)
    return ""


def normalize_mcp_email_message(raw: dict[str, Any]) -> EmailMessage:
    """Normalize either a Gmail MIME payload dict or a flat gmailmcp dict into EmailMessage.

    Args:
        raw: Raw message dictionary returned by gmailmcp tools.

    Returns:
        Normalized EmailMessage domain model.
    """
    if isinstance(raw.get("payload"), dict):
        base = parse_raw_gmail_message(raw)
        if base.sender or base.body_text or base.raw_html or base.subject:
            return base
    raw_html = str(raw.get("htmlBody") or raw.get("bodyHtml") or "")
    plain = str(raw.get("plaintextBody") or raw.get("bodyText") or raw.get("textBody") or "")
    if not plain and raw_html:
        plain = html_to_plain_text(raw_html)
    raw_headers = raw.get("headers")
    headers = (
        {str(k).lower(): str(v) for k, v in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    raw_labels = raw.get("labelIds") if "labelIds" in raw else raw.get("labels", [])
    labels = [str(lbl) for lbl in (raw_labels if isinstance(raw_labels, list) else [])]
    recipient = _format_recipients(
        raw.get("toRecipients") if "toRecipients" in raw else raw.get("to", "")
    )
    return EmailMessage(
        message_id=str(raw.get("id") or raw.get("messageId") or ""),
        thread_id=str(raw.get("threadId") or ""),
        sender=str(raw.get("sender") or raw.get("from") or headers.get("from", "")),
        recipient=recipient or str(raw.get("recipient") or headers.get("to", "")),
        subject=str(raw.get("subject") or headers.get("subject", "")),
        snippet=str(raw.get("snippet") or ""),
        body_text=plain,
        raw_html=raw_html,
        headers=headers,
        label_ids=labels,
    )


def search_threads(client: Any, query: str, max_results: int = 10) -> list[EmailMessage]:
    """Search Gmail threads via gmailmcp search_threads + get_thread and normalize messages.

    Args:
        client: WorkspaceMcpClient instance.
        query: Gmail search query string.
        max_results: Maximum number of messages/threads to retrieve.

    Returns:
        List of normalized EmailMessage items.
    """
    limit = max(1, int(max_results))
    page_size = min(limit, 50)
    resp = client.call_tool("gmail", "search_threads", {"query": query, "pageSize": page_size})
    threads = resp.get("threads", []) if isinstance(resp, dict) else []
    results: list[EmailMessage] = []
    for stub in threads:
        if len(results) >= limit or not isinstance(stub, dict):
            break
        if isinstance(stub.get("messages"), list):
            for msg in stub["messages"]:
                if isinstance(msg, dict):
                    results.append(normalize_mcp_email_message(msg))
        else:
            tid = str(stub.get("id") or "")
            if tid:
                results.extend(get_thread(client, tid))
    return results[:limit]


def get_thread(client: Any, thread_id: str) -> list[EmailMessage]:
    """Fetch all messages in a Gmail thread via gmailmcp get_thread.

    Args:
        client: WorkspaceMcpClient instance.
        thread_id: Target Gmail thread identifier.

    Returns:
        Chronological list of normalized EmailMessage instances.
    """
    resp = client.call_tool("gmail", "get_thread", {"threadId": thread_id})
    msgs = resp.get("messages", []) if isinstance(resp, dict) else []
    return [normalize_mcp_email_message(m) for m in msgs if isinstance(m, dict)]


def get_message(client: Any, message_id: str) -> EmailMessage | None:
    """Fetch a single Gmail message with FULL_CONTENT format via gmailmcp get_message.

    Args:
        client: WorkspaceMcpClient instance.
        message_id: Target Gmail message identifier.

    Returns:
        Normalized EmailMessage or None when payload is empty.
    """
    resp = client.call_tool(
        "gmail", "get_message", {"messageId": message_id, "messageFormat": "FULL_CONTENT"}
    )
    if not isinstance(resp, dict) or not resp:
        return None
    if not any(k in resp for k in ("id", "messageId", "payload", "sender", "subject")):
        return None
    return normalize_mcp_email_message(resp)


def create_draft(
    client: Any,
    thread_id: str,
    to_addr: str,
    subject: str,
    body_text: str,
    reply_to_message_id: str = "",
) -> str:
    """Create a Gmail draft reply via gmailmcp create_draft.

    Args:
        client: WorkspaceMcpClient instance.
        thread_id: Target Gmail thread identifier (retained for signature compatibility).
        to_addr: Primary recipient email address.
        subject: Draft subject line.
        body_text: Plain-text draft body.
        reply_to_message_id: Optional Gmail message ID being replied to (replyToMessageId).

    Returns:
        Created Gmail draft identifier.
    """
    _ = thread_id
    clean_to = _extract_clean_mcp_email(to_addr)
    _reject_crlf(subject, "subject")
    clean_reply_to = _reject_crlf(reply_to_message_id, "reply_to_message_id").strip()
    args: dict[str, Any] = {"to": [clean_to], "subject": subject, "body": body_text}
    if clean_reply_to:
        args["replyToMessageId"] = clean_reply_to
    resp = client.call_tool("gmail", "create_draft", args)
    return str(resp["id"])


def update_draft(
    client: Any,
    draft_id: str,
    thread_id: str,
    to_addr: str,
    subject: str,
    body_text: str,
) -> str:
    """Update an existing Gmail draft via gmailmcp update_draft.

    Args:
        client: WorkspaceMcpClient instance.
        draft_id: Existing Gmail draft identifier.
        thread_id: Associated Gmail thread identifier (retained for signature compatibility).
        to_addr: Recipient email address.
        subject: Updated subject line.
        body_text: Revised plain-text body.

    Returns:
        Updated Gmail draft identifier.
    """
    _ = thread_id
    clean_to = _extract_clean_mcp_email(to_addr)
    _reject_crlf(subject, "subject")
    args: dict[str, Any] = {
        "draftId": draft_id,
        "to": [clean_to],
        "subject": subject,
        "body": body_text,
    }
    resp = client.call_tool("gmail", "update_draft", args)
    return str(resp.get("id") or draft_id)


def send_message(
    client: Any,
    to_addr: str,
    subject: str,
    body_text: str,
    *,
    thread_id: str = "",
) -> str:
    """Send an email directly via gmailmcp send_message.

    Args:
        client: WorkspaceMcpClient instance.
        to_addr: Recipient email address.
        subject: Email subject line.
        body_text: Plain-text email body.
        thread_id: Optional Gmail threadId to continue.

    Returns:
        Sent Gmail message identifier.
    """
    args: dict[str, Any] = {"to": [to_addr], "subject": subject, "body": body_text}
    if thread_id:
        args["threadId"] = thread_id
    resp = client.call_tool("gmail", "send_message", args)
    return str(resp["id"])


def unlabel_thread(client: Any, thread_id: str, label_ids: list[str]) -> None:
    """Remove Gmail labels from an entire thread via gmailmcp unlabel_thread.

    Args:
        client: WorkspaceMcpClient instance.
        thread_id: Target Gmail thread identifier.
        label_ids: Label names to remove (e.g. ['INBOX', 'UNREAD']).
    """
    client.call_tool(
        "gmail", "unlabel_thread", {"threadId": thread_id, "labelIds": list(label_ids)}
    )


def update_message_labels(
    client: Any,
    message_id: str,
    *,
    add_label_ids: list[str] | None = None,
    remove_label_ids: list[str] | None = None,
) -> None:
    """Add or remove labels on a single Gmail message via gmailmcp update_message_labels.

    Args:
        client: WorkspaceMcpClient instance.
        message_id: Target Gmail message identifier.
        add_label_ids: Optional label names to apply.
        remove_label_ids: Optional label names to remove.
    """
    args: dict[str, Any] = {"messageId": message_id}
    if add_label_ids:
        args["addLabelIds"] = list(add_label_ids)
    if remove_label_ids:
        args["removeLabelIds"] = list(remove_label_ids)
    client.call_tool("gmail", "update_message_labels", args)


def read_file_content(client: Any, file_id: str) -> str:
    """Read textual file content from Google Drive via drivemcp read_file_content.

    Args:
        client: WorkspaceMcpClient instance.
        file_id: Google Drive file identifier.

    Returns:
        UTF-8 text content string.
    """
    resp = client.call_tool("drive", "read_file_content", {"fileId": file_id})
    raw = resp.get("fileContent") if "fileContent" in resp else resp.get("content", "")
    return str(raw if raw is not None else "")


def download_file_content(client: Any, file_id: str) -> bytes:
    """Download binary Drive file bytes via drivemcp download_file_content.

    Args:
        client: WorkspaceMcpClient instance.
        file_id: Google Drive file identifier.

    Returns:
        Decoded raw file bytes.
    """
    resp = client.call_tool("drive", "download_file_content", {"fileId": file_id})
    raw = resp.get("content") if "content" in resp else resp.get("fileContent", "")
    if isinstance(raw, bytes):
        return raw
    return base64.b64decode(str(raw))


def _to_drive_mutation_result(
    action: DriveGovernanceActionType,
    resp: dict[str, Any],
    fallback_id: str = "",
    fallback_parent: str = "",
) -> DriveMutationResult:
    """Normalize a drivemcp file response dictionary into DriveMutationResult."""
    parents = resp.get("parents")
    parent_id = str(
        resp.get("parentId")
        or (parents[0] if isinstance(parents, list) and parents else fallback_parent)
        or ""
    )
    mtime = str(resp.get("modifiedTime") or "")
    fp = f"{resp.get('headRevisionId', '')}:{resp.get('md5Checksum', '')}:{mtime}"
    return DriveMutationResult(
        action=action,
        file_id=str(resp.get("id") or fallback_id),
        name=str(resp.get("title") or resp.get("name") or ""),
        mime_type=str(resp.get("mimeType") or resp.get("contentMimeType") or ""),
        parent_id=parent_id,
        version_fingerprint=fp,
    )


def backup_markdown_to_drive(
    client: Any,
    file_name: str,
    content: str,
    *,
    referentiel_folder_name: str = "_ALFRED_REFERENTIEL_",
    referentiel_folder_id: str = "",
) -> str:
    """Back up a reference Markdown file to _ALFRED_REFERENTIEL_ via drivemcp.

    Args:
        client: WorkspaceMcpClient instance.
        file_name: Reference .md file name.
        content: Full Markdown string including YAML frontmatter.
        referentiel_folder_name: Backup folder name on Drive.
        referentiel_folder_id: Optional known folder ID avoiding search.

    Returns:
        Google Drive file identifier of the created or updated backup.
    """
    folder_id = referentiel_folder_id
    if not folder_id:
        esc_dir = escape_drive_query_literal(referentiel_folder_name)
        q_dir = f"mimeType = '{FOLDER_MIME}' and name = '{esc_dir}' and trashed = false"
        dir_hits = client.call_tool("drive", "search_files", {"query": q_dir}).get("files", [])
        folder_id = (
            str(dir_hits[0]["id"])
            if dir_hits
            else create_drive_folder(client, referentiel_folder_name).file_id
        )
    esc_f, esc_n = escape_drive_query_literal(folder_id), escape_drive_query_literal(file_name)
    q_file = f"'{esc_f}' in parents and name = '{esc_n}' and trashed = false"
    existing = client.call_tool("drive", "search_files", {"query": q_file}).get("files", [])
    if existing:
        target_id = str(existing[0]["id"])
        client.call_tool(
            "drive",
            "upload_file_revision",
            {"fileId": target_id, "textContent": content, "contentMimeType": "text/markdown"},
        )
        return target_id
    created = client.call_tool(
        "drive",
        "create_file",
        {
            "title": file_name,
            "parentId": folder_id,
            "contentMimeType": "text/markdown",
            "content": content,
        },
    )
    return str(created["id"])


def move_drive_file(client: Any, file_id: str, target_parent_id: str) -> DriveMutationResult:
    """Move a Google Drive item to target_parent_id via drivemcp update_file.

    Args:
        client: WorkspaceMcpClient instance.
        file_id: Google Drive item identifier.
        target_parent_id: Destination Google Drive folder identifier.

    Returns:
        Normalized DriveMutationResult record.
    """
    resp = client.call_tool(
        "drive", "update_file", {"fileId": file_id, "parentId": target_parent_id}
    )
    return _to_drive_mutation_result(
        DriveGovernanceActionType.MOVE, resp, fallback_id=file_id, fallback_parent=target_parent_id
    )


def rename_drive_file(client: Any, file_id: str, new_name: str) -> DriveMutationResult:
    """Rename a Google Drive item via drivemcp update_file.

    Args:
        client: WorkspaceMcpClient instance.
        file_id: Google Drive item identifier.
        new_name: New UTF-8 file or folder name.

    Returns:
        Normalized DriveMutationResult record.
    """
    resp = client.call_tool("drive", "update_file", {"fileId": file_id, "title": new_name})
    return _to_drive_mutation_result(DriveGovernanceActionType.RENAME, resp, fallback_id=file_id)


def create_drive_folder(client: Any, name: str, parent_id: str = "") -> DriveMutationResult:
    """Create a Google Drive folder via drivemcp create_file.

    Args:
        client: WorkspaceMcpClient instance.
        name: New folder name.
        parent_id: Optional destination parent folder identifier.

    Returns:
        Normalized DriveMutationResult record.
    """
    args: dict[str, Any] = {"title": name, "contentMimeType": FOLDER_MIME}
    if parent_id:
        args["parentId"] = parent_id
    resp = client.call_tool("drive", "create_file", args)
    return _to_drive_mutation_result(
        DriveGovernanceActionType.CREATE_FOLDER, resp, fallback_parent=parent_id
    )
