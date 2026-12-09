"""Functional integration tests for Drive upload anti-loop, index sync, CLI, and hooks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from google.auth.exceptions import RefreshError
from googleapiclient.http import MediaIoBaseUpload

from alfred.controllers.app_factory import build_cli_controller
from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    DriveReadCache,
)
from alfred.repositories.state_store import StateStore
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.drive_governance_service import DriveGovernanceService
from alfred.services.drive_service import FOLDER_MIME, DriveService
from alfred.services.drive_watcher_service import DriveWatcherService
from alfred.services.knowledge_service import KnowledgeService

_QUOTED_LIT_RE = re.compile(r"'((?:\\.|[^'])*)'")


def _extract_q_terms(query: str) -> list[str]:
    """Decode single-quoted Drive query string literals handling escaped quotes."""
    return [t.replace("\\'", "'").replace("\\\\", "\\") for t in _QUOTED_LIT_RE.findall(query)]


class _ExecBox:
    """Wrap an in-memory API response or exception behind execute."""

    def __init__(self, payload: Any) -> None:
        """Store payload or exception instance."""
        self._payload = payload

    def execute(self) -> Any:
        """Return stored payload or raise stored exception."""
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class _StatefulDriveFiles:
    """In-memory Drive files resource feeding changes_queue for watcher tests."""

    def __init__(self, client: _StatefulDriveClient) -> None:
        """Bind files resource to parent client."""
        self._c = client

    def get(self, **kwargs: Any) -> _ExecBox:
        """Return metadata dict for fileId."""
        return _ExecBox(dict(self._c.items[str(kwargs["fileId"])]))

    def get_media(self, **kwargs: Any) -> _ExecBox:
        """Return raw bytes for fileId and record read call."""
        fid = str(kwargs["fileId"])
        self._c.read_calls.append(fid)
        return _ExecBox(self._c.contents.get(fid, b""))

    def list(self, **kwargs: Any) -> _ExecBox:
        """Evaluate parent/name/mime/trashed Drive query filters."""
        q = str(kwargs.get("q", ""))
        p_tok = _extract_q_terms(q.split(" in parents", 1)[0])[-1] if " in parents" in q else None
        n_tok = _extract_q_terms(q.split("name = ", 1)[1])[0] if "name = '" in q else None
        matched: list[dict[str, Any]] = []
        for item in self._c.items.values():
            if "trashed = false" in q and item.get("trashed"):
                continue
            if f"mimeType != '{FOLDER_MIME}'" in q and item.get("mimeType") == FOLDER_MIME:
                continue
            if p_tok is not None and p_tok not in item.get("parents", []):
                continue
            if n_tok is not None and item.get("name") != n_tok:
                continue
            matched.append(dict(item))
        return _ExecBox({"files": matched})

    def create(self, **kwargs: Any) -> _ExecBox:
        """Create a Drive file, store content, and emit a Drive change event."""
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        fid = f"drv_fn_{self._c.seq}"
        raw = self._read_media(media)
        rec = {
            "id": fid, "name": str(body.get("name", fid)),
            "mimeType": str(body.get("mimeType", "application/octet-stream")),
            "parents": [str(p) for p in body.get("parents", [])],
            "modifiedTime": f"2026-12-09T12:{self._c.seq:02d}:00Z",
            "md5Checksum": f"md5_{self._c.seq}", "headRevisionId": f"rev_{self._c.seq}",
            "size": str(len(raw)), "ownedByMe": True, "shared": False, "trashed": False,
        }
        self._c.items[fid] = rec
        self._c.contents[fid] = raw
        self._c.changes_queue.append({"fileId": fid, "removed": False, "file": dict(rec)})
        return _ExecBox(dict(rec))

    def update(self, **kwargs: Any) -> _ExecBox:
        """Update an existing Drive file and emit a Drive change event."""
        fid = str(kwargs["fileId"])
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        cur = dict(self._c.items[fid])
        if "name" in body:
            cur["name"] = str(body["name"])
        raw = self._read_media(media)
        cur["modifiedTime"] = f"2026-12-09T13:{self._c.seq:02d}:00Z"
        cur["md5Checksum"] = f"md5_{self._c.seq}"
        cur["headRevisionId"] = f"rev_{self._c.seq}"
        if raw:
            cur["size"] = str(len(raw))
            self._c.contents[fid] = raw
        self._c.items[fid] = cur
        self._c.changes_queue.append({"fileId": fid, "removed": False, "file": dict(cur)})
        return _ExecBox(dict(cur))

    def _read_media(self, media: Any) -> bytes:
        """Read bytes from MediaIoBaseUpload."""
        if isinstance(media, MediaIoBaseUpload):
            return bytes(media.getbytes(0, int(media.size() or 0)))
        return b""


class _StatefulDriveChanges:
    """In-memory Drive changes resource draining queued delta events."""

    def __init__(self, client: _StatefulDriveClient) -> None:
        """Bind changes resource to parent client."""
        self._c = client

    def getStartPageToken(self, **_kw: Any) -> _ExecBox:  # noqa: N802
        """Return current Drive page token."""
        return _ExecBox({"startPageToken": self._c.page_token})

    def list(self, **kwargs: Any) -> _ExecBox:
        """Drain queued changes and advance page token."""
        assert kwargs.get("pageToken")
        batch = list(self._c.changes_queue)
        self._c.changes_queue.clear()
        self._c.token_seq += 1
        self._c.page_token = f"tok_{self._c.token_seq}"
        return _ExecBox({"changes": batch, "newStartPageToken": self._c.page_token})


class _StatefulDriveClient:
    """Stateful in-memory Drive API double connecting upload, read, and watcher flows."""

    def __init__(self) -> None:
        """Initialize file store, contents, and delta queue."""
        self.items: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.changes_queue: list[dict[str, Any]] = []
        self.read_calls: list[str] = []
        self.seq = 0
        self.token_seq = 1
        self.page_token = "tok_1"

    def files(self) -> _StatefulDriveFiles:
        """Return Drive files resource."""
        return _StatefulDriveFiles(self)

    def changes(self) -> _StatefulDriveChanges:
        """Return Drive changes resource."""
        return _StatefulDriveChanges(self)


def _refresh_err(message: str) -> BaseException:
    """Construct google.auth RefreshError cleanly under strict mypy."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _wire_watcher_and_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[
    StateStore, DriveService, Any, DriveWatcherService, MagicMock
]:
    """Wire shared DriveService, DriveUploadService, and DriveWatcherService."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    store = StateStore(paths)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(drive_knowledge_sync=True, drive_watcher=True),
        agy_sync_daemon_on_changes=False,
    )
    client = _StatefulDriveClient()
    client.items["fld_target_1"] = {
        "id": "fld_target_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
        "parents": [], "trashed": False,
    }
    store.drive_index.save(
        DriveMetadataIndex(
            start_page_token="tok_1",
            entries={
                "fld_target_1": DriveEntry(
                    file_id="fld_target_1", name="01_Admin", mime_type=FOLDER_MIME,
                    path="/01_Admin", is_folder=True,
                )
            },
            folder_count=1,
            file_count=0,
        )
    )
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    gov_svc = DriveGovernanceService(settings, store, drive_svc)
    know_svc = KnowledgeService(paths, settings, store)
    agy = AgySessionManager(paths, settings, store)
    cognitive_spy = MagicMock()
    watcher = DriveWatcherService(
        paths, settings, store, drive_svc, gov_svc, know_svc, agy, cognitive_fn=cognitive_spy
    )
    return store, drive_svc, up_svc, watcher, cognitive_spy


def test_functional_upload_then_drive_watcher_anti_loop_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify DriveUploadService self-mutations are skipped by DriveWatcherService Speed-1."""
    store, drive_svc, up_svc, watcher, cognitive_spy = _wire_watcher_and_upload(
        tmp_path, monkeypatch
    )
    local_txt = tmp_path / "uploads" / "Summary_2026.txt"
    local_txt.parent.mkdir(parents=True)
    local_txt.write_text("Initial note v1", encoding="utf-8")

    created = up_svc.upload_local_file(str(local_txt), "fld_target_1")
    report1 = watcher.collect_delta_report()
    assert report1.eligible_items == []
    assert report1.skipped_reasons.get(created.drive_file_id) == "SKIP_ALREADY_PROCESSED"
    assert watcher.poll_and_process() == []
    cognitive_spy.assert_not_called()

    store.drive_read_cache.save(
        DriveReadCache(
            items={
                created.drive_file_id: DriveCachedContent(
                    file_id=created.drive_file_id, modified_time="old",
                    extraction_method="raw_utf8", text="stale text",
                )
            }
        )
    )
    local_txt.write_text("Updated note v2", encoding="utf-8")
    updated = up_svc.upload_local_file(str(local_txt), "fld_target_1", overwrite=True)
    assert updated.updated is True
    assert drive_svc.read_file_text(created.drive_file_id) == "Updated note v2"
    report2 = watcher.collect_delta_report()
    assert report2.eligible_items == []
    assert report2.skipped_reasons.get(created.drive_file_id) == "SKIP_ALREADY_PROCESSED"


def test_functional_upload_atomic_drive_index_and_bilingual_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify atomic drive_index upsert preserves concurrent entries and enables search_index."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    store = StateStore(paths)
    store.drive_index.save(
        DriveMetadataIndex(
            start_page_token="tok_concurrent_9",
            entries={
                "fld_target_1": DriveEntry(
                    file_id="fld_target_1", name="01_Admin", mime_type=FOLDER_MIME,
                    path="/01_Admin", is_folder=True,
                ),
                "fld_other": DriveEntry(
                    file_id="fld_other", name="02_Finance", mime_type=FOLDER_MIME,
                    path="/02_Finance", is_folder=True,
                ),
                "doc_other": DriveEntry(
                    file_id="doc_other", name="Ledger_2025.pdf", mime_type="application/pdf",
                    parents=["fld_other"], path="/02_Finance/Ledger_2025.pdf",
                ),
            },
            folder_count=2,
            file_count=1,
        )
    )
    client = _StatefulDriveClient()
    client.items["fld_target_1"] = {
        "id": "fld_target_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
        "parents": [], "trashed": False,
    }
    drive_svc = DriveService(paths, AlfredSettings(), store, drive_client=client)
    up_svc = DriveUploadService(paths, AlfredSettings(), store, drive_svc)

    local_pdf = tmp_path / "uploads" / "Attestation_d'hébergement_été_2026.pdf"
    local_pdf.parent.mkdir(parents=True)
    local_pdf.write_bytes(b"%PDF-1.7 attestation")

    up_svc.upload_local_file(str(local_pdf), "fld_target_1")
    hits = drive_svc.search_index("hebergement")
    assert len(hits) == 1
    assert hits[0].path == "/01_Admin/Attestation_d'hébergement_été_2026.pdf"

    idx = store.drive_index.load()
    assert idx.start_page_token == "tok_concurrent_9"
    assert "doc_other" in idx.entries
    assert idx.folder_count == 2 and idx.file_count == 2


def test_functional_cli_controller_lazy_service_and_oauth_stderr_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CliController lazy DriveUploadService wiring and AUTH_BROKER_ALERT emission."""
    from scripts.security_pre_tool_hook import PROTECTED_SECRET_TOKENS

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    (paths.secrets_dir / "client_secrets.json").write_text(
        json.dumps({"installed": {"client_id": "cid", "client_secret": "RAW_SEC",
                                  "project_id": "alfred-func-proj-02"}}),
        encoding="utf-8",
    )
    (paths.secrets_dir / "token.json").write_text(
        json.dumps({"token": "RAW_TOK", "refresh_token": "RAW_REF"}), encoding="utf-8",
    )
    store = StateStore(paths)
    settings = AlfredSettings(features=FeatureFlagsConfig(drive_knowledge_sync=True))
    client = _StatefulDriveClient()
    client.items["fld_target_1"] = {
        "id": "fld_target_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
        "parents": [], "trashed": False,
    }
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    ctrl = build_cli_controller(
        paths=paths, settings=settings, state_store=store, drive_service=drive_svc
    )

    local_doc = tmp_path / "uploads" / "Report_2026.pdf"
    local_doc.parent.mkdir(parents=True)
    local_doc.write_bytes(b"%PDF-1.7 report")
    rc = ctrl.run(["upload-drive", "--file", str(local_doc), "--parent-id", "fld_target_1"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["drive_name"] == "Report_2026.pdf"

    failing_drive = MagicMock()
    failing_drive.get_raw_client.side_effect = _refresh_err(
        "invalid_grant token.json RAW_FUNC_SECRET_LEAK"
    )
    ctrl_err = build_cli_controller(
        paths=paths, settings=settings, state_store=store, drive_service=failing_drive
    )
    with pytest.raises(RefreshError):
        ctrl_err.run(["upload-drive", "--file", str(local_doc), "--parent-id", "fld_target_1"])
    err_out = capsys.readouterr().err
    alert = json.loads(err_out)
    assert alert["code"] == "AUTH_BROKER_ALERT" and alert["broker_agent"] == "auth-broker"
    assert "RAW_FUNC_SECRET_LEAK" not in err_out
    for tok in PROTECTED_SECRET_TOKENS:
        assert tok not in err_out.lower()


def _seed_hook_sandbox_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[AlfredPaths, Path, Path]:
    """Create isolated workspaces, .user_uploaded PDF, and external general PDF."""
    home_dir = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path / "repo"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    for ws in ("alfred-inbox", "alfred-drive", "alfred-life", "alfred-mcp"):
        (paths.workspaces_dir / ws).mkdir(parents=True, exist_ok=True)
    inbox_upload = (
        home_dir / ".gemini" / "antigravity-cli" / "brain" / "conv-inbox-111"
        / ".user_uploaded" / "Attestation_d'hébergement_été_2026.pdf"
    )
    inbox_upload.parent.mkdir(parents=True)
    inbox_upload.write_bytes(b"%PDF-1.7 user upload")
    general_doc = tmp_path / "docs" / "Report_2026.pdf"
    general_doc.parent.mkdir(parents=True)
    general_doc.write_bytes(b"%PDF-1.7 general")
    return paths, inbox_upload, general_doc


def test_functional_hook_upload_drive_cross_workspace_and_non_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify PreToolUse sandbox policy for upload-drive across workspaces & non-regression."""
    from scripts.security_pre_tool_hook import evaluate_pre_tool_event

    paths, inbox_upload, general_doc = _seed_hook_sandbox_env(tmp_path, monkeypatch)
    paths.settings_path.write_text(yaml.safe_dump({"features": {"drive_watcher": False}}))
    cmd_up = f'alfred upload-drive --file "{inbox_upload}" --parent-id fld_target_1'
    cmd_gen = f'alfred upload-drive --file "{general_doc}" --parent-id fld_target_1'

    for ws in ("alfred-inbox", "alfred-drive", "alfred-mcp"):
        cwd = str(paths.workspaces_dir / ws)
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd_up}}
        )["decision"] == "allow"
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd_gen}}
        )["decision"] == "deny"

    life_cwd = str(paths.workspaces_dir / "alfred-life")
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": life_cwd, "tool_input": {"CommandLine": cmd_gen}}
    )["decision"] == "allow"

    paths.settings_path.write_text(yaml.safe_dump({"features": {"drive_watcher": True}}))
    for isolated_ws in ("alfred-inbox", "alfred-life", "alfred-mcp"):
        cwd = str(paths.workspaces_dir / isolated_ws)
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd_up}}
        )["decision"] == "deny"
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": str(paths.workspaces_dir / "alfred-drive"),
         "tool_input": {"CommandLine": cmd_up}}
    )["decision"] == "allow"
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": str(paths.workspaces_dir / "alfred-inbox"),
         "tool_input": {"CommandLine": "alfred poll-inbox"}}
    )["decision"] == "allow"
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": life_cwd,
         "tool_input": {"CommandLine": "alfred apply-signature --request-id r1"}}
    )["decision"] == "force_ask"
