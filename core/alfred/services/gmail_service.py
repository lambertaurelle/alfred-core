"""Gmail API v1 + Workspace MCP connector for history polling, drafts, and labels."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from alfred.domain.models import AlfredPaths, AlfredSettings, EmailMessage
from alfred.services import workspace_mcp_adapters as mcp_adapters
from alfred.services.gmail_mime_helpers import (
    STRICT_IGNORED_GMAIL_LABELS,
    decode_base64url,
    encode_mime_message,
    extract_send_as_identities,
    html_to_plain_text,
    is_http_404,
    is_incoming_candidate,
    parse_raw_gmail_message,
    rewrite_draft_from_header,
)
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError

IGNORED_GMAIL_LABELS = STRICT_IGNORED_GMAIL_LABELS
_T = TypeVar("_T")


class GmailHistoryExpiredError(RuntimeError):
    """Raised when Gmail API returns HTTP 404 for an expired startHistoryId."""


def _is_http_404(exc: BaseException) -> bool:
    """Delegate HTTP 404 detection to gmail_mime_helpers."""
    return is_http_404(exc)


def _is_incoming_candidate(labels: set[str], added_in_inbox: bool = False) -> bool:
    """Delegate incoming candidate label filtering to gmail_mime_helpers."""
    return is_incoming_candidate(labels, added_in_inbox=added_in_inbox)


def _decode_base64url(data: str) -> str:
    """Delegate base64url decoding to gmail_mime_helpers."""
    return decode_base64url(data)


def _html_to_plain_text(raw_html: str) -> str:
    """Delegate HTML-to-text conversion to gmail_mime_helpers."""
    return html_to_plain_text(raw_html)


class GmailService:
    """Google Gmail v1 adapter handling historyId deltas, drafts, and message starring."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        gmail_client: Any | None = None,
        oauth_service: GoogleOAuthService | None = None,
        mcp_client: WorkspaceMcpClient | None = None,
    ) -> None:
        """Initialize the Gmail API service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Runtime structural settings.
            gmail_client: Optional injected Gmail v1 client.
            oauth_service: Optional shared GoogleOAuthService instance.
            mcp_client: Optional WorkspaceMcpClient for official gmailmcp routing.
        """
        self._paths = paths
        self._settings = settings
        self._gmail_client = gmail_client
        self._oauth = oauth_service or GoogleOAuthService(paths, settings)
        self._mcp_client = mcp_client
        self._cached_addresses: frozenset[str] | None = None

    def _mcp_active(self) -> bool:
        """Return True when Workspace MCP routing is active on this connector."""
        return self._mcp_client is not None and self._mcp_client.is_enabled()

    def _call_with_mcp(
        self,
        mcp_fn: Callable[[WorkspaceMcpClient], _T],
        rest_fn: Callable[[], _T],
    ) -> _T:
        """Execute via gmailmcp when enabled, falling back to REST only if configured."""
        if self._mcp_client is not None and self._mcp_client.is_enabled():
            try:
                return mcp_fn(self._mcp_client)
            except WorkspaceMcpTransportError:
                if not self._mcp_client.fallback_to_rest_on_error:
                    raise
        return rest_fn()

    def get_current_history_id(self) -> str:
        """Fetch the current mailbox historyId without touching past messages."""
        profile = self._require_client().users().getProfile(userId="me").execute()
        return str(profile["historyId"])

    def list_send_as_identities(self) -> list[dict[str, Any]]:
        """Discover primary mailbox address and verified sendAs aliases via Gmail API."""
        return extract_send_as_identities(self._require_client())

    def get_authenticated_addresses(self) -> frozenset[str]:
        """Return cached lowercase primary and sendAs alias addresses for the mailbox owner."""
        if self._cached_addresses is None:
            self._cached_addresses = frozenset(
                str(item["email"]) for item in self.list_send_as_identities()
            )
        return self._cached_addresses

    def list_new_messages_since(self, start_history_id: str) -> tuple[list[EmailMessage], str]:
        """List newly added incoming messages across all history pages since start_history_id.

        Args:
            start_history_id: Bookmark Gmail historyId from previous poll.
        """
        client = self._require_client()
        candidates, latest_history_id = self._collect_added_message_ids(client, start_history_id)
        messages: list[EmailMessage] = []
        for msg_id, added_in_inbox in candidates:
            fetched = self._fetch_message_or_none(client, msg_id)
            if fetched is not None and is_incoming_candidate(
                set(fetched.label_ids), added_in_inbox=added_in_inbox
            ):
                messages.append(fetched)
        return messages, latest_history_id

    def search_messages(self, query: str, max_results: int = 10) -> list[EmailMessage]:
        """Search Gmail messages read-only using standard Gmail query syntax.

        Args:
            query: Gmail search query string (e.g. 'from:user@example.com').
            max_results: Maximum number of messages to retrieve.
        """
        q_max = max(1, int(max_results))

        def _rest() -> list[EmailMessage]:
            """Search Gmail messages via REST API."""
            client = self._require_client()
            resp = client.users().messages().list(userId="me", q=query, maxResults=q_max).execute()
            results: list[EmailMessage] = []
            for stub in resp.get("messages", []):
                msg_id = str(stub.get("id", ""))
                if msg_id and (fetched := self._fetch_message_or_none(client, msg_id)) is not None:
                    results.append(fetched)
            return results

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.search_threads(mcp, query, max_results=q_max),
            _rest,
        )

    def get_message(self, message_id: str) -> EmailMessage | None:
        """Fetch a single Gmail message by ID read-only, or None when unavailable.

        Args:
            message_id: Target Gmail message identifier.
        """
        if self._mcp_client is not None and self._mcp_client.is_enabled():
            try:
                return mcp_adapters.get_message(self._mcp_client, message_id)
            except WorkspaceMcpTransportError:
                if not self._mcp_client.fallback_to_rest_on_error:
                    raise
        try:
            client = self._require_client()
        except Exception:
            return None
        return self._fetch_message_or_none(client, message_id)

    def get_thread_messages(self, thread_id: str) -> list[EmailMessage]:
        """Fetch all messages in a Gmail thread read-only in chronological order.

        Args:
            thread_id: Target Gmail thread identifier.
        """

        def _rest() -> list[EmailMessage]:
            """Fetch Gmail thread messages via REST API."""
            req = self._require_client().users().threads().get(
                userId="me", id=thread_id, format="full"
            )
            return [parse_raw_gmail_message(raw_m) for raw_m in req.execute().get("messages", [])]

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.get_thread(mcp, thread_id),
            _rest,
        )

    def restore_inbox_label(self, message_id: str) -> None:
        """Re-apply the INBOX label to an archived Gmail message.

        Args:
            message_id: Target Gmail message identifier.
        """
        self._call_with_mcp(
            lambda mcp: mcp_adapters.update_message_labels(
                mcp, message_id, add_label_ids=["INBOX"]
            ),
            lambda: self._require_client().users().messages().modify(
                userId="me", id=message_id, body={"addLabelIds": ["INBOX"]}
            ).execute(),
        )

    def create_draft(
        self,
        thread_id: str,
        to_addr: str,
        subject: str,
        body_text: str,
        in_reply_to: str = "",
        references: str = "",
        from_addr: str = "",
    ) -> str:
        """Create a Gmail draft reply in the target thread without sending it.

        Args:
            thread_id: Gmail threadId to attach the draft to.
            to_addr: Recipient email address.
            subject: Reply subject line.
            body_text: Plain-text draft body.
            in_reply_to: Optional RFC 2822 Message-ID of the parent email.
            references: Optional RFC 2822 References header chain.
            from_addr: Optional explicit From header override (defaults to identity sendAs).
        """

        def _rest() -> str:
            """Create Gmail draft via REST API."""
            raw = self._encode_mime(to_addr, subject, body_text, in_reply_to, references, from_addr)
            body = {"message": {"threadId": thread_id, "raw": raw}}
            created = (
                self._require_client().users().drafts().create(userId="me", body=body).execute()
            )
            return str(created["id"])

        needs_rest = bool(
            from_addr.strip()
            or self._settings.identity.format_from_header()
            or in_reply_to.strip()
            or references.strip()
        )
        if needs_rest:
            return _rest()
        return self._call_with_mcp(
            lambda mcp: mcp_adapters.create_draft(mcp, thread_id, to_addr, subject, body_text),
            _rest,
        )

    def update_draft(
        self,
        draft_id: str,
        thread_id: str,
        to_addr: str,
        subject: str,
        body_text: str,
        in_reply_to: str = "",
        references: str = "",
        from_addr: str = "",
    ) -> str:
        """Update an existing Gmail draft after user inline comment corrections.

        Args:
            draft_id: Existing Gmail draft identifier.
            thread_id: Associated Gmail thread identifier.
            to_addr: Recipient email address.
            subject: Updated subject line.
            body_text: Revised plain-text body.
            in_reply_to: Optional RFC 2822 Message-ID of the parent email.
            references: Optional RFC 2822 References header chain.
            from_addr: Optional explicit From header override (defaults to identity sendAs).
        """

        def _rest() -> str:
            """Update Gmail draft via REST API."""
            raw = self._encode_mime(to_addr, subject, body_text, in_reply_to, references, from_addr)
            body = {"message": {"threadId": thread_id, "raw": raw}}
            res = self._require_client().users().drafts().update(
                userId="me", id=draft_id, body=body
            )
            return str(res.execute()["id"])

        needs_rest = bool(
            from_addr.strip()
            or self._settings.identity.format_from_header()
            or in_reply_to.strip()
            or references.strip()
        )
        if needs_rest:
            return _rest()
        return self._call_with_mcp(
            lambda mcp: mcp_adapters.update_draft(
                mcp, draft_id, thread_id, to_addr, subject, body_text
            ),
            _rest,
        )

    def send_draft(
        self, draft_id: str, archive_inbox: bool = False, thread_id: str = "", unstar: bool = False
    ) -> str:
        """Send an existing Gmail draft strictly post-Gate approval.

        Args:
            draft_id: Validated Gmail draft identifier.
            archive_inbox: When True, remove INBOX and UNREAD from the sent thread.
            thread_id: Optional explicit threadId fallback when archiving.
            unstar: When True and archive_inbox is True, also remove STARRED.
        """
        return self.send_draft_with_archive(draft_id, archive_inbox, thread_id, unstar)[0]

    def send_draft_with_archive(
        self, draft_id: str, archive_inbox: bool = True, thread_id: str = "", unstar: bool = False
    ) -> tuple[str, bool]:
        """Send a Gmail draft and optionally archive its conversation thread in Gmail.

        Args:
            draft_id: Validated Gmail draft identifier.
            archive_inbox: When True, archive the thread after sending.
            thread_id: Optional explicit Gmail threadId fallback.
            unstar: When True and archiving, also remove STARRED.
        """
        client = self._require_client()
        eff_from = self._settings.identity.format_from_header()
        if eff_from:
            self._enforce_draft_from_header(client, draft_id, eff_from)
        sent = client.users().drafts().send(userId="me", body={"id": draft_id}).execute()
        sent_id = str(sent["id"])
        raw_th = sent.get("threadId") if isinstance(sent, dict) else None
        resolved_th = thread_id.strip() or (raw_th.strip() if isinstance(raw_th, str) else "")
        if archive_inbox and resolved_th:
            self.archive_thread(resolved_th, mark_read=True, unstar=unstar)
            return sent_id, True
        return sent_id, False

    def _enforce_draft_from_header(self, client: Any, draft_id: str, eff_from: str) -> None:
        """Update draft MIME From header when identity.default_send_as_email is configured."""
        rewrite_draft_from_header(client, draft_id, eff_from)

    def archive_thread(self, thread_id: str, mark_read: bool = True, unstar: bool = False) -> None:
        """Archive an entire Gmail thread by removing INBOX (and optional UNREAD/STARRED).

        Args:
            thread_id: Target Gmail thread identifier.
            mark_read: When True (default), also remove UNREAD.
            unstar: When True, also remove STARRED.
        """
        remove_ids = ["INBOX", *(["UNREAD"] if mark_read else []), *(["STARRED"] if unstar else [])]
        self._call_with_mcp(
            lambda mcp: mcp_adapters.unlabel_thread(mcp, thread_id, remove_ids),
            lambda: self._require_client().users().threads().modify(
                userId="me", id=thread_id, body={"removeLabelIds": remove_ids}
            ).execute(),
        )

    def archive_message(
        self, message_id: str, mark_read: bool = True, unstar: bool = False
    ) -> None:
        """Archive a single Gmail message by removing INBOX (and optional UNREAD/STARRED).

        Args:
            message_id: Target Gmail message identifier.
            mark_read: When True (default), also remove UNREAD.
            unstar: When True, also remove STARRED.
        """
        remove_ids = ["INBOX", *(["UNREAD"] if mark_read else []), *(["STARRED"] if unstar else [])]
        self._call_with_mcp(
            lambda mcp: mcp_adapters.update_message_labels(
                mcp, message_id, remove_label_ids=remove_ids
            ),
            lambda: self._require_client().users().messages().modify(
                userId="me", id=message_id, body={"removeLabelIds": remove_ids}
            ).execute(),
        )

    def star_message(self, message_id: str) -> None:
        """Apply the STARRED label to a message requiring user action.

        Args:
            message_id: Target Gmail message identifier.
        """
        self._call_with_mcp(
            lambda mcp: mcp_adapters.update_message_labels(
                mcp, message_id, add_label_ids=["STARRED"]
            ),
            lambda: self._require_client().users().messages().modify(
                userId="me", id=message_id, body={"addLabelIds": ["STARRED"]}
            ).execute(),
        )

    def get_raw_client(self) -> Any:
        """Return the underlying Gmail v1 client, initializing it lazily when needed."""
        return self._require_client()

    def _require_client(self) -> Any:
        """Return injected Gmail client or build one lazily via GoogleOAuthService."""
        if self._gmail_client is not None:
            return self._gmail_client
        self._gmail_client = self._oauth.build_api_client("gmail", "v1")
        return self._gmail_client

    def _collect_added_message_ids(
        self, client: Any, start_history_id: str
    ) -> tuple[list[tuple[str, bool]], str]:
        """Paginate users.history.list and return deduplicated (msg_id, added_in_inbox) pairs."""
        seen_order: list[str] = []
        inbox_flags: dict[str, bool] = {}
        latest_history_id = start_history_id
        page_token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "userId": "me",
                "startHistoryId": start_history_id,
                "historyTypes": ["messageAdded"],
            }
            if page_token:
                kwargs["pageToken"] = page_token
            try:
                resp = client.users().history().list(**kwargs).execute()
            except Exception as exc:
                if is_http_404(exc):
                    raise GmailHistoryExpiredError(
                        f"Gmail startHistoryId '{start_history_id}' expired (HTTP 404)."
                    ) from exc
                raise
            latest_history_id = str(resp.get("historyId", latest_history_id))
            for record in resp.get("history", []):
                for added in record.get("messagesAdded", []):
                    msg_stub = added.get("message", {})
                    labels = {str(lbl) for lbl in msg_stub.get("labelIds", [])}
                    msg_id = str(msg_stub.get("id", ""))
                    in_inbox = "INBOX" in labels
                    if msg_id and is_incoming_candidate(labels, added_in_inbox=in_inbox):
                        if msg_id not in inbox_flags:
                            seen_order.append(msg_id)
                            inbox_flags[msg_id] = in_inbox
                        elif in_inbox:
                            inbox_flags[msg_id] = True
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return [(mid, inbox_flags[mid]) for mid in seen_order], latest_history_id

    def _fetch_message_or_none(self, client: Any, message_id: str) -> EmailMessage | None:
        """Fetch a Gmail message payload, returning None if deleted concurrently (HTTP 404)."""
        try:
            raw = client.users().messages().get(userId="me", id=message_id, format="full").execute()
            return parse_raw_gmail_message(raw)
        except Exception as exc:
            if is_http_404(exc):
                return None
            raise

    def _parse_raw_message(self, raw: dict[str, Any]) -> EmailMessage:
        """Normalize a raw Gmail API message dictionary into an EmailMessage."""
        return parse_raw_gmail_message(raw)

    def _encode_mime(
        self,
        to_addr: str,
        subject: str,
        body_text: str,
        in_reply_to: str = "",
        references: str = "",
        from_addr: str = "",
    ) -> str:
        """Encode an RFC 2822 UTF-8 email message into URL-safe base64."""
        eff_from = from_addr.strip() or self._settings.identity.format_from_header()
        return encode_mime_message(
            to_addr,
            subject,
            body_text,
            in_reply_to=in_reply_to,
            references=references,
            from_addr=eff_from,
        )
