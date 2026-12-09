"""End-to-end CLI, PreToolUse subprocess hook, and doc/manifest tests for upload-drive."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from googleapiclient.http import MediaIoBaseUpload

from alfred.domain.models import (
    AlfredPaths,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    DriveReadCache,
)
from alfred.main import main
from alfred.repositories.state_store import StateStore
from alfred.services.core_spec_service import CoreSpecService
from alfred.services.drive_service import FOLDER_MIME
from alfred.services.google_auth import GoogleOAuthService

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
HOOK_SCRIPT = WORKTREE_ROOT / "core" / "scripts" / "security_pre_tool_hook.py"
_QUOTED_LIT_RE = re.compile(r"'((?:\\.|[^'])*)'")


def _extract_q_terms(query: str) -> list[str]:
    """Decode single-quoted Drive query literals handling escaped quotes."""
    return [t.replace("\\'", "'").replace("\\\\", "\\") for t in _QUOTED_LIT_RE.findall(query)]


class _ExecBox:
    """Wrap an in-memory API response behind an execute method."""

    def __init__(self, payload: Any) -> None:
        """Store response payload."""
        self._payload = payload

    def execute(self) -> Any:
        """Return stored response payload."""
        return self._payload


class _E2EDriveFiles:
    """In-memory Google Drive v3 files resource for end-to-end CLI execution."""

    def __init__(self, client: _E2EDriveClient) -> None:
        """Bind files resource to parent client."""
        self._c = client

    def get(self, **kwargs: Any) -> _ExecBox:
        """Return file metadata copy."""
        return _ExecBox(dict(self._c.items[str(kwargs["fileId"])]))

    def list(self, **kwargs: Any) -> _ExecBox:
        """Filter items matching parent/name/mime/trashed predicates."""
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
        """Create Drive file entry from MediaIoBaseUpload."""
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        fid = f"drv_e2e_{self._c.seq}"
        raw = (
            bytes(media.getbytes(0, int(media.size() or 0)))
            if isinstance(media, MediaIoBaseUpload)
            else b""
        )
        rec = {
            "id": fid,
            "name": str(body.get("name", fid)),
            "mimeType": str(body.get("mimeType", "application/octet-stream")),
            "parents": [str(p) for p in body.get("parents", [])],
            "modifiedTime": f"2026-12-09T14:{self._c.seq:02d}:00Z",
            "md5Checksum": f"md5_{self._c.seq}",
            "headRevisionId": f"rev_{self._c.seq}",
            "size": str(len(raw)),
            "webViewLink": f"https://drive.example.com/file/{fid}",
            "trashed": False,
        }
        self._c.items[fid] = rec
        self._c.contents[fid] = raw
        return _ExecBox(dict(rec))

    def update(self, **kwargs: Any) -> _ExecBox:
        """Update existing Drive file content and metadata."""
        fid = str(kwargs["fileId"])
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        cur = dict(self._c.items[fid])
        if "name" in body:
            cur["name"] = str(body["name"])
        raw = (
            bytes(media.getbytes(0, int(media.size() or 0)))
            if isinstance(media, MediaIoBaseUpload)
            else b""
        )
        cur["modifiedTime"] = f"2026-12-09T15:{self._c.seq:02d}:00Z"
        cur["md5Checksum"] = f"md5_{self._c.seq}"
        cur["headRevisionId"] = f"rev_{self._c.seq}"
        if raw:
            cur["size"] = str(len(raw))
            self._c.contents[fid] = raw
        self._c.items[fid] = cur
        return _ExecBox(dict(cur))


class _E2EDriveClient:
    """In-memory Google Drive v3 client double for E2E CLI tests."""

    def __init__(self) -> None:
        """Initialize items map and sequence counter."""
        self.items: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.seq = 0

    def files(self) -> _E2EDriveFiles:
        """Return files resource."""
        return _E2EDriveFiles(self)


def _setup_e2e_env(
    root_dir: Path,
    home_dir: Path,
    *,
    drive_sync: bool = True,
    drive_watcher: bool = False,
    protected_ids: list[str] | None = None,
) -> AlfredPaths:
    """Create isolated ALFRED_ROOT_DIR settings, workspace folders, and Drive index."""
    paths = AlfredPaths(root_dir=root_dir)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    for ws in ("alfred-inbox", "alfred-drive", "alfred-life", "alfred-mcp"):
        (paths.workspaces_dir / ws).mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "antigravity": {"sync_daemon_on_changes": False},
        "features": {"drive_knowledge_sync": drive_sync, "drive_watcher": drive_watcher},
        "security": {"protected_signature_drive_ids": protected_ids or []},
        "workspace_mcp": {"mode": "rest_only"},
        "mcp": {"public_url": "https://alfred.my-domain.example"},
    }
    paths.settings_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return paths


def _run_hook_subprocess(
    root_dir: Path,
    home_dir: Path,
    workspace_slug: str,
    tool_input: Mapping[str, object],
) -> dict[str, str]:
    """Invoke worktree security_pre_tool_hook.py subprocess with isolated HOME and root."""
    cwd = str(root_dir / "core" / "workspaces" / workspace_slug)
    stdin_payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "run_command",
            "cwd": cwd,
            "tool_input": dict(tool_input),
        }
    )
    env = {**os.environ, "ALFRED_ROOT_DIR": str(root_dir), "HOME": str(home_dir)}
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    verdict: dict[str, str] = json.loads(proc.stdout)
    return verdict


def _wire_e2e_cli_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, StateStore, Path]:
    """Wire isolated env vars, Drive index, OAuth mocks, and bilingual local PDF."""
    root_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    paths = _setup_e2e_env(root_dir, home_dir, drive_sync=True, drive_watcher=False)
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(root_dir))
    monkeypatch.setenv("HOME", str(home_dir))
    store = StateStore(paths)
    store.drive_index.save(
        DriveMetadataIndex(
            start_page_token="tok_e2e",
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
    client = _E2EDriveClient()
    client.items["fld_target_1"] = {
        "id": "fld_target_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
        "parents": [], "trashed": False,
    }
    monkeypatch.setattr(GoogleOAuthService, "load_credentials", lambda _s: MagicMock())
    monkeypatch.setattr(GoogleOAuthService, "build_api_client", lambda _s, _n, _v: client)
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda name, _ver, credentials=None: client if name == "drive" else MagicMock(),
    )
    local_pdf = tmp_path / "uploads" / "Attestation_d'hébergement_été_2026.pdf"
    local_pdf.parent.mkdir(parents=True)
    local_pdf.write_bytes(b"%PDF-1.7 attestation e2e")
    return root_dir, home_dir, store, local_pdf


def test_e2e_cli_upload_drive_to_search_drive_bilingual_and_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify full main() workflow: upload-drive -> search-drive -> dedup -> overwrite -> skip."""
    root_dir, home_dir, store, local_pdf = _wire_e2e_cli_env(tmp_path, monkeypatch)

    assert main([
        "upload-drive", "--file", str(local_pdf), "--folder-id", "fld_target_1",
        "--rename", "Attestation_d'hébergement_été_2026.pdf",
    ]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["deduplicated"] is False and created["updated"] is False
    assert created["mime_type"] == "application/pdf"
    assert created["path"] == "/01_Admin/Attestation_d'hébergement_été_2026.pdf"

    assert main(["search-drive", "--query", "hebergement"]) == 0
    hits = json.loads(capsys.readouterr().out)
    assert len(hits) == 1 and hits[0]["file_id"] == created["drive_file_id"]

    assert main(["upload-drive", "--file", str(local_pdf), "--parent-id", "fld_target_1"]) == 0
    assert json.loads(capsys.readouterr().out)["deduplicated"] is True

    store.drive_read_cache.save(
        DriveReadCache(
            items={
                created["drive_file_id"]: DriveCachedContent(
                    file_id=created["drive_file_id"], modified_time="old",
                    extraction_method="pypdf_native_text", text="stale",
                )
            }
        )
    )
    local_pdf.write_bytes(b"%PDF-1.7 attestation e2e v2")
    assert main([
        "upload-drive", "--file", str(local_pdf), "--parent-id", "fld_target_1", "--overwrite"
    ]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["updated"] is True and updated["deduplicated"] is False
    assert created["drive_file_id"] not in store.drive_read_cache.load().items
    assert created["drive_file_id"] in store.drive_watcher_ledger.load().events

    _setup_e2e_env(root_dir, home_dir, drive_sync=False, drive_watcher=False)
    assert main(["upload-drive", "--file", str(local_pdf), "--parent-id", "fld_target_1"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "SKIPPED_DISABLED"


def test_e2e_pre_tool_hook_subprocess_upload_drive_sandboxes(tmp_path: Path) -> None:
    """Verify real security_pre_tool_hook.py subprocess decisions for upload-drive."""
    root_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    _setup_e2e_env(
        root_dir, home_dir, drive_sync=True, drive_watcher=False,
        protected_ids=["sig_vault_dir"],
    )

    conv_dir = home_dir / ".gemini" / "antigravity-cli" / "brain" / "conv-inbox-42"
    user_up = conv_dir / ".user_uploaded" / "Attestation_d'hébergement_été_2026.pdf"
    user_up.parent.mkdir(parents=True)
    user_up.write_bytes(b"%PDF-1.7 user file")
    plan_file = conv_dir / "implementation_plan.md"
    plan_file.write_text("# Plan", encoding="utf-8")
    sys_file = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    sys_file.parent.mkdir(parents=True)
    sys_file.write_text("{}\n", encoding="utf-8")
    general_doc = tmp_path / "docs" / "Report_2026.pdf"
    general_doc.parent.mkdir(parents=True)
    general_doc.write_bytes(b"%PDF-1.7 general")

    cmd_up = f'alfred upload-drive --file "{user_up}" --parent-id fld_target_1'
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-inbox", {"CommandLine": cmd_up}
    )["decision"] == "allow"
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-drive", {"CommandLine": cmd_up}
    )["decision"] == "allow"
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-mcp", {"CommandLine": cmd_up}
    )["decision"] == "allow"

    for bad_file in (plan_file, sys_file, general_doc):
        bad_cmd = f'alfred upload-drive --file "{bad_file}" --parent-id fld_target_1'
        for ws in ("alfred-inbox", "alfred-drive", "alfred-mcp"):
            assert _run_hook_subprocess(
                root_dir, home_dir, ws, {"CommandLine": bad_cmd}
            )["decision"] == "deny"

    cmd_life = f'alfred upload-drive --file "{general_doc}" --parent-id fld_target_1'
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-life", {"CommandLine": cmd_life}
    )["decision"] == "allow"

    cmd_prot = f'alfred upload-drive --file "{general_doc}" --parent-id sig_vault_dir'
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-life", {"CommandLine": cmd_prot}
    )["decision"] == "deny"

    _setup_e2e_env(
        root_dir, home_dir, drive_sync=True, drive_watcher=True,
        protected_ids=["sig_vault_dir"],
    )
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-inbox", {"CommandLine": cmd_up}
    )["decision"] == "deny"
    assert _run_hook_subprocess(
        root_dir, home_dir, "alfred-drive", {"CommandLine": cmd_up}
    )["decision"] == "allow"


def test_e2e_upload_drive_docs_spec_and_manifests_contract() -> None:
    """Verify docs/SPEC.md, agent manifests, and workspace AGENTS.md document upload-drive."""
    spec_svc = CoreSpecService()
    snapshot = spec_svc.inspect_core_snapshot(WORKTREE_ROOT)
    cmd_map = {cmd.name: cmd for cmd in snapshot.cli_commands}
    assert "upload-drive" in cmd_map
    assert {"--file", "--parent-id", "--folder-id", "--name", "--rename", "--overwrite"}.issubset(
        set(cmd_map["upload-drive"].options)
    )
    assert spec_svc.validate_spec_file(WORKTREE_ROOT) == []

    spec_text = (WORKTREE_ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8")
    assert "upload-drive" in spec_text

    required_docs = [
        WORKTREE_ROOT / ".agents" / "agents" / "plan-executor.md",
        WORKTREE_ROOT / ".agents" / "agents" / "drive-custodian.md",
        WORKTREE_ROOT / ".agents" / "agents" / "plan-synthesizer.md",
        WORKTREE_ROOT / "core" / "workspaces" / "alfred-inbox" / "AGENTS.md",
        WORKTREE_ROOT / "core" / "workspaces" / "alfred-drive" / "AGENTS.md",
        WORKTREE_ROOT / "core" / "workspaces" / "alfred-life" / "AGENTS.md",
    ]
    for doc_path in required_docs:
        assert doc_path.is_file(), f"Missing doc: {doc_path}"
        content = doc_path.read_text(encoding="utf-8")
        assert "upload-drive" in content, f"'upload-drive' missing in {doc_path}"
