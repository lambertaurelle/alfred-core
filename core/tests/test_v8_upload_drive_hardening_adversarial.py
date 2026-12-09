"""Adversarial Red tests for the 5 hardened upload-drive security defects."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from googleapiclient.http import MediaIoBaseUpload

from alfred.domain.feature_models import SecurityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveEntry,
    DriveMetadataIndex,
)
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, DriveService
from alfred.services.drive_upload_service import DriveUploadService
from alfred.services.local_upload_guard import validate_and_read_local_file
from scripts.security_pre_tool_hook import evaluate_pre_tool_event

_QUOTED_LIT_RE = re.compile(r"'((?:\\.|[^'])*)'")


def _extract_q_terms(query: str) -> list[str]:
    """Decode single-quoted Drive query string literals handling escaped quotes."""
    return [t.replace("\\'", "'").replace("\\\\", "\\") for t in _QUOTED_LIT_RE.findall(query)]


class _ExecBox:
    """Wrap an in-memory API response behind execute."""

    def __init__(self, payload: Any) -> None:
        """Store response payload."""
        self._payload = payload

    def execute(self) -> Any:
        """Return stored payload."""
        return self._payload


class _HardeningDriveFiles:
    """In-memory Google Drive v3 files resource tracking get and mutation calls."""

    def __init__(self, client: _HardeningDriveClient) -> None:
        """Bind files resource to parent client."""
        self._c = client

    def get(self, **kwargs: Any) -> _ExecBox:
        """Return live file metadata for fileId."""
        fid = str(kwargs["fileId"])
        self._c.get_calls.append(fid)
        return _ExecBox(dict(self._c.items[fid]))

    def list(self, **kwargs: Any) -> _ExecBox:
        """Evaluate Drive q= query filters safely."""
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
        """Record Drive create call."""
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        fid = f"drv_hard_{self._c.seq}"
        raw = (
            bytes(media.getbytes(0, int(media.size() or 0)))
            if isinstance(media, MediaIoBaseUpload)
            else b""
        )
        rec = {
            "id": fid, "name": str(body.get("name", fid)),
            "mimeType": str(body.get("mimeType", "application/octet-stream")),
            "parents": [str(p) for p in body.get("parents", [])],
            "modifiedTime": "2026-12-09T19:00:00Z", "md5Checksum": f"md5_{self._c.seq}",
            "headRevisionId": f"rev_{self._c.seq}", "size": str(len(raw)), "trashed": False,
        }
        self._c.items[fid] = rec
        self._c.create_calls.append(rec)
        return _ExecBox(dict(rec))

    def update(self, **kwargs: Any) -> _ExecBox:
        """Record Drive update call."""
        fid = str(kwargs["fileId"])
        rec = dict(self._c.items[fid])
        self._c.update_calls.append(rec)
        return _ExecBox(rec)


class _HardeningDriveClient:
    """In-memory Google Drive API double for hardening adversarial tests."""

    def __init__(self) -> None:
        """Initialize items map and call lists."""
        self.items: dict[str, dict[str, Any]] = {}
        self.get_calls: list[str] = []
        self.create_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.seq = 0

    def files(self) -> _HardeningDriveFiles:
        """Return files resource."""
        return _HardeningDriveFiles(self)


def _setup_hardening_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    drive_watcher: bool = False,
) -> tuple[AlfredPaths, Path, Path, Path]:
    """Create isolated repo, HOME, workspaces, .user_uploaded PDF, and general PDF."""
    root_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(root_dir))
    paths = AlfredPaths(root_dir=root_dir)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    for ws in ("alfred-inbox", "alfred-drive", "alfred-mcp", "alfred-life", "alfred-calendar"):
        (paths.workspaces_dir / ws).mkdir(parents=True, exist_ok=True)
    cfg_yaml = yaml.safe_dump(
        {"features": {"drive_watcher": drive_watcher, "drive_knowledge_sync": True}}
    )
    paths.settings_path.write_text(cfg_yaml, encoding="utf-8")
    conv_dir = home_dir / ".gemini" / "antigravity-cli" / "brain" / "conv-hard-1"
    user_up = conv_dir / ".user_uploaded" / "Report_2026.pdf"
    user_up.parent.mkdir(parents=True)
    user_up.write_bytes(b"%PDF-1.7 valid user")
    general_doc = tmp_path / "docs" / "General_2026.pdf"
    general_doc.parent.mkdir(parents=True)
    general_doc.write_bytes(b"%PDF-1.7 general")
    return paths, conv_dir, user_up, general_doc


def test_adversarial_brace_expansion_and_parent_var_hook_bypasses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify brace expansions and parent-id shell variables are denied across workspaces."""
    paths, _, user_up, _ = _setup_hardening_env(tmp_path, monkeypatch, drive_watcher=False)
    bad_cmds = [
        f'alfred upload-drive --file "{user_up}" --parent-id {{fld1,--file,/tmp/outside.pdf}}',
        f'alfred upload-drive --file "{user_up}" --parent-id={{x,sig_{{z,v}}ault}}',
        f'alfred upload-drive --file "{user_up}" --parent-id "fld{{a,b}}"',
        f'alfred upload-drive --file "{user_up}" --parent-id "fld$$"',
        f'alfred upload-drive --file "{user_up}" --parent-id "fld$HOME"',
    ]
    for ws in ("alfred-inbox", "alfred-drive", "alfred-mcp", "alfred-life"):
        cwd = str(paths.workspaces_dir / ws)
        for cmd in bad_cmds:
            assert evaluate_pre_tool_event(
                {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
            )["decision"] == "deny", f"Expected deny in {ws} for: {cmd}"


def test_adversarial_wrapper_env_prefix_subcmd_concat_and_mcp_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify wrappers, env prefixes, python -m, bash -c, and obfuscated subcmds are denied."""
    for watcher_on in (False, True):
        paths, _, user_up, general_doc = _setup_hardening_env(
            tmp_path / f"w_{watcher_on}", monkeypatch, drive_watcher=watcher_on
        )
        bypass_cmds = [
            f'env alfred upload-drive --file "{general_doc}" --parent-id fld1',
            f'ALFRED_ROOT_DIR=/tmp alfred upload-drive --file "{general_doc}" --parent-id fld1',
            f'command alfred upload-drive --file "{general_doc}" --parent-id fld1',
            f'{sys.executable} -m alfred.main upload-drive --file "{general_doc}" --parent-id fld1',
            f'python3 -m alfred.main upload-drive --file "{general_doc}" --parent-id fld1',
            "bash -c 'alfred upload-drive --file /tmp/x --parent-id fld1'",
            f'alfred upload-drive$(true) --file "{general_doc}" --parent-id fld1',
            "alfred upload-drive;id",
            "alfred upload-drive&&id",
            f'alfred up\'\'load-drive --file "{user_up}" --parent-id fld1',
        ]
        workspaces = (
            "alfred-mcp", "alfred-life", "alfred-inbox", "alfred-drive", "alfred-calendar"
        )
        for ws in workspaces:
            cwd = str(paths.workspaces_dir / ws)
            for cmd in bypass_cmds:
                assert evaluate_pre_tool_event(
                    {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
                )["decision"] == "deny", f"Expected deny in {ws} (watcher={watcher_on}): {cmd}"


def test_adversarial_stale_local_drive_index_bypass_in_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live Drive checks catch moved/renamed parents despite stale local drive_index."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths(root_dir=tmp_path / "repo")
    store = StateStore(paths)
    store.drive_index.save(
        DriveMetadataIndex(
            entries={
                "fld_mid": DriveEntry(
                    file_id="fld_mid", name="Mid", mime_type=FOLDER_MIME,
                    parents=[], path="/Mid", is_folder=True,
                ),
                "fld_leaf": DriveEntry(
                    file_id="fld_leaf", name="Leaf", mime_type=FOLDER_MIME,
                    parents=["fld_mid"], path="/Mid/Leaf", is_folder=True,
                ),
            }
        )
    )
    settings = AlfredSettings(
        security=SecurityConfig(protected_signature_drive_ids=["fld_vault_root"])
    )
    client = _HardeningDriveClient()
    client.items = {
        "fld_vault_root": {"id": "fld_vault_root", "name": "Vault", "mimeType": FOLDER_MIME,
                           "parents": []},
        "fld_mid": {"id": "fld_mid", "name": "Mid", "mimeType": FOLDER_MIME,
                    "parents": ["fld_vault_root"]},
        "fld_leaf": {"id": "fld_leaf", "name": "Leaf", "mimeType": FOLDER_MIME,
                     "parents": ["fld_mid"]},
    }
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    local_pdf = tmp_path / "Report_2026.pdf"
    local_pdf.write_bytes(b"%PDF-1.7 test")

    with pytest.raises(PermissionError):
        up_svc.upload_local_file(str(local_pdf), "fld_leaf")
    client.items["fld_mid"] = {
        "id": "fld_mid", "name": "_ALFRED_REFERENTIEL_", "mimeType": FOLDER_MIME, "parents": []
    }
    with pytest.raises(PermissionError):
        up_svc.upload_local_file(str(local_pdf), "fld_leaf")
    assert client.create_calls == [] and client.update_calls == []


def test_adversarial_deep_chain_root_alias_and_backtick_only_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify >64 ancestor depth fails closed, protected root alias fails, & backticks fail."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths(root_dir=tmp_path / "repo")
    store = StateStore(paths)
    settings = AlfredSettings(
        security=SecurityConfig(protected_signature_drive_ids=["real_root_vault_id"])
    )
    client = _HardeningDriveClient()
    for idx in range(68):
        parents = [f"fld_d_{idx + 1}"] if idx < 67 else []
        client.items[f"fld_d_{idx}"] = {
            "id": f"fld_d_{idx}", "name": f"D{idx}", "mimeType": FOLDER_MIME, "parents": parents
        }
    client.items["root"] = {
        "id": "real_root_vault_id", "name": "My Drive", "mimeType": FOLDER_MIME, "parents": []
    }
    client.items["fld_ok"] = {
        "id": "fld_ok", "name": "Ok", "mimeType": FOLDER_MIME, "parents": []
    }
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    local_pdf = tmp_path / "Report_2026.pdf"
    local_pdf.write_bytes(b"%PDF-1.7 test")

    with pytest.raises(PermissionError):
        up_svc.upload_local_file(str(local_pdf), "fld_d_0")
    with pytest.raises(PermissionError):
        up_svc.upload_local_file(str(local_pdf), "root")
    with pytest.raises(ValueError):
        up_svc.upload_local_file(str(local_pdf), "fld_ok", target_name="```")
    assert client.create_calls == [] and client.update_calls == []


def test_adversarial_hook_nonexistent_symlink_dir_dot_conv_and_cwd_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify symlinked parent on missing file, .hidden conv ID, and payload cwd resolution."""
    paths, conv_dir, user_up, _ = _setup_hardening_env(tmp_path, monkeypatch, drive_watcher=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    sym_sub = user_up.parent / "sym_sub"
    sym_sub.symlink_to(outside)
    missing_via_sym = sym_sub / "future.pdf"

    hidden_up = (
        conv_dir.parent / ".hidden" / ".user_uploaded" / "x.pdf"
    )
    hidden_up.parent.mkdir(parents=True)
    hidden_up.write_bytes(b"%PDF-1.7 hidden conv")

    for ws in ("alfred-inbox", "alfred-drive", "alfred-mcp"):
        cwd = str(paths.workspaces_dir / ws)
        for bad_target in (missing_via_sym, hidden_up):
            cmd = f'alfred upload-drive --file "{bad_target}" --parent-id fld1'
            assert evaluate_pre_tool_event(
                {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
            )["decision"] == "deny"

    inbox_cwd = paths.workspaces_dir / "alfred-inbox"
    inbox_rel = inbox_cwd / "relative.pdf"
    inbox_rel.write_bytes(b"%PDF-1.7 outside user_uploaded")
    life_cwd = paths.workspaces_dir / "alfred-life"
    life_ok = life_cwd / "ok.pdf"
    life_ok.write_bytes(b"%PDF-1.7 valid in life cwd")

    monkeypatch.chdir(user_up.parent)
    cmd_rel = 'alfred upload-drive --file "relative.pdf" --parent-id f1'
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": str(inbox_cwd), "tool_input": {"CommandLine": cmd_rel}}
    )["decision"] == "deny"

    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    cmd_ok = 'alfred upload-drive --file "ok.pdf" --parent-id f1'
    assert evaluate_pre_tool_event(
        {"tool_name": "run_command", "cwd": str(life_cwd), "tool_input": {"CommandLine": cmd_ok}}
    )["decision"] == "allow"


def test_adversarial_knowledge_and_extensions_dirs_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify instance/data/knowledge and instance/extensions are blocked in guard and hook."""
    paths, _, _, _ = _setup_hardening_env(tmp_path, monkeypatch, drive_watcher=False)
    paths.knowledge_dir.mkdir(parents=True, exist_ok=True)
    paths.extensions_dir.mkdir(parents=True, exist_ok=True)
    note_md = paths.knowledge_dir / "01_notes.md"
    note_md.write_text("# Private notes\n", encoding="utf-8")
    ext_py = paths.extensions_dir / "custom.py"
    ext_py.write_text("SECRET_HOOK = True\n", encoding="utf-8")

    for target in (note_md, ext_py):
        with pytest.raises(PermissionError):
            validate_and_read_local_file(str(target), paths, allowed_roots=None)

    life_cwd = str(paths.workspaces_dir / "alfred-life")
    for target in (note_md, ext_py):
        cmd = f'alfred upload-drive --file "{target}" --parent-id fld1'
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": life_cwd, "tool_input": {"CommandLine": cmd}}
        )["decision"] == "deny"
