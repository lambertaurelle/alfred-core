"""Unit tests for inbox v1 auto-draft models, parser, composer, materializer, and housekeeping."""

from __future__ import annotations

import base64
import email
import email.policy
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig, SecurityConfig
from alfred.domain.models import (
    ActiveSessionRecord,
    AlfredPaths,
    AlfredSettings,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    DriveReadCache,
    EmailMessage,
    FrontmatterSchema,
    InboxOutputType,
    InboxTriageDecision,
    KnowledgeDocument,
)
from alfred.domain.routine_models import RoutinesConfig
from alfred.repositories.state_store import StateStore
from alfred.services.agy_archive_store import AgyArchiveStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_service import FOLDER_MIME, GDOC_MIME, DriveService
from alfred.services.gmail_service import GmailService

WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def _decode_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode a URL-safe base64 RFC 2822 string into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


def _set_mtime(target: Path, dt: datetime) -> None:
    """Set access and modification timestamps on a file or directory."""
    stamp = dt.timestamp()
    os.utime(target, (stamp, stamp))


def _seed_housekeeping_db(agy_dir: Path) -> Path:
    """Initialize conversation_summaries.db with summary and FTS tables."""
    for sub in ("conversations", "annotations", "brain", "log"):
        (agy_dir / sub).mkdir(parents=True, exist_ok=True)
    db_path = agy_dir / "conversation_summaries.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, project_id TEXT DEFAULT '', title TEXT DEFAULT '', "
            "status TEXT DEFAULT 'CASCADE_RUN_STATUS_IDLE', not_fully_idle INTEGER DEFAULT 0, "
            "step_count INTEGER DEFAULT 1, parent_conversation_id TEXT DEFAULT '')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversations_fts ("
            "conversation_id TEXT, archived INTEGER DEFAULT 0, title TEXT DEFAULT '')"
        )
    return db_path


def _insert_conv_fixture(
    agy_dir: Path, conv_id: str, title: str, mtime_dt: datetime, *, parent_id: str = ""
) -> Path:
    """Create conversation SQLite row, FTS row, .db file, and brain folder."""
    conv_db = agy_dir / "conversations" / f"{conv_id}.db"
    conv_db.write_bytes(b"sqlite-conv-payload-" + conv_id.encode("ascii"))
    brain_dir = agy_dir / "brain" / conv_id
    brain_dir.mkdir(parents=True, exist_ok=True)
    note_file = brain_dir / "implementation_plan.md"
    note_file.write_text(f"# Plan {conv_id}\n", encoding="utf-8")
    for item in (note_file, brain_dir, conv_db):
        _set_mtime(item, mtime_dt)
    with sqlite3.connect(agy_dir / "conversation_summaries.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, 'alfred-inbox', ?, "
            "'CASCADE_RUN_STATUS_IDLE', 0, 2, ?)",
            (conv_id, title, parent_id),
        )
        conn.execute("INSERT INTO conversations_fts VALUES (?, 0, ?)", (conv_id, title))
    return conv_db


def _build_composer_fixture(
    tmp_path: Path,
) -> tuple[AlfredPaths, StateStore, MagicMock, MagicMock, AlfredSettings]:
    """Create paths, store, mocked Drive client, mocked Gmail client, and settings."""
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    meta: dict[str, dict[str, Any]] = {
        "bin_pdf": {
            "id": "bin_pdf", "name": "Contrat_2026.pdf", "mimeType": "application/pdf",
            "parents": ["fld_1"], "trashed": False, "size": "16",
        },
        "doc_1": {
            "id": "doc_1", "name": "Note_Synthese", "mimeType": GDOC_MIME,
            "parents": ["fld_1"], "trashed": False,
        },
    }
    drive_cli, gmail_cli = MagicMock(), MagicMock()
    files_api = drive_cli.files.return_value
    files_api.get.side_effect = lambda **kw: MagicMock(
        execute=lambda fid=str(kw["fileId"]): dict(meta[fid])
    )
    files_api.get_media.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.7-binary!")
    files_api.export.side_effect = lambda **_kw: MagicMock(execute=lambda: b"%PDF-1.4-exported")
    gmail_cli.users.return_value.drafts.return_value.create.side_effect = lambda **kw: MagicMock(
        execute=lambda body=kw["body"]: {
            "id": "dr_u_1",
            "message": {"id": "m_u_1", "threadId": str(body["message"].get("threadId", "th_u_1"))},
        }
    )
    settings = AlfredSettings(
        identity=IdentityConfig(
            default_send_as_email="office@my-domain.example",
            default_send_as_display_name="Alfred Office",
        ),
        security=SecurityConfig(protected_signature_drive_ids=["vault_secret_dir"]),
    )
    return paths, store, drive_cli, gmail_cli, settings


def test_domain_models_autodraft_and_housekeeping_defaults_and_validation() -> None:
    """Verify frozen auto-draft targets, decision fields, RoutinesConfig, and HousekeepingReport."""
    from alfred.domain.attachment_models import (
        CognitiveTriageDirectives,
        DraftDriveAttachmentTarget,
    )
    from alfred.domain.routine_models import HousekeepingReport

    target = DraftDriveAttachmentTarget(drive_file_id="drv_1")
    assert target.drive_file_id == "drv_1" and target.attachment_name == ""
    with pytest.raises(ValidationError):
        target.drive_file_id = "mutated"

    directives = CognitiveTriageDirectives()
    assert directives.draft_drive_attachments == [] and directives.draft_cc == []
    assert directives.keep_in_inbox is False and directives.attachments_to_save == []
    with pytest.raises(ValidationError):
        directives.keep_in_inbox = True

    dec = InboxTriageDecision(message_id="m_1", output_type=InboxOutputType.DRAFT_REPLY, reason="r")
    assert dec.draft_attachments == [] and dec.draft_attachment_warning == ""

    rcfg = RoutinesConfig()
    assert rcfg.housekeeping_enabled is True and rcfg.agy_archive_after_days == 7
    assert rcfg.agy_delete_after_days == 90 and rcfg.agy_cli_log_retention_days == 14
    assert rcfg.prune_merged_worktrees and rcfg.prune_old_agy_binaries
    assert rcfg.prune_drive_read_cache

    parsed_cfg = RoutinesConfig.from_dict({
        "housekeeping_enabled": False, "agy_archive_after_days": 5, "agy_delete_after_days": 30,
        "agy_cli_log_retention_days": 10, "prune_merged_worktrees": False,
        "prune_old_agy_binaries": False, "prune_drive_read_cache": False,
    })
    assert not parsed_cfg.housekeeping_enabled and parsed_cfg.agy_archive_after_days == 5
    assert parsed_cfg.agy_delete_after_days == 30 and parsed_cfg.agy_cli_log_retention_days == 10
    assert not parsed_cfg.prune_merged_worktrees and not parsed_cfg.prune_old_agy_binaries
    assert not parsed_cfg.prune_drive_read_cache

    with pytest.raises(ValueError):
        RoutinesConfig(agy_archive_after_days=0)
    with pytest.raises(ValueError):
        RoutinesConfig(agy_cli_log_retention_days=0)
    with pytest.raises(ValueError):
        RoutinesConfig(agy_archive_after_days=14, agy_delete_after_days=7)

    rep = HousekeepingReport()
    assert rep.dry_run is False and rep.bytes_reclaimed == 0 and rep.deleted_cli_logs == 0
    assert rep.archived_conversation_ids == [] and rep.deleted_conversation_ids == []
    assert rep.purged_orphan_ids == [] and rep.deleted_old_agy_binaries == []
    assert rep.pruned_worktrees == [] and rep.pruned_drive_cache_entries == 0
    with pytest.raises(ValidationError):
        rep.bytes_reclaimed = 42


def test_cognitive_triage_schema_prompt_and_directive_parsing() -> None:
    """Verify schema fields, drive_candidates prompt injection, and directive sanitization."""
    from alfred.services.agy_triage_parser import (
        COGNITIVE_TRIAGE_SCHEMA,
        build_cognitive_triage_prompt,
        parse_triage_directives,
    )

    props: dict[str, Any] = COGNITIVE_TRIAGE_SCHEMA["properties"]  # type: ignore[assignment]
    assert "draft_drive_attachments" in props and "draft_cc" in props
    assert props["draft_cc"] == {"type": "array", "items": {"type": "string"}}
    drv_items = props["draft_drive_attachments"]["items"]
    assert {"drive_file_id", "attachment_name"} <= set(drv_items["properties"])
    assert COGNITIVE_TRIAGE_SCHEMA["required"] == ["output_type", "reason"]

    unwrapped: dict[str, object] = {
        "output_type": "DRAFT_REPLY", "reason": "Attach requested lease",
        "draft_drive_attachments": [
            {"drive_file_id": " `drv_1\u200b` ", "attachment_name": "../Bail_Signé.pdf"},
            {"drive_file_id": "drv_1", "attachment_name": "Duplicate_Ignored.pdf"},
            {"drive_file_id": "drv_2"},
            {"drive_file_id": "../escape_id"},
            {"drive_file_id": "   "},
        ],
        "draft_cc": [
            "Alice Counsel <ALICE@Example.COM>", "alice@example.com", "bob@example.org",
            "not-an-email", "bad@example.com\r\nBcc: spy@example.com",
        ],
    }
    directives = parse_triage_directives(unwrapped, available_filenames=())
    assert [(d.drive_file_id, d.attachment_name) for d in directives.draft_drive_attachments] == [
        ("drv_1", "Bail_Signé.pdf"), ("drv_2", ""),
    ]
    assert directives.draft_cc == ["alice@example.com", "bob@example.org"]

    msg = EmailMessage(
        message_id="m_p1", thread_id="th_p1", sender="alice@example.com", subject="Bail 2026"
    )
    cand_block = "- `drv_lease_1`: `/02_Assets/Bail_2026.pdf`"
    assert "drv_lease_1" in build_cognitive_triage_prompt(msg, [], drive_candidates=cand_block)
    tpl_prompt = build_cognitive_triage_prompt(
        msg, [], paths=AlfredPaths.from_env(WORKTREE_ROOT), drive_candidates=cand_block
    )
    assert "drv_lease_1" in tpl_prompt


def test_draft_composer_explicit_reply_headers_and_name_overrides(tmp_path: Path) -> None:
    """Verify explicit in_reply_to/references skip thread fetch and name overrides map cleanly."""
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    paths, store, drive_cli, gmail_cli, settings = _build_composer_fixture(tmp_path)
    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    gmail_svc.get_thread_messages = MagicMock(  # type: ignore[method-assign]
        side_effect=AssertionError("get_thread_messages must not run when headers are provided")
    )
    composer = GmailDraftComposerService(
        settings, gmail_svc, DriveService(paths, settings, store, drive_client=drive_cli)
    )
    res = composer.compose_draft(
        "counsel@example.com", "Re: Dossier 2026", "Bonjour, voici les documents.",
        thread_id="th_explicit_1", drive_file_ids=["bin_pdf", "doc_1"],
        in_reply_to="<msg-parent@example.com>",
        references="<msg-root@example.com> <msg-parent@example.com>",
        attachment_name_overrides={"doc_1": "Synthese_Validée.pdf"},
    )
    assert [a.filename for a in res.attachments] == ["Contrat_2026.pdf", "Synthese_Validée.pdf"]
    create_call = gmail_cli.users.return_value.drafts.return_value.create.call_args
    mime = _decode_mime(str(create_call.kwargs["body"]["message"]["raw"]))
    assert mime["In-Reply-To"] == "<msg-parent@example.com>"
    assert mime["References"] == "<msg-root@example.com> <msg-parent@example.com>"

    with pytest.raises(ValueError):
        composer.compose_draft(
            "counsel@example.com", "Subj", "Body", drive_file_ids=["bin_pdf"],
            attachment_names=["   "],
        )


def test_inbox_draft_materializer_helpers_and_drive_candidates(tmp_path: Path) -> None:
    """Verify Drive candidate lookup, replyable correspondent check, and safe Cc filtering."""
    from alfred.services.inbox_draft_materializer import (
        collect_triage_drive_candidates,
        filter_safe_draft_cc,
        is_replyable_for_auto_draft,
    )

    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    settings = AlfredSettings(security=SecurityConfig(protected_signature_drive_ids=["vault_s1"]))
    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_1", entries={
        "fld_a": DriveEntry(file_id="fld_a", name="Immo", mime_type=FOLDER_MIME, is_folder=True),
        "drv_bail": DriveEntry(
            file_id="drv_bail", name="Contrat_Immobilier_2026.pdf",
            mime_type="application/pdf", path="/Immo/Contrat_Immobilier_2026.pdf",
        ),
        "drv_tr": DriveEntry(
            file_id="drv_tr", name="Contrat_Immobilier_Old.pdf",
            mime_type="application/pdf", trashed=True,
        ),
        "vault_s1": DriveEntry(
            file_id="vault_s1", name="Contrat_Immobilier_Sig.pdf", mime_type="application/pdf"
        ),
    }))
    drive_svc = DriveService(paths, settings, store, drive_client=MagicMock())
    doc = KnowledgeDocument(
        frontmatter=FrontmatterSchema(
            id="immo_1", title="Real Estate", domain="patrimoine", summary="Active leases",
            drive_source_ids=["drv_bail", "vault_s1"],
        ),
        body="Lease summary", file_name="02_immo.md",
    )
    msg = EmailMessage(
        message_id="m_1", thread_id="th_1", sender="Alice <alice@example.com>",
        subject="Question contrat immobilier", body_text="Pouvez-vous transmettre le contrat ?",
    )
    cands = collect_triage_drive_candidates(msg, [doc], drive_svc, frozenset({"question"}))
    assert "drv_bail" in cands and "vault_s1" not in cands
    assert "drv_tr" not in cands and "fld_a" not in cands

    assert is_replyable_for_auto_draft(msg, False, False, "Alice <alice@example.com>") is True
    for s_flag, so_flag, rcpt in (
        (True, False, "alice@example.com"),
        (False, True, "alice@example.com"),
        (False, False, "noreply@example.com"),
    ):
        assert is_replyable_for_auto_draft(msg, s_flag, so_flag, rcpt) is False
    bulk = msg.model_copy(update={"headers": {"List-Unsubscribe": "<https://portal.example/u>"}})
    assert is_replyable_for_auto_draft(bulk, False, False, "news@portal.example") is False

    safe_cc = filter_safe_draft_cc(
        ["Bob <BOB@Example.ORG>", "alice@example.com", "me@my-domain.example", "noreply@ex.org"],
        pinned_recipient="Alice <alice@example.com>",
        blocked_addresses=frozenset({"me@my-domain.example"}),
    )
    assert safe_cc == ["bob@example.org"]


def test_materialize_v1_gmail_draft_multipart_plain_and_disabled(tmp_path: Path) -> None:
    """Verify materialize_v1_gmail_draft handles plain, multipart Drive+Cc, and disabled flags."""
    paths, store, drive_cli, gmail_cli, settings = _build_composer_fixture(tmp_path)
    from alfred.domain.attachment_models import (
        CognitiveTriageDirectives,
        DraftDriveAttachmentTarget,
    )
    from alfred.services.gmail_draft_composer_service import GmailDraftComposerService

    gmail_svc = GmailService(paths, settings, gmail_client=gmail_cli)
    composer = GmailDraftComposerService(
        settings, gmail_svc, DriveService(paths, settings, store, drive_client=drive_cli)
    )
    from alfred.services.inbox_draft_materializer import materialize_v1_gmail_draft

    msg = EmailMessage(
        message_id="m_mat", thread_id="th_mat", sender="alice@example.com",
        subject="Quarterly Report", headers={"message-id": "<m_mat@example.com>"},
    )
    plain_id, _, plain_atts, plain_warn = materialize_v1_gmail_draft(
        settings, gmail_svc, msg, "alice@example.com", "Plain.", CognitiveTriageDirectives()
    )
    assert plain_id == "dr_u_1" and plain_atts == [] and plain_warn == ""

    directives = CognitiveTriageDirectives(
        draft_drive_attachments=[
            DraftDriveAttachmentTarget(drive_file_id="doc_1", attachment_name="Synthese.pdf")
        ],
        draft_cc=["bob@example.org", "office@my-domain.example"],
    )
    draft_id, body, atts, warn = materialize_v1_gmail_draft(
        settings, gmail_svc, msg, "alice@example.com", "Here is the report.", directives,
        draft_composer=composer, blocked_cc_addresses=frozenset({"office@my-domain.example"}),
    )
    assert draft_id == "dr_u_1" and body == "Here is the report." and warn == ""
    assert len(atts) == 1 and atts[0].filename == "Synthese.pdf"

    disabled_cfg = settings.model_copy(
        update={"features": FeatureFlagsConfig(gmail_drafts_and_send=False)}
    )
    dis_id, _, dis_atts, dis_warn = materialize_v1_gmail_draft(
        disabled_cfg, gmail_svc, msg, "alice@example.com", "Body", CognitiveTriageDirectives()
    )
    assert dis_id == "SKIPPED_DISABLED" and dis_atts == [] and dis_warn == ""


def test_archive_store_preserve_db_mtime_and_default_behavior(tmp_path: Path) -> None:
    """Verify preserve_db_mtime=True keeps historical .db mtime while default touches mtime."""
    agy_dir = tmp_path / "agy"
    _seed_housekeeping_db(agy_dir)
    old_dt = datetime.now(UTC).replace(microsecond=0) - timedelta(days=12)
    c_keep, c_touch = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    db_keep = _insert_conv_fixture(agy_dir, c_keep, "Keep Mtime", old_dt)
    db_touch = _insert_conv_fixture(agy_dir, c_touch, "Touch Mtime", old_dt)
    orig_ns = db_keep.stat().st_mtime_ns

    store = AgyArchiveStore(agy_dir)
    pb = store.archive_conversation(
        c_keep, title="Keep Mtime", archived_at_iso="2026-12-04T10:00:00Z", preserve_db_mtime=True
    )
    assert pb is not None and "archived:true" in pb.read_text(encoding="utf-8")
    assert db_keep.stat().st_mtime_ns == orig_ns
    store.set_conversation_title(c_keep, "Renamed", archived=True, preserve_db_mtime=True)
    assert db_keep.stat().st_mtime_ns == orig_ns
    store.archive_conversation(c_touch, title="Touch Mtime")
    assert db_touch.stat().st_mtime_ns > orig_ns


def test_housekeeping_unit_archives_7d_and_deletes_90d_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify AgyHousekeepingService archives >7d idle sessions and deletes >90d trees."""
    from alfred.services.agy_housekeeping_service import AgyHousekeepingService

    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    ref_now = datetime.now(UTC).replace(microsecond=0)
    paths, settings = AlfredPaths.from_env(tmp_path), AlfredSettings()
    store, agy_dir, bin_dir = StateStore(paths), tmp_path / "agy_data", tmp_path / "local_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    _seed_housekeeping_db(agy_dir)

    c_fresh = "aaaaaaaa-0000-0000-0000-000000000001"
    c_arch = "aaaaaaaa-0000-0000-0000-000000000002"
    c_del_p = "aaaaaaaa-0000-0000-0000-000000000003"
    c_del_c = "aaaaaaaa-0000-0000-0000-000000000004"
    _insert_conv_fixture(agy_dir, c_fresh, "Recent Active", ref_now - timedelta(days=2))
    db_arch = _insert_conv_fixture(agy_dir, c_arch, "Ten Days Idle", ref_now - timedelta(days=10))
    arch_mtime_before = db_arch.stat().st_mtime_ns
    _insert_conv_fixture(agy_dir, c_del_p, "Old Root", ref_now - timedelta(days=100))
    _insert_conv_fixture(agy_dir, c_del_c, "Sub", ref_now - timedelta(days=95), parent_id=c_del_p)
    plan_dir = paths.state_dir / "plans" / c_del_p
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "implementation_plan.md").write_text("# Old Plan\n", encoding="utf-8")
    rec_a = ActiveSessionRecord(session_id=c_arch, workspace="alfred-inbox", status="ACTIVE")
    rec_d = ActiveSessionRecord(session_id=c_del_p, workspace="alfred-life", status="ARCHIVED")
    store.conversations.save(
        store.conversations.load().model_copy(update={"sessions": {c_arch: rec_a, c_del_p: rec_d}})
    )
    agy = AgySessionManager(paths, settings, store, antigravity_data_dir=agy_dir)
    hk = AgyHousekeepingService(
        paths, settings, store, agy_manager=agy, agy_data_dir=agy_dir, local_bin_dir=bin_dir
    )
    rep = hk.run_housekeeping(dry_run=False, now=ref_now)

    assert rep.archived_conversation_ids == [c_arch]
    assert db_arch.stat().st_mtime_ns == arch_mtime_before
    assert "archived:true" in (agy_dir / "annotations" / f"{c_arch}.pbtxt").read_text("utf-8")
    assert set(rep.deleted_conversation_ids) == {c_del_p, c_del_c}
    assert not (agy_dir / "conversations" / f"{c_del_p}.db").exists()
    assert not (agy_dir / "brain" / c_del_c).exists() and not plan_dir.exists()
    assert c_del_p not in store.conversations.load().sessions
    assert store.conversations.load().sessions[c_arch].status == "ARCHIVED"
    assert agy.daemon_sync.load_state().pending is True and rep.bytes_reclaimed > 0


def test_housekeeping_unit_prunes_logs_binaries_and_drive_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify AgyHousekeepingService prunes stale CLI logs, old binaries, and Drive cache."""
    from alfred.services.agy_housekeeping_service import AgyHousekeepingService

    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    ref_now = datetime.now(UTC).replace(microsecond=0)
    paths, settings = AlfredPaths.from_env(tmp_path), AlfredSettings()
    store, agy_dir, bin_dir = StateStore(paths), tmp_path / "agy_data", tmp_path / "local_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    _seed_housekeeping_db(agy_dir)

    active_log, stale_log = agy_dir / "log" / "cli-active.log", agy_dir / "log" / "cli-2026-01.log"
    active_log.write_text("active log", encoding="utf-8")
    stale_log.write_text("expired log", encoding="utf-8")
    _set_mtime(active_log, ref_now - timedelta(days=30))
    _set_mtime(stale_log, ref_now - timedelta(days=20))
    (agy_dir / "log" / "cli.log").symlink_to(active_log)

    (bin_dir / "agy").write_bytes(b"current-binary")
    _set_mtime(bin_dir / "agy", ref_now - timedelta(days=10))
    old_bin, fresh_bin = bin_dir / "agy.1700001.old", bin_dir / "agy.1700002.old"
    old_bin.write_bytes(b"old-binary-payload")
    fresh_bin.write_bytes(b"fresh-binary")
    _set_mtime(old_bin, ref_now - timedelta(hours=3))
    _set_mtime(fresh_bin, ref_now - timedelta(minutes=15))

    store.drive_read_cache.save(DriveReadCache(items={
        fid: DriveCachedContent(file_id=fid, modified_time="t1", extraction_method="pdf", text=fid)
        for fid in ("f_live", "f_trash", "f_gone")
    }))
    hk = AgyHousekeepingService(paths, settings, store, agy_data_dir=agy_dir, local_bin_dir=bin_dir)
    uninit_rep = hk.run_housekeeping(dry_run=False, now=ref_now)
    assert uninit_rep.pruned_drive_cache_entries == 0
    assert len(store.drive_read_cache.load().items) == 3

    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_init", entries={
        "f_live": DriveEntry(file_id="f_live", name="live.pdf", mime_type="application/pdf"),
        "f_trash": DriveEntry(
            file_id="f_trash", name="trash.pdf", mime_type="application/pdf", trashed=True
        ),
    }))
    rep = hk.run_housekeeping(dry_run=False, now=ref_now)
    assert uninit_rep.deleted_cli_logs == 1 and not stale_log.exists() and active_log.exists()
    assert uninit_rep.deleted_old_agy_binaries == ["agy.1700001.old"]
    assert not old_bin.exists() and fresh_bin.exists() and (bin_dir / "agy").exists()
    assert rep.pruned_drive_cache_entries == 2
    assert list(store.drive_read_cache.load().items) == ["f_live"]
