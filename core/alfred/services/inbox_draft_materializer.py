"""Materialization helpers for v1 Gmail auto-drafts, Drive candidates, and Cc filtering."""

from __future__ import annotations

import re
from collections.abc import Sequence
from email.utils import parseaddr

from alfred.domain.attachment_models import (
    CognitiveTriageDirectives,
    DraftAttachmentSummary,
)
from alfred.domain.calendar_models import CalendarTriageAction
from alfred.domain.models import (
    AlfredSettings,
    DriveEntry,
    EmailMessage,
    InboxOutputType,
    InboxTriageDecision,
    KnowledgeDocument,
    fold_accents,
)
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import FOLDER_MIME, DriveService
from alfred.services.email_security_service import INVISIBLE_UNICODE_RE
from alfred.services.gmail_draft_composer_service import GmailDraftComposerService
from alfred.services.gmail_service import GmailService
from alfred.services.inbox_booking_detector import (
    has_automated_bulk_headers_without_human_reply_to,
    is_automated_correspondent_address,
)
from alfred.services.inbox_plan_renderer import render_draft_reply_plan

_SAFE_EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[a-z0-9._-]+\.[a-z]{2,}$")


def _has_control_chars(raw: str) -> bool:
    """Return True when raw contains any C0, C1, CR, LF, or NUL control character."""
    return any(ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) for ch in raw)


def _is_attachable_drive_entry(entry: DriveEntry, drive_service: DriveService) -> bool:
    """Return True when entry is a non-trashed, non-folder, unprotected Drive file."""
    if entry.trashed or entry.is_folder or entry.mime_type == FOLDER_MIME:
        return False
    try:
        drive_service.assert_not_protected(entry.file_id)
    except PermissionError:
        return False
    return True


def collect_triage_drive_candidates(
    msg: EmailMessage,
    docs: Sequence[KnowledgeDocument],
    drive_service: DriveService | None,
    stopwords: frozenset[str] = frozenset(),
    *,
    drive_enabled: bool = True,
    max_candidates: int = 12,
) -> str:
    """Collect 0-token attachable Google Drive candidates from Tier-2 docs and local index.

    Args:
        msg: Incoming EmailMessage under evaluation.
        docs: Matched Tier-2 KnowledgeDocument list.
        drive_service: Optional DriveService backed by the local Drive metadata index.
        stopwords: Folded words excluded from Drive search queries.
        drive_enabled: Whether Google Drive integration is active in settings.
        max_candidates: Maximum candidate files to include in the prompt block.

    Returns:
        Newline-joined Markdown bullet list of safe candidate Drive files, or empty string.
    """
    if drive_service is None or not drive_enabled or max_candidates <= 0:
        return ""
    try:
        all_hits = [e for e in drive_service.search_index("") if isinstance(e, DriveEntry)]
    except Exception:
        return ""
    by_id = {e.file_id: e for e in all_hits}
    chosen: list[DriveEntry] = []
    seen: set[str] = set()

    for doc in docs:
        for fid in doc.frontmatter.drive_source_ids:
            entry = by_id.get(fid)
            if entry is not None and fid not in seen and _is_safe_pick(entry, drive_service):
                seen.add(fid)
                chosen.append(entry)
                if len(chosen) >= max_candidates:
                    return _format_candidate_bullets(chosen)

    corpus = fold_accents(f"{msg.subject} {msg.snippet} {msg.body_text[:400]}")
    tokens = list(
        dict.fromkeys(t for t in re.findall(r"[a-z0-9]{4,}", corpus) if t not in stopwords)
    )[:6]
    for tok in tokens:
        for hit in drive_service.search_index(tok)[:4]:
            if (
                isinstance(hit, DriveEntry)
                and hit.file_id not in seen
                and _is_safe_pick(hit, drive_service)
            ):
                seen.add(hit.file_id)
                chosen.append(hit)
                if len(chosen) >= max_candidates:
                    return _format_candidate_bullets(chosen)
    return _format_candidate_bullets(chosen)


def _is_safe_pick(entry: DriveEntry, drive_service: DriveService) -> bool:
    """Delegate attachable and vault-safe check for a candidate DriveEntry."""
    return _is_attachable_drive_entry(entry, drive_service)


def _format_candidate_bullets(entries: Sequence[DriveEntry]) -> str:
    """Format selected DriveEntry candidates as concise Markdown bullets."""
    return "\n".join(
        f"- `{e.file_id}`: `{e.path or e.name}` ({e.mime_type})" for e in entries
    )


def is_replyable_for_auto_draft(
    msg: EmailMessage,
    is_from_self: bool,
    is_self_only: bool,
    pinned_recipient: str,
) -> bool:
    """Return True only when msg originates from a replyable external human correspondent.

    Args:
        msg: Sanitized incoming EmailMessage.
        is_from_self: Whether sender belongs to the authenticated mailbox owner.
        is_self_only: Whether sender and all recipients belong to the mailbox owner.
        pinned_recipient: Firewall-pinned reply recipient header.

    Returns:
        Boolean indicating whether pre-creating a v1 Gmail reply draft is safe.
    """
    if is_from_self or is_self_only or _has_control_chars(pinned_recipient):
        return False
    bare = (parseaddr(pinned_recipient)[1] or pinned_recipient).strip().lower()
    if not bare or "@" not in bare:
        return False
    if is_automated_correspondent_address(pinned_recipient) or is_automated_correspondent_address(
        bare
    ):
        return False
    return not has_automated_bulk_headers_without_human_reply_to(msg)


def filter_safe_draft_cc(
    raw_cc: Sequence[str],
    pinned_recipient: str = "",
    blocked_addresses: frozenset[str] = frozenset(),
) -> list[str]:
    """Filter cognitive Cc addresses, stripping owner/sendAs, pinned To, and noreply addresses.

    Args:
        raw_cc: Candidate Cc address strings from cognitive triage directives.
        pinned_recipient: Pinned primary To recipient header excluded from Cc.
        blocked_addresses: Lowercase owner/sendAs/never-invite addresses excluded from Cc.

    Returns:
        Ordered deduplicated list of safe lowercase Cc email addresses.
    """
    pinned_bare = (parseaddr(pinned_recipient)[1] or pinned_recipient).strip().lower()
    excluded = {e.strip().lower() for e in blocked_addresses if e.strip()}
    if pinned_bare:
        excluded.add(pinned_bare)
    safe_list: list[str] = []
    seen: set[str] = set()
    for item in raw_cc:
        if not isinstance(item, str) or _has_control_chars(item):
            continue
        _, addr = parseaddr(item)
        norm = INVISIBLE_UNICODE_RE.sub("", addr).strip().lower()
        if (
            _SAFE_EMAIL_RE.fullmatch(norm)
            and norm not in excluded
            and norm not in seen
            and not is_automated_correspondent_address(norm)
        ):
            seen.add(norm)
            safe_list.append(norm)
    return safe_list


def _extract_reply_chain(msg: EmailMessage) -> tuple[str, str, str]:
    """Compute reply subject, parent Message-ID, and References chain from msg."""
    reply_subj = msg.subject if msg.subject.lower().startswith("re:") else f"Re: {msg.subject}"
    hdrs = {k.strip().lower(): v for k, v in msg.headers.items()}
    parent_id = hdrs.get("message-id", "").strip()
    refs = hdrs.get("references", "").strip()
    chain = f"{refs} {parent_id}".strip() if parent_id else refs
    return (reply_subj, parent_id, chain)


def materialize_v1_gmail_draft(
    settings: AlfredSettings,
    gmail_service: GmailService,
    msg: EmailMessage,
    reply_to: str,
    draft_body: str,
    directives: CognitiveTriageDirectives,
    *,
    draft_composer: GmailDraftComposerService | None = None,
    blocked_cc_addresses: frozenset[str] = frozenset(),
) -> tuple[str, str, list[DraftAttachmentSummary], str]:
    """Create a v1 Gmail draft (plain or multipart with Drive attachments) with safe fallback.

    Args:
        settings: Runtime AlfredSettings controlling Gmail and Drive feature flags.
        gmail_service: Gmail v1 connector used for plain-text draft creation.
        msg: Incoming EmailMessage being replied to.
        reply_to: Firewall-pinned primary recipient address.
        draft_body: Proposed UTF-8 plain-text draft body.
        directives: Validated CognitiveTriageDirectives carrying Drive targets and Cc.
        draft_composer: Optional GmailDraftComposerService for multipart Drive/Cc composition.
        blocked_cc_addresses: Owner and alias email addresses stripped from Cc.

    Returns:
        Tuple of (draft_id, draft_body, attached_summaries, warning_message).
    """
    if not settings.features.gmail_drafts_and_send:
        return ("SKIPPED_DISABLED", draft_body, [], "")
    reply_subj, parent_id, chain = _extract_reply_chain(msg)
    safe_cc = filter_safe_draft_cc(
        directives.draft_cc, pinned_recipient=reply_to, blocked_addresses=blocked_cc_addresses
    )
    warning = ""
    targets = list(directives.draft_drive_attachments)
    drive_on = settings.features.drive_knowledge_sync or settings.features.drive_watcher
    if targets:
        if not drive_on:
            warning = (
                "Google Drive attachments skipped because Drive features are disabled; "
                "created plain-text draft fallback."
            )
        elif draft_composer is None:
            warning = (
                "Google Drive attachments skipped because GmailDraftComposerService is not wired; "
                "created plain-text draft fallback."
            )
        else:
            overrides = {
                t.drive_file_id: t.attachment_name for t in targets if t.attachment_name
            }
            try:
                composed = draft_composer.compose_draft(
                    reply_to, reply_subj, draft_body, cc_addrs=safe_cc, thread_id=msg.thread_id,
                    drive_file_ids=[t.drive_file_id for t in targets],
                    in_reply_to=parent_id, references=chain, attachment_name_overrides=overrides,
                )
                return (composed.draft_id, draft_body, list(composed.attachments), "")
            except Exception as exc:
                err_txt = " ".join(str(exc).splitlines()).strip()
                warning = (
                    "Google Drive attachment fallback (created plain draft without attachments): "
                    f"{err_txt}"
                )

    if safe_cc and draft_composer is not None:
        composed_plain = draft_composer.compose_draft(
            reply_to, reply_subj, draft_body, cc_addrs=safe_cc,
            thread_id=msg.thread_id, in_reply_to=parent_id, references=chain,
        )
        return (composed_plain.draft_id, draft_body, [], warning)

    draft_id = gmail_service.create_draft(
        msg.thread_id, reply_to, reply_subj, draft_body, parent_id, chain
    )
    return (draft_id, draft_body, [], warning)


def maybe_materialize_action_v1_draft(
    settings: AlfredSettings,
    gmail_service: GmailService,
    msg: EmailMessage,
    pinned_recipient: str,
    custom_draft: str | None,
    is_from_self: bool,
    is_self_only: bool,
    directives: CognitiveTriageDirectives,
    *,
    draft_composer: GmailDraftComposerService | None = None,
    blocked_cc_addresses: frozenset[str] = frozenset(),
) -> tuple[str | None, str | None, list[str], list[DraftAttachmentSummary], str]:
    """Pre-create a v1 Gmail draft for USER_ACTION_REQUIRED when replyable and provided.

    Args:
        settings: Runtime AlfredSettings controlling Gmail and Drive feature flags.
        gmail_service: Gmail API connector.
        msg: Sanitized incoming EmailMessage.
        pinned_recipient: Firewall-pinned primary reply recipient.
        custom_draft: Optional cognitive draft_body emitted alongside USER_ACTION_REQUIRED.
        is_from_self: Whether sender belongs to the authenticated mailbox owner.
        is_self_only: Whether sender and all recipients belong to the mailbox owner.
        directives: Validated CognitiveTriageDirectives from cognitive triage.
        draft_composer: Optional GmailDraftComposerService for multipart Drive/Cc composition.
        blocked_cc_addresses: Lowercase owner/sendAs email addresses stripped from Cc.

    Returns:
        Tuple of (draft_id, draft_body, safe_cc, attached_summaries, warning_message).
    """
    if (
        not custom_draft
        or not settings.features.gmail_drafts_and_send
        or not is_replyable_for_auto_draft(msg, is_from_self, is_self_only, pinned_recipient)
    ):
        return (None, None, [], [], "")
    safe_cc = filter_safe_draft_cc(
        directives.draft_cc,
        pinned_recipient=pinned_recipient,
        blocked_addresses=blocked_cc_addresses,
    )
    draft_id, final_body, attached, warning = materialize_v1_gmail_draft(
        settings, gmail_service, msg, pinned_recipient, custom_draft, directives,
        draft_composer=draft_composer, blocked_cc_addresses=blocked_cc_addresses,
    )
    return (draft_id, final_body, safe_cc, attached, warning)


def build_draft_reply_decision(
    settings: AlfredSettings,
    gmail_service: GmailService,
    agy_manager: AgySessionManager,
    msg: EmailMessage,
    reason: str,
    reply_to: str,
    draft_body: str,
    cal_section: str,
    eff_action: CalendarTriageAction,
    spawn_live: bool,
    needs_orch: bool,
    suspicious_injection: bool,
    directives: CognitiveTriageDirectives,
    *,
    draft_composer: GmailDraftComposerService | None = None,
    blocked_cc_addresses: frozenset[str] = frozenset(),
) -> InboxTriageDecision:
    """Materialize a DRAFT_REPLY Gmail draft, Gate plan, and Antigravity session.

    Args:
        settings: Runtime AlfredSettings instance.
        gmail_service: Gmail API connector.
        agy_manager: Antigravity Web session manager.
        msg: Incoming EmailMessage.
        reason: Classification rationale.
        reply_to: Firewall-pinned primary recipient header.
        draft_body: Proposed plain-text draft body.
        cal_section: Pre-rendered calendar coordination Markdown block.
        eff_action: Effective CalendarTriageAction.
        spawn_live: Whether live Agy Gate spawning is enabled.
        needs_orch: Whether Brain Orchestrator (Orchestrator (Neon) by default) study is requested.
        suspicious_injection: Whether prompt-injection cues were detected.
        directives: Validated CognitiveTriageDirectives from cognitive triage.
        draft_composer: Optional GmailDraftComposerService for multipart Drive/Cc drafts.
        blocked_cc_addresses: Lowercase owner/sendAs email addresses stripped from Cc.

    Returns:
        Populated InboxTriageDecision for DRAFT_REPLY.
    """
    reply_subj, _, _ = _extract_reply_chain(msg)
    safe_cc = filter_safe_draft_cc(
        directives.draft_cc, pinned_recipient=reply_to, blocked_addresses=blocked_cc_addresses
    )
    draft_id, final_body, attached, warning = materialize_v1_gmail_draft(
        settings, gmail_service, msg, reply_to, draft_body, directives,
        draft_composer=draft_composer, blocked_cc_addresses=blocked_cc_addresses,
    )
    plan_md = render_draft_reply_plan(
        reply_to, reply_subj, draft_id, final_body, cal_section,
        msg.thread_id, needs_orch, suspicious_injection,
        keep_in_inbox=directives.keep_in_inbox, cc_addrs=safe_cc,
        draft_attachments=attached, draft_attachment_warning=warning,
        orchestrator_label=settings.models.orchestrator_display_name(),
    )
    session = agy_manager.create_session(
        "alfred-inbox", msg.message_id, plan_md, spawn_live,
        title=f"[Draft] {msg.subject}", force_orchestrator=needs_orch,
    )
    return InboxTriageDecision(
        message_id=msg.message_id, output_type=InboxOutputType.DRAFT_REPLY,
        reason=reason, draft_id=draft_id, draft_body=final_body, starred=False,
        session_id=session.session_id, session_archived=False,
        implementation_plan_markdown=plan_md, calendar_action_intent=eff_action.intent.value,
        needs_orchestrator_study=needs_orch, suspicious_injection=suspicious_injection,
        keep_in_inbox=directives.keep_in_inbox,
        attachments_to_save=list(directives.attachments_to_save),
        draft_attachments=attached, draft_attachment_warning=warning,
    )
