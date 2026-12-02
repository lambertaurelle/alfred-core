"""CLI subcommand registration and handlers for Gmail MIME attachments, Drive transfer, & drafts."""

from __future__ import annotations

import argparse
import json
from typing import Any

from alfred.controllers.calendar_cli import print_skipped_disabled
from alfred.domain.models import AlfredSettings
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import DriveService
from alfred.services.gmail_draft_composer_service import GmailDraftComposerService
from alfred.services.gmail_drive_bridge_service import GmailDriveBridgeService
from alfred.services.gmail_service import GmailService

ATTACHMENT_COMMANDS = frozenset(
    {
        "list-attachments",
        "read-attachment",
        "save-attachment-to-drive",
        "create-draft",
    }
)


def register_attachment_parsers(sub: Any) -> None:
    """Register attachment listing, reading, Drive transfer, and create-draft CLI parsers.

    Args:
        sub: Argparse subparsers collection attached to top-level alfred parser.
    """
    p_list = sub.add_parser("list-attachments")
    p_list.add_argument("--message-id", required=True)

    p_read = sub.add_parser("read-attachment")
    p_read.add_argument("--message-id", required=True)
    p_read.add_argument("--filename", "--attachment", dest="filename", default="")
    p_read.add_argument("--index", type=int, default=None)
    p_read.add_argument("--attachment-id", default="")
    p_read.add_argument("--max-chars", type=int, default=20000)

    p_save = sub.add_parser("save-attachment-to-drive")
    p_save.add_argument("--message-id", required=True)
    p_save.add_argument("--parent-id", "--folder-id", dest="parent_id", required=True)
    p_save.add_argument("--filename", "--attachment", dest="filename", default="")
    p_save.add_argument("--index", type=int, default=None)
    p_save.add_argument("--attachment-id", default="")
    p_save.add_argument("--name", "--rename", dest="target_name", default="")
    p_save.add_argument("--overwrite", action="store_true")

    p_draft = sub.add_parser("create-draft")
    p_draft.add_argument("--to", required=True)
    p_draft.add_argument("--cc", action="append", default=[])
    p_draft.add_argument("--subject", required=True)
    p_draft.add_argument("--body", required=True)
    p_draft.add_argument("--thread-id", default="")
    p_draft.add_argument("--drive-file-id", action="append", default=[])
    p_draft.add_argument("--attachment-name", action="append", default=[])


def resolve_and_dispatch_attachment(
    cmd: str,
    bridge: GmailDriveBridgeService | None,
    draft_composer: GmailDraftComposerService | None,
    settings: AlfredSettings,
    state_store: StateStore,
    gmail_service: GmailService | None,
    drive_service: DriveService,
    args: argparse.Namespace,
) -> int:
    """Resolve lazy attachment bridge/composer fallbacks and dispatch CLI subcommand.

    Args:
        cmd: Subcommand name from ATTACHMENT_COMMANDS.
        bridge: Optional injected GmailDriveBridgeService instance.
        draft_composer: Optional injected GmailDraftComposerService instance.
        settings: Runtime settings controlling feature flags and identity.
        state_store: Atomic state store used for lazy bridge fallback.
        gmail_service: Optional GmailService used for lazy service instantiation.
        drive_service: Google Drive v3 service instance.
        args: Parsed CLI namespace.

    Returns:
        POSIX exit status code (0 on success).
    """
    eff_bridge = bridge or (
        GmailDriveBridgeService(settings, state_store, gmail_service, drive_service)
        if gmail_service is not None
        else None
    )
    eff_composer = draft_composer or (
        GmailDraftComposerService(settings, gmail_service, drive_service)
        if gmail_service is not None
        else None
    )
    return dispatch_attachment_command(
        cmd, eff_bridge, settings, args, draft_composer=eff_composer
    )


def _handle_create_draft(
    draft_composer: GmailDraftComposerService | None,
    settings: AlfredSettings,
    args: argparse.Namespace,
) -> int:
    """Execute create-draft with feature-flag checks and print ComposedGmailDraftResult JSON."""
    if not settings.features.gmail_drafts_and_send:
        return print_skipped_disabled("gmail_drafts_and_send", "create-draft")
    drive_ids = [str(fid) for fid in getattr(args, "drive_file_id", [])]
    if drive_ids and not (
        settings.features.drive_knowledge_sync or settings.features.drive_watcher
    ):
        return print_skipped_disabled("drive_knowledge_sync", "create-draft")
    if draft_composer is None:
        raise RuntimeError("GmailDraftComposerService is not wired on CliController.")
    composed = draft_composer.compose_draft(
        str(args.to),
        str(args.subject),
        str(args.body),
        cc_addrs=[str(addr) for addr in getattr(args, "cc", [])],
        thread_id=str(getattr(args, "thread_id", "")),
        drive_file_ids=drive_ids,
        attachment_names=[str(name) for name in getattr(args, "attachment_name", [])],
    )
    print(json.dumps(composed.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0


def dispatch_attachment_command(
    cmd: str,
    bridge: GmailDriveBridgeService | None,
    settings: AlfredSettings,
    args: argparse.Namespace,
    draft_composer: GmailDraftComposerService | None = None,
) -> int:
    """Dispatch attachment listing, in-memory reading, Drive transfer, or create-draft command.

    Args:
        cmd: Subcommand name from ATTACHMENT_COMMANDS.
        bridge: Wired GmailDriveBridgeService instance.
        settings: Runtime settings checking Gmail and Drive feature gates.
        args: Parsed CLI namespace.
        draft_composer: Optional GmailDraftComposerService for create-draft subcommand.

    Returns:
        POSIX exit status code (0 on success).
    """
    if cmd == "create-draft":
        return _handle_create_draft(draft_composer, settings, args)
    if cmd == "save-attachment-to-drive" and not (
        settings.features.drive_knowledge_sync or settings.features.drive_watcher
    ):
        return print_skipped_disabled("drive_knowledge_sync", "save-attachment-to-drive")
    if bridge is None:
        raise RuntimeError("GmailDriveBridgeService is not wired on CliController.")
    if cmd == "list-attachments":
        items = bridge.list_message_attachments(str(args.message_id))
        print(json.dumps([m.model_dump(mode="json") for m in items], indent=2, ensure_ascii=False))
        return 0
    if cmd == "read-attachment":
        content = bridge.read_message_attachment(
            str(args.message_id),
            filename=str(args.filename),
            index=args.index,
            attachment_id=str(args.attachment_id),
            max_chars=int(args.max_chars),
        )
        print(json.dumps(content.model_dump(mode="json"), indent=2, ensure_ascii=False))
        return 0
    res = bridge.transfer_attachment_to_drive(
        str(args.message_id),
        parent_id=str(args.parent_id),
        filename=str(args.filename),
        index=args.index,
        attachment_id=str(args.attachment_id),
        target_name=str(args.target_name),
        overwrite=bool(args.overwrite),
    )
    print(json.dumps(res.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0
