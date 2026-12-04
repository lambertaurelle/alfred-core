"""CLI subcommand registration and handlers for periodic routines and Gmail actions."""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

from alfred.controllers.calendar_cli import print_skipped_disabled
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.repositories.state_store import StateStore
from alfred.services.agy_daemon_sync import DaemonSyncStatus
from alfred.services.agy_housekeeping_service import AgyHousekeepingService
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.gmail_mime_helpers import is_http_404
from alfred.services.gmail_service import GmailService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.routine_service import RoutineService

ROUTINE_AND_GMAIL_COMMANDS = frozenset({
    "send-draft", "archive-email", "backfill-inbox-archives", "sync-agy-ui",
    "run-routines", "install-routines", "status-routines", "housekeeping",
    "search-gmail", "read-thread",
})


def register_routine_and_gmail_parsers(sub: Any) -> None:
    """Register periodic routine, archive backfill, and Gmail CLI subcommands.

    Args:
        sub: Argparse subparsers collection attached to top-level alfred parser.
    """
    p_run = sub.add_parser("run-routines")
    p_run.add_argument("--only", choices=["all", "inbox", "drive", "periodic"], default="all")
    p_run.add_argument("--today", default="")

    p_inst = sub.add_parser("install-routines")
    p_inst.add_argument("--systemd-dir", default="")
    p_inst.add_argument("--no-enable", action="store_true")

    p_stat = sub.add_parser("status-routines")
    p_stat.add_argument("--systemd-dir", default="")

    p_hk = sub.add_parser("housekeeping")
    p_hk.add_argument("--dry-run", action="store_true")

    sub.add_parser("backfill-inbox-archives")

    p_sync = sub.add_parser("sync-agy-ui")
    p_sync.add_argument("--force", action="store_true")
    p_sync.add_argument("--wait-idle", action="store_true")
    p_sync.add_argument("--timeout", type=float, default=90.0)
    p_sync.add_argument("--poll-interval", type=float, default=2.0)

    p_arch = sub.add_parser("archive-email")
    p_arch.add_argument("--thread-id", action="append", default=[])
    p_arch.add_argument("--message-id", action="append", default=[])
    p_arch.add_argument("--unstar", action="store_true")
    p_arch.add_argument("--keep-unread", action="store_true")

    p_sgm = sub.add_parser("search-gmail")
    p_sgm.add_argument("--query", required=True)
    p_sgm.add_argument("--max-results", type=int, default=10)

    p_rth = sub.add_parser("read-thread")
    p_rth.add_argument("--thread-id", required=True)


def handle_backfill_inbox_archives(
    inbox_service: InboxTriageService,
    agy_manager: AgySessionManager | None = None,
) -> int:
    """Materialize real archived Antigravity conversations for synthetic agy_* silent records.

    Args:
        inbox_service: Wired InboxTriageService instance.
        agy_manager: Optional AgySessionManager to flush reconciled sessions when daemon is idle.

    Returns:
        POSIX exit status code (0 on success).
    """
    ids = inbox_service.backfill_silent_archives()
    if (
        ids
        and agy_manager is not None
        and agy_manager.daemon_sync.sync_if_needed().status == DaemonSyncStatus.DEFERRED_ACTIVE_TURN
    ):
        agy_manager.daemon_sync.spawn_deferred_sync_worker()
    payload = {"materialized_conversations": ids, "count": len(ids)}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def handle_sync_agy_ui(
    agy_manager: AgySessionManager | None,
    args: argparse.Namespace,
) -> int:
    """Reconcile CLI-spawned Antigravity conversations into antigravity-cli-daemon when idle.

    Args:
        agy_manager: Wired AgySessionManager instance.
        args: Parsed CLI namespace containing optional --force flag.

    Returns:
        POSIX exit status code (0 on success).
    """
    if agy_manager is None:
        raise RuntimeError("AgySessionManager is not wired on CliController.")
    if bool(getattr(args, "wait_idle", False)):
        result = agy_manager.daemon_sync.wait_until_idle_and_sync(
            timeout_sec=float(args.timeout),
            poll_interval_sec=float(args.poll_interval),
            force=bool(args.force),
        )
    else:
        result = agy_manager.daemon_sync.sync_if_needed(force=bool(args.force))
    print(json.dumps(result.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0


def handle_run_routines(routine_service: RoutineService | None, args: argparse.Namespace) -> int:
    """Execute periodic or inbox routines and print RoutineTickReport JSON.

    Args:
        routine_service: Wired RoutineService instance.
        args: Parsed CLI namespace containing --only and optional --today.

    Returns:
        POSIX exit status code (0 on success).
    """
    if routine_service is None:
        raise RuntimeError("RoutineService is not wired on CliController.")
    ref_day = date.fromisoformat(str(args.today)) if args.today else None
    report = routine_service.run_routines(scope=str(args.only), today=ref_day)
    print(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0


def handle_install_routines(
    routine_service: RoutineService | None,
    args: argparse.Namespace,
) -> int:
    """Install systemd --user timer units and print written file paths as JSON.

    Args:
        routine_service: Wired RoutineService instance.
        args: Parsed CLI namespace containing optional --systemd-dir and --no-enable.

    Returns:
        POSIX exit status code (0 on success).
    """
    if routine_service is None:
        raise RuntimeError("RoutineService is not wired on CliController.")
    target_dir = Path(str(args.systemd_dir)) if args.systemd_dir else None
    written = routine_service.install_systemd_timers(
        systemd_user_dir=target_dir,
        enable_now=not bool(args.no_enable),
    )
    payload = {
        "written_units": [str(p) for p in written],
        "enabled": not bool(args.no_enable),
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def handle_status_routines(
    routine_service: RoutineService | None,
    args: argparse.Namespace,
) -> int:
    """Print live status JSON for bookmarks, active extensions, and systemd timers.

    Args:
        routine_service: Wired RoutineService instance.
        args: Parsed CLI namespace containing optional --systemd-dir.

    Returns:
        POSIX exit status code (0 on success).
    """
    if routine_service is None:
        raise RuntimeError("RoutineService is not wired on CliController.")
    target_dir = Path(str(args.systemd_dir)) if args.systemd_dir else None
    status = routine_service.get_status(systemd_user_dir=target_dir)
    print(json.dumps(status.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0


def handle_search_gmail(gmail_service: GmailService | None, args: argparse.Namespace) -> int:
    """Execute a read-only Gmail search query and print matching messages as JSON.

    Args:
        gmail_service: Wired GmailService instance.
        args: Parsed CLI namespace containing --query and --max-results.

    Returns:
        POSIX exit status code (0 on success).
    """
    if gmail_service is None:
        raise RuntimeError("GmailService is not wired on CliController.")
    hits = gmail_service.search_messages(str(args.query), max_results=int(args.max_results))
    print(json.dumps([m.model_dump(mode="json") for m in hits], indent=2, ensure_ascii=False))
    return 0


def handle_read_thread(gmail_service: GmailService | None, args: argparse.Namespace) -> int:
    """Fetch all messages in a Gmail thread read-only and print JSON array.

    Args:
        gmail_service: Wired GmailService instance.
        args: Parsed CLI namespace containing --thread-id.

    Returns:
        POSIX exit status code (0 on success).
    """
    if gmail_service is None:
        raise RuntimeError("GmailService is not wired on CliController.")
    msgs = gmail_service.get_thread_messages(str(args.thread_id))
    print(json.dumps([m.model_dump(mode="json") for m in msgs], indent=2, ensure_ascii=False))
    return 0


def handle_send_draft(
    gmail_service: GmailService | None,
    settings: AlfredSettings,
    args: argparse.Namespace,
) -> int:
    """Update (optional), send a validated Gmail draft, and archive its thread by default.

    Args:
        gmail_service: Wired GmailService instance.
        settings: Runtime settings controlling feature gate and default archiving.
        args: Parsed CLI namespace for send-draft.

    Returns:
        POSIX exit status code (0 on success).
    """
    if not settings.features.gmail_drafts_and_send:
        return print_skipped_disabled("gmail_drafts_and_send", "send-draft")
    if gmail_service is None:
        raise RuntimeError("GmailService is not wired on CliController.")
    draft_id = str(args.draft_id)
    thread_id = str(args.thread_id)
    should_archive = settings.archive_processed_emails_by_default and not bool(args.keep_in_inbox)
    try:
        if args.body:
            draft_id = gmail_service.update_draft(
                draft_id=draft_id,
                thread_id=thread_id,
                to_addr=str(args.to),
                subject=str(args.subject),
                body_text=str(args.body),
            )
        sent_id, archived = gmail_service.send_draft_with_archive(
            draft_id=draft_id,
            archive_inbox=should_archive,
            thread_id=thread_id,
            unstar=bool(args.unstar),
        )
    except Exception as exc:
        if not is_http_404(exc):
            raise
        archived = False
        if should_archive and thread_id.strip():
            gmail_service.archive_thread(
                thread_id.strip(), mark_read=True, unstar=bool(args.unstar)
            )
            archived = True
        payload_404 = {
            "draft_id": draft_id,
            "sent_message_id": "",
            "thread_archived": archived,
            "already_sent_or_missing": True,
        }
        print(json.dumps(payload_404, indent=2))
        return 0
    payload = {"draft_id": draft_id, "sent_message_id": sent_id, "thread_archived": archived}
    print(json.dumps(payload, indent=2))
    return 0


def handle_archive_email(
    gmail_service: GmailService | None,
    args: argparse.Namespace,
    settings: AlfredSettings | None = None,
) -> int:
    """Archive one or more Gmail threads/messages after interactive user processing.

    Args:
        gmail_service: Wired GmailService instance.
        args: Parsed CLI namespace (--thread-id, --message-id, --unstar, --keep-unread).
        settings: Optional runtime settings checking features.gmail_drafts_and_send.

    Returns:
        POSIX exit status code (0 on success).
    """
    if settings is not None and not settings.features.gmail_drafts_and_send:
        return print_skipped_disabled("gmail_drafts_and_send", "archive-email")
    if gmail_service is None:
        raise RuntimeError("GmailService is not wired on CliController.")
    threads = list(dict.fromkeys(str(t).strip() for t in args.thread_id if str(t).strip()))
    messages = list(dict.fromkeys(str(m).strip() for m in args.message_id if str(m).strip()))
    if not threads and not messages:
        raise ValueError("Specify at least one --thread-id or --message-id to archive.")
    mark_read = not bool(args.keep_unread)
    unstar = bool(args.unstar)
    for tid in threads:
        gmail_service.archive_thread(tid, mark_read=mark_read, unstar=unstar)
    for mid in messages:
        gmail_service.archive_message(mid, mark_read=mark_read, unstar=unstar)
    payload = {
        "archived_threads": threads,
        "archived_messages": messages,
        "unstarred": unstar,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def handle_housekeeping(
    housekeeping_service: AgyHousekeepingService | None,
    paths: AlfredPaths | None,
    settings: AlfredSettings,
    state_store: StateStore,
    agy_manager: AgySessionManager | None,
    args: argparse.Namespace,
) -> int:
    """Execute Antigravity and cache housekeeping (live or --dry-run) and print JSON report.

    Args:
        housekeeping_service: Optional wired AgyHousekeepingService instance.
        paths: Optional resolved AlfredPaths layout.
        settings: Runtime settings providing retention thresholds.
        state_store: Local atomic state and cache store.
        agy_manager: Optional AgySessionManager for daemon UI reconciliation.
        args: Parsed CLI namespace containing optional --dry-run flag.

    Returns:
        POSIX exit status code (0 on success).
    """
    eff_paths = paths or AlfredPaths.from_env()
    hk = housekeeping_service or AgyHousekeepingService(
        eff_paths, settings, state_store, agy_manager=agy_manager
    )
    report = hk.run_housekeeping(dry_run=bool(args.dry_run))
    if (
        not report.dry_run
        and (report.archived_conversation_ids or report.deleted_conversation_ids)
        and agy_manager is not None
    ):
        sync_res = agy_manager.daemon_sync.sync_if_needed()
        if sync_res.status == DaemonSyncStatus.DEFERRED_ACTIVE_TURN:
            agy_manager.daemon_sync.spawn_deferred_sync_worker()
    print(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0


def dispatch_routine_and_gmail_command(
    cmd: str,
    gmail_service: GmailService | None,
    inbox_service: InboxTriageService,
    routine_service: RoutineService | None,
    housekeeping_service: AgyHousekeepingService | None,
    agy_manager: AgySessionManager | None,
    paths: AlfredPaths | None,
    settings: AlfredSettings,
    state_store: StateStore,
    args: argparse.Namespace,
) -> int:
    """Dispatch routine, housekeeping, and Gmail helper subcommands.

    Args:
        cmd: Subcommand name belonging to ROUTINE_AND_GMAIL_COMMANDS.
        gmail_service: Optional GmailService connector.
        inbox_service: Wired InboxTriageService instance.
        routine_service: Optional RoutineService orchestrator.
        housekeeping_service: Optional AgyHousekeepingService instance.
        agy_manager: Optional AgySessionManager instance.
        paths: Optional resolved AlfredPaths layout.
        settings: Runtime AlfredSettings instance.
        state_store: Local StateStore facade.
        args: Parsed CLI namespace.

    Returns:
        POSIX exit status code (0 on success).
    """
    if cmd == "send-draft":
        return handle_send_draft(gmail_service, settings, args)
    if cmd == "archive-email":
        return handle_archive_email(gmail_service, args, settings)
    if cmd == "backfill-inbox-archives":
        return handle_backfill_inbox_archives(inbox_service, agy_manager)
    if cmd == "sync-agy-ui":
        return handle_sync_agy_ui(agy_manager, args)
    if cmd == "run-routines":
        return handle_run_routines(routine_service, args)
    if cmd == "install-routines":
        return handle_install_routines(routine_service, args)
    if cmd == "status-routines":
        return handle_status_routines(routine_service, args)
    if cmd == "housekeeping":
        return handle_housekeeping(
            housekeeping_service, paths, settings, state_store, agy_manager, args
        )
    if cmd == "search-gmail":
        return handle_search_gmail(gmail_service, args)
    return handle_read_thread(gmail_service, args)
