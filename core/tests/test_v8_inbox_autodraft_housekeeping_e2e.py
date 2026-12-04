"""End-to-end CLI tests for inbox v1 auto-draft, 404 send-draft, and housekeeping worktrees."""

from __future__ import annotations

import base64
import email
import email.policy
import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage as ParsedEmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from alfred.domain.models import (
    AlfredPaths,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    DriveReadCache,
    GoogleSyncBookmarks,
)
from alfred.main import main
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.google_auth import GoogleOAuthService


def _b64u(raw: bytes) -> str:
    """Encode raw bytes into unpadded URL-safe base64 ASCII."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_mime(raw_b64: str) -> ParsedEmailMessage:
    """Decode URL-safe base64 RFC 2822 bytes into a stdlib EmailMessage."""
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)
    assert isinstance(msg, ParsedEmailMessage)
    return msg


def _set_mtime(target: Path, dt: datetime) -> None:
    """Set access and modification timestamps on a file or directory."""
    stamp = dt.timestamp()
    os.utime(target, (stamp, stamp))


class _Http404Error(Exception):
    """Fake Google API HTTP 404 error when draft was already sent in Gmail UI."""

    def __init__(self) -> None:
        """Attach status_code=404 for is_http_404 detection."""
        super().__init__("Draft not found")
        self.status_code = 404


class _Exec:
    """Wrap an in-memory value behind a Google discovery execute method."""

    def __init__(self, payload: Any) -> None:
        """Store payload or exception."""
        self._payload = payload

    def execute(self) -> Any:
        """Return payload or raise exception."""
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class _E2EGmailState:
    """Stateful in-memory Gmail v1 double supporting history, drafts, star, and archive."""

    def __init__(self) -> None:
        """Initialize inbox message, labels, drafts store, and sent list."""
        self.seq = 0
        self.drafts_store: dict[str, dict[str, Any]] = {}
        self.sent_messages: list[dict[str, Any]] = []
        self.thread_labels: dict[str, set[str]] = {"th_e2e_1": {"INBOX", "UNREAD"}}
        self.msg_labels: dict[str, set[str]] = {"m_e2e_1": {"INBOX", "UNREAD"}}
        self.raw_msg: dict[str, Any] = {
            "id": "m_e2e_1", "threadId": "th_e2e_1", "labelIds": ["INBOX", "UNREAD"],
            "snippet": "Action requise sur le bail",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Maître <counsel@example.com>"},
                    {"name": "To", "value": "chief@my-domain.example"},
                    {"name": "Subject", "value": "Action requise : bail 2026"},
                    {"name": "Message-ID", "value": "<m-e2e-1@example.com>"},
                ],
                "body": {
                    "data": _b64u(b"Merci de valider le virement et renvoyer le bail.")
                },
            },
        }

    def _bind_drafts(self, drafts: MagicMock) -> None:
        """Bind create, get, update, and send handlers onto a mocked drafts resource."""
        st = self

        def _create(**kw: Any) -> _Exec:
            """Store composed draft in memory."""
            st.seq += 1
            did = f"dr_e2e_{st.seq}"
            msg = dict(kw["body"].get("message", {}))
            rec = {"id": did, "message": {"id": f"md_{st.seq}", "threadId": "th_e2e_1", **msg}}
            st.drafts_store[did] = rec
            return _Exec(dict(rec))

        def _send(**kw: Any) -> _Exec:
            """Send draft or raise HTTP 404 when missing."""
            did = str(kw["body"]["id"])
            if did not in st.drafts_store:
                return _Exec(_Http404Error())
            snap = dict(st.drafts_store.pop(did)["message"])
            st.sent_messages.append(snap)
            return _Exec({"id": f"sent_{did}", "threadId": "th_e2e_1"})

        drafts.create.side_effect = _create
        drafts.get.side_effect = lambda **kw: _Exec(
            dict(st.drafts_store[str(kw["id"])])
            if str(kw["id"]) in st.drafts_store else _Http404Error()
        )
        drafts.update.side_effect = lambda **kw: (
            st.drafts_store[str(kw["id"])]["message"].update(kw["body"].get("message", {})),
            _Exec(dict(st.drafts_store[str(kw["id"])])),
        )[1]
        drafts.send.side_effect = _send

    def users(self) -> Any:
        """Build discovery-compatible users resource bound to this state."""
        st = self
        users = MagicMock()
        users.getProfile.return_value = _Exec({"emailAddress": "owner@my-domain.example"})
        users.settings.return_value.sendAs.return_value.list.return_value = _Exec({
            "sendAs": [{"sendAsEmail": "chief@my-domain.example", "isPrimary": False}]
        })
        users.history.return_value.list.return_value = _Exec({
            "historyId": "201",
            "history": [{"messagesAdded": [{"message": {"id": "m_e2e_1", "labelIds": ["INBOX"]}}]}],
        })
        users.messages.return_value.get.return_value = _Exec(st.raw_msg)

        def _mod_msg(**kw: Any) -> _Exec:
            """Apply addLabelIds/removeLabelIds to message and thread labels."""
            mid = str(kw["id"])
            add = {str(x) for x in kw["body"].get("addLabelIds", [])}
            rem = {str(x) for x in kw["body"].get("removeLabelIds", [])}
            st.msg_labels[mid] = (st.msg_labels.get(mid, set()) | add) - rem
            st.thread_labels["th_e2e_1"] = (st.thread_labels["th_e2e_1"] | add) - rem
            return _Exec({"id": mid})

        def _mod_thread(**kw: Any) -> _Exec:
            """Apply removeLabelIds to target thread label set."""
            tid = str(kw["id"])
            rem = {str(x) for x in kw["body"].get("removeLabelIds", [])}
            st.thread_labels[tid] = st.thread_labels.get(tid, set()) - rem
            return _Exec({"id": tid})

        users.messages.return_value.modify.side_effect = _mod_msg
        users.threads.return_value.modify.side_effect = _mod_thread
        users.threads.return_value.get.return_value = _Exec({
            "id": "th_e2e_1", "messages": [st.raw_msg]
        })
        st._bind_drafts(users.drafts.return_value)
        return users


def _wire_e2e_inbox_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pdf_bytes: bytes
) -> _E2EGmailState:
    """Configure settings.yaml, bookmarks, Drive/Gmail mocks, and cognitive agy runner."""
    paths, store = AlfredPaths.from_env(tmp_path), StateStore(AlfredPaths.from_env(tmp_path))
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    paths.settings_path.write_text(yaml.safe_dump({
        "archive_processed_emails_by_default": True,
        "antigravity": {"sync_daemon_on_changes": False},
        "identity": {
            "default_send_as_email": "chief@my-domain.example",
            "default_send_as_display_name": "Cabinet Familial",
        },
        "workspace_mcp": {"mode": "rest_only"},
    }), encoding="utf-8")
    store.bookmarks.save(GoogleSyncBookmarks(gmail_history_id="200"))
    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_e2e", entries={
        "drv_lease_pdf": DriveEntry(
            file_id="drv_lease_pdf", name="Bail_Original.pdf", mime_type="application/pdf"
        ),
    }))
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    gmail_state, drive_cli = _E2EGmailState(), MagicMock()
    drive_cli.files.return_value.get.return_value = _Exec({
        "id": "drv_lease_pdf", "name": "Bail_Original.pdf", "mimeType": "application/pdf",
        "parents": [], "trashed": False, "size": str(len(pdf_bytes)),
    })
    drive_cli.files.return_value.get_media.return_value = _Exec(pdf_bytes)
    monkeypatch.setattr(GoogleOAuthService, "load_credentials", lambda self: MagicMock())
    monkeypatch.setattr(
        GoogleOAuthService, "build_api_client",
        lambda self, name, _ver: gmail_state if name == "gmail" else drive_cli,
    )
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda name, _ver, credentials=None: drive_cli if name == "drive" else MagicMock(),
    )
    triage_out = json.dumps({"conversation_id": "conv-e2e-cls", "structured_output": {
        "output_type": "USER_ACTION_REQUIRED", "reason": "Validate transfer and send lease",
        "draft_body": "Bonjour Maître,\nLe virement est validé, voici le bail ci-joint.",
        "research_brief": ["Validate wire transfer", "Send prepared v1 draft"],
        "draft_drive_attachments": [
            {"drive_file_id": "drv_lease_pdf", "attachment_name": "Bail_2026.pdf"}
        ],
    }})
    monkeypatch.setattr(AgySessionManager, "_locate_agy_binary", lambda self: "/usr/bin/agy")
    monkeypatch.setattr(
        AgySessionManager, "_run_agy_command",
        lambda self, cmd, cwd=None, timeout=180: subprocess.CompletedProcess(
            cmd, 0, triage_out, ""
        ),
    )
    return gmail_state


def test_e2e_poll_inbox_cognitive_autodraft_with_drive_attachment_and_send_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify E2E poll-inbox pre-creates multipart v1 draft for USER_ACTION_REQUIRED -> send."""
    pdf_bytes = b"%PDF-1.7-e2e-lease-binary"
    gmail_state = _wire_e2e_inbox_env(tmp_path, monkeypatch, pdf_bytes)

    assert main(["poll-inbox", "--cognitive-agy"]) == 0
    decisions = json.loads(capsys.readouterr().out)
    assert len(decisions) == 1
    dec = decisions[0]
    assert dec["output_type"] == "USER_ACTION_REQUIRED" and dec["starred"] is True
    assert dec["draft_id"] == "dr_e2e_1"
    assert [a["filename"] for a in dec["draft_attachments"]] == ["Bail_2026.pdf"]
    assert "alfred send-draft --draft-id dr_e2e_1 --thread-id th_e2e_1 --unstar" in (
        dec["implementation_plan_markdown"]
    )
    assert "STARRED" in gmail_state.thread_labels["th_e2e_1"]

    assert main([
        "send-draft", "--draft-id", "dr_e2e_1", "--thread-id", "th_e2e_1", "--unstar"
    ]) == 0
    send_out = json.loads(capsys.readouterr().out)
    assert send_out["sent_message_id"] == "sent_dr_e2e_1" and send_out["thread_archived"] is True
    assert gmail_state.thread_labels["th_e2e_1"].isdisjoint({"INBOX", "UNREAD", "STARRED"})

    sent_mime = _decode_mime(str(gmail_state.sent_messages[0]["raw"]))
    assert sent_mime["From"] == "Cabinet Familial <chief@my-domain.example>"
    atts = list(sent_mime.iter_attachments())
    assert len(atts) == 1 and atts[0].get_filename() == "Bail_2026.pdf"
    assert atts[0].get_payload(decode=True) == pdf_bytes


def test_e2e_poll_inbox_and_send_draft_when_user_already_sent_in_gmail_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify E2E send-draft exits 0 and archives thread when draft was already sent in Gmail UI."""
    gmail_state = _wire_e2e_inbox_env(tmp_path, monkeypatch, b"%PDF-1.7")
    assert main(["poll-inbox", "--cognitive-agy"]) == 0
    _ = capsys.readouterr()
    gmail_state.drafts_store.clear()

    assert main([
        "send-draft", "--draft-id", "dr_e2e_1", "--thread-id", "th_e2e_1", "--unstar"
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["already_sent_or_missing"] is True and out["thread_archived"] is True
    assert gmail_state.thread_labels["th_e2e_1"].isdisjoint({"INBOX", "UNREAD", "STARRED"})


def _git(cwd: Path, *args: str) -> None:
    """Run a deterministic git command inside cwd with synthetic author identity."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot", "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Test Bot", "GIT_COMMITTER_EMAIL": "bot@example.com",
    }
    res = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, f"git {args} failed: {res.stderr}"


def _setup_git_worktrees(repo_dir: Path, ref_now: datetime) -> dict[str, Path]:
    """Initialize main git repo and create merged, unmerged, dirty, and fresh worktrees."""
    _git(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "Initial commit")

    wt_root = repo_dir / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    specs = {
        "wt-merged-old": ref_now - timedelta(hours=36),
        "wt-unmerged-old": ref_now - timedelta(hours=36),
        "wt-dirty-old": ref_now - timedelta(hours=36),
        "wt-merged-fresh": ref_now - timedelta(hours=2),
    }
    created: dict[str, Path] = {}
    for slug, dt in specs.items():
        wt_path = wt_root / slug
        _git(repo_dir, "worktree", "add", "-b", f"evolve/{slug}", str(wt_path), "main")
        created[slug] = wt_path
        if slug == "wt-unmerged-old":
            (wt_path / "feature.txt").write_text("unmerged work\n", encoding="utf-8")
            _git(wt_path, "add", "feature.txt")
            _git(wt_path, "commit", "-m", "Unmerged commit")
        elif slug == "wt-dirty-old":
            (wt_path / "dirty.txt").write_text("untracked\n", encoding="utf-8")
        for child in (wt_path / ".git", wt_path):
            _set_mtime(child, dt)
    return created


def _seed_e2e_housekeeping_state(tmp_path: Path, ref_now: datetime) -> tuple[str, str, str]:
    """Seed Antigravity SQLite, orphans, logs, old binaries, and Drive read cache."""
    agy_dir = tmp_path / ".gemini" / "antigravity-cli"
    for sub in ("conversations", "annotations", "brain", "log"):
        (agy_dir / sub).mkdir(parents=True, exist_ok=True)
    c_arch = "10101010-1111-2222-3333-444444444444"
    c_del = "20202020-1111-2222-3333-444444444444"
    c_orph = "30303030-1111-2222-3333-444444444444"
    conn = sqlite3.connect(agy_dir / "conversation_summaries.db")
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
        "project_id TEXT, title TEXT, status TEXT, not_fully_idle INTEGER, "
        "parent_conversation_id TEXT DEFAULT '')"
    )
    for cid, title in ((c_arch, "Idle 12d"), (c_del, "Expired 95d")):
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 'alfred-life', ?, "
            "'CASCADE_RUN_STATUS_IDLE', 0, '')",
            (cid, title),
        )
    conn.commit()
    conn.close()

    for cid, days in ((c_arch, 12), (c_del, 95), (c_orph, 2)):
        db_f = agy_dir / "conversations" / f"{cid}.db"
        db_f.write_bytes(b"sqlite-data")
        b_dir = agy_dir / "brain" / cid
        b_dir.mkdir(parents=True, exist_ok=True)
        (b_dir / "note.md").write_text("note", encoding="utf-8")
        for p in (b_dir / "note.md", b_dir, db_f):
            _set_mtime(p, ref_now - timedelta(days=days))

    media_dir = agy_dir / "brain" / "tempmediaStorage"
    media_dir.mkdir(parents=True, exist_ok=True)
    _set_mtime(media_dir, ref_now - timedelta(days=30))

    active_log = agy_dir / "log" / "cli-keep.log"
    old_log = agy_dir / "log" / "cli-drop.log"
    active_log.write_text("keep", encoding="utf-8")
    old_log.write_text("drop", encoding="utf-8")
    _set_mtime(active_log, ref_now - timedelta(days=25))
    _set_mtime(old_log, ref_now - timedelta(days=20))
    (agy_dir / "log" / "cli.log").symlink_to(active_log)

    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    old_bin = bin_dir / "agy.404.old"
    old_bin.write_bytes(b"old-bin")
    _set_mtime(old_bin, ref_now - timedelta(hours=2))

    store = StateStore(AlfredPaths.from_env(tmp_path))
    store.drive_index.save(DriveMetadataIndex(start_page_token="tok_hk", entries={}))
    store.drive_read_cache.save(DriveReadCache(items={
        "gone_1": DriveCachedContent(
            file_id="gone_1", modified_time="t1", extraction_method="pdf", text="stale"
        )
    }))
    return c_arch, c_del, c_orph


def test_e2e_cli_housekeeping_dry_run_then_live_with_merged_git_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI 'alfred housekeeping --dry-run' mutates nothing, then live run cleans safely."""
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = AlfredPaths.from_env(tmp_path)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    paths.settings_path.write_text(
        yaml.safe_dump({"antigravity": {"sync_daemon_on_changes": False}}), encoding="utf-8"
    )
    ref_now = datetime.now(UTC).replace(microsecond=0)
    wts = _setup_git_worktrees(tmp_path, ref_now)
    c_arch, c_del, c_orph = _seed_e2e_housekeeping_state(tmp_path, ref_now)
    agy_dir = tmp_path / ".gemini" / "antigravity-cli"

    assert main(["housekeeping", "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["archived_conversation_ids"] == [c_arch]
    assert dry["deleted_conversation_ids"] == [c_del]
    assert dry["purged_orphan_ids"] == [c_orph]
    assert dry["deleted_cli_logs"] == 1
    assert dry["deleted_old_agy_binaries"] == ["agy.404.old"]
    assert dry["pruned_worktrees"] == ["wt-merged-old"]
    assert dry["pruned_drive_cache_entries"] == 1 and dry["bytes_reclaimed"] > 0
    assert wts["wt-merged-old"].is_dir()
    assert (agy_dir / "conversations" / f"{c_del}.db").is_file()
    assert not (agy_dir / "annotations" / f"{c_arch}.pbtxt").exists()

    assert main(["housekeeping"]) == 0
    live = json.loads(capsys.readouterr().out)
    assert live["dry_run"] is False and live["pruned_worktrees"] == ["wt-merged-old"]
    assert not wts["wt-merged-old"].exists()
    assert wts["wt-unmerged-old"].is_dir() and wts["wt-dirty-old"].is_dir()
    assert wts["wt-merged-fresh"].is_dir()
    assert (agy_dir / "annotations" / f"{c_arch}.pbtxt").is_file()
    assert not (agy_dir / "conversations" / f"{c_del}.db").exists()
    assert not (agy_dir / "brain" / c_orph).exists()
    assert (agy_dir / "brain" / "tempmediaStorage").is_dir()
    assert (agy_dir / "log" / "cli-keep.log").is_file()


def test_e2e_housekeeping_prunes_squash_merged_worktree_and_keeps_unmerged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify squash-merged worktrees ('git cherry' '-') are pruned after 24h while '+' stays."""
    from alfred.domain.models import AlfredSettings
    from alfred.services.agy_housekeeping_service import AgyHousekeepingService

    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    ref_now = datetime.now(UTC).replace(microsecond=0)
    old_dt = ref_now - timedelta(hours=36)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Main\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "Initial commit")

    wt_squash = repo_dir / "worktrees" / "wt-squash-old"
    wt_unmerged = repo_dir / "worktrees" / "wt-unmerged-old"
    _git(repo_dir, "worktree", "add", "-b", "evolve/wt-squash-old", str(wt_squash), "main")
    (wt_squash / "squash_feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(wt_squash, "add", "squash_feature.py")
    _git(wt_squash, "commit", "-m", "Feature branch commit")

    _git(repo_dir, "merge", "--squash", "evolve/wt-squash-old")
    _git(repo_dir, "commit", "-m", "Squash merge evolve/wt-squash-old")

    _git(repo_dir, "worktree", "add", "-b", "evolve/wt-unmerged-old", str(wt_unmerged), "main")
    (wt_unmerged / "pending.py").write_text("PENDING = 2\n", encoding="utf-8")
    _git(wt_unmerged, "add", "pending.py")
    _git(wt_unmerged, "commit", "-m", "Unmerged feature commit")

    sq_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=wt_squash, text=True
    ).strip()
    anc = subprocess.run(["git", "merge-base", "--is-ancestor", sq_head, "main"], cwd=repo_dir)
    assert anc.returncode != 0
    cherry_sq = subprocess.check_output(["git", "cherry", "main", sq_head], cwd=repo_dir, text=True)
    assert cherry_sq.strip().startswith("- ")

    for wt in (wt_squash, wt_unmerged):
        for p in (wt / ".git", wt):
            _set_mtime(p, old_dt)

    paths = AlfredPaths.from_env(repo_dir)
    hk = AgyHousekeepingService(
        paths, AlfredSettings(), StateStore(paths),
        agy_data_dir=tmp_path / "agy_empty", local_bin_dir=tmp_path / "bin_empty",
    )
    rep = hk.run_housekeeping(dry_run=False, now=ref_now)
    assert rep.pruned_worktrees == ["wt-squash-old"]
    assert not wt_squash.exists() and wt_unmerged.is_dir()
