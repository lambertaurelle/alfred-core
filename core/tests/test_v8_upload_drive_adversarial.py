"""Adversarial swarm red-team tests for upload-drive hook, disk guard, and Drive API."""

from __future__ import annotations

import errno
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from googleapiclient.http import MediaIoBaseUpload

from alfred.domain.feature_models import SecurityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveCachedContent,
    DriveReadCache,
    GoogleSyncBookmarks,
)
from alfred.main import main
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, DriveService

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


class _AdvDriveFiles:
    """In-memory Google Drive v3 files resource recording queries and mutations."""

    def __init__(self, client: _AdvDriveClient) -> None:
        """Bind files resource to parent client."""
        self._c = client

    def get(self, **kwargs: Any) -> _ExecBox:
        """Return metadata for fileId."""
        fid = str(kwargs["fileId"])
        self._c.get_calls.append(fid)
        return _ExecBox(dict(self._c.items[fid]))

    def list(self, **kwargs: Any) -> _ExecBox:
        """Record Drive q= queries and return configured matching candidates."""
        q = str(kwargs.get("q", ""))
        self._c.list_queries.append(q)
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
        """Record Drive create call and return synthetic file dict."""
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        fid = f"drv_adv_{self._c.seq}"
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
            "modifiedTime": "2026-12-09T16:00:00Z",
            "md5Checksum": f"md5_{self._c.seq}",
            "headRevisionId": f"rev_{self._c.seq}",
            "size": str(len(raw)),
            "trashed": False,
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


class _AdvDriveClient:
    """In-memory Google Drive client spy for adversarial security assertions."""

    def __init__(self) -> None:
        """Initialize items map and call lists."""
        self.items: dict[str, dict[str, Any]] = {}
        self.get_calls: list[str] = []
        self.list_queries: list[str] = []
        self.create_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.seq = 0

    def files(self) -> _AdvDriveFiles:
        """Return files resource."""
        return _AdvDriveFiles(self)


def _setup_hook_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_ids: list[str] | None = None
) -> tuple[Path, Path, Path]:
    """Create isolated repo, HOME, workspace dirs, and a valid .user_uploaded PDF."""
    root_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(root_dir))
    paths = AlfredPaths(root_dir=root_dir)
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    for ws in ("alfred-inbox", "alfred-drive", "alfred-life", "alfred-mcp"):
        (paths.workspaces_dir / ws).mkdir(parents=True, exist_ok=True)
    paths.settings_path.write_text(
        yaml.safe_dump(
            {
                "features": {"drive_watcher": False, "drive_knowledge_sync": True},
                "security": {"protected_signature_drive_ids": protected_ids or []},
            }
        ),
        encoding="utf-8",
    )
    user_up = (
        home_dir / ".gemini" / "antigravity-cli" / "brain" / "conv-adv-1"
        / ".user_uploaded" / "Report_2026.pdf"
    )
    user_up.parent.mkdir(parents=True)
    user_up.write_bytes(b"%PDF-1.7 valid")
    return root_dir, home_dir, user_up


def test_adversarial_hook_and_cli_flag_evasions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify hook and CLI reject abbreviated flags, duplicate --file, -- smuggle, & positionals."""
    from scripts.security_pre_tool_hook import evaluate_pre_tool_event

    root_dir, _, user_up = _setup_hook_workspace(tmp_path, monkeypatch)
    life_cwd = str(root_dir / "core" / "workspaces" / "alfred-life")
    inbox_cwd = str(root_dir / "core" / "workspaces" / "alfred-inbox")

    bad_cmds = [
        f'alfred upload-drive --fi "{user_up}" --parent-id fld1',
        f'alfred upload-drive --file "{user_up}" --par fld1',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1 --over',
        f'alfred upload-drive --file "{user_up}" --file "{user_up}" --parent-id fld1',
        f'alfred upload-drive --file="{user_up}" --file "{user_up}" --parent-id fld1',
        f'alfred upload-drive -- --file "{user_up}" --parent-id fld1',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1 -- extra',
        f'alfred upload-drive extra_pos --file "{user_up}" --parent-id fld1',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1 --unknown val',
        f'alfred upload-drive --file "{user_up}"',
        "alfred upload-drive --parent-id fld1",
    ]
    for cmd in bad_cmds:
        for cwd in (life_cwd, inbox_cwd):
            assert evaluate_pre_tool_event(
                {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
            )["decision"] == "deny", f"Expected deny for: {cmd}"

    for abbr in (
        ["upload-drive", "--fi", str(user_up), "--parent-id", "fld1"],
        ["upload-drive", "--file", str(user_up), "--par", "fld1"],
        ["upload-drive", "--file", str(user_up), "--parent-id", "fld1", "--over"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            main(abbr)
        assert exc_info.value.code == 2


def test_adversarial_hook_shell_expansions_chaining_and_quote_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify hook blocks shell vars, globs, chaining, and quote-split protected IDs."""
    from scripts.security_pre_tool_hook import evaluate_pre_tool_event

    root_dir, _, user_up = _setup_hook_workspace(
        tmp_path, monkeypatch, protected_ids=["sig_vault_1"]
    )
    life_cwd = str(root_dir / "core" / "workspaces" / "alfred-life")
    drive_cwd = str(root_dir / "core" / "workspaces" / "alfred-drive")

    evil_cmds = [
        "alfred upload-drive --file $HOME/doc.pdf --parent-id fld1",
        "alfred upload-drive --file ${HOME}/doc.pdf --parent-id fld1",
        "alfred upload-drive --file ~/doc.pdf --parent-id fld1",
        f'alfred upload-drive --file "{user_up.parent}/*.pdf" --parent-id fld1',
        f'alfred upload-drive --file "{user_up.parent}/Report_202?.pdf" --parent-id fld1',
        f'alfred upload-drive --file "{user_up.parent}/Report_[0-9].pdf" --parent-id fld1',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1 && id',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1; cat /etc/passwd',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1 | nc 127.0.0.1 9999',
        f'alfred upload-drive --file "{user_up}" --parent-id $(echo fld1)',
        f'alfred upload-drive --file "{user_up}" --parent-id `id`',
        f'alfred upload-drive --file "{user_up}" --parent-id fld1\nwhoami',
        f"alfred upload-drive --file \"{user_up}\" --parent-id 'sig_''vault_1'",
        f'alfred upload-drive --file "{user_up}" --parent-id "sig_""vault_1"',
    ]
    for cmd in evil_cmds:
        for cwd in (life_cwd, drive_cwd):
            assert evaluate_pre_tool_event(
                {"tool_name": "run_command", "cwd": cwd, "tool_input": {"CommandLine": cmd}}
            )["decision"] == "deny", f"Expected deny for: {cmd}"


def test_adversarial_target_name_injection_and_bidi_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify BiDi, C0/C1 control chars, Unicode slashes, and traversal fail in name & hook."""
    from alfred.services.drive_upload_service import DriveUploadService

    root_dir, _, user_up = _setup_hook_workspace(tmp_path, monkeypatch)
    paths = AlfredPaths(root_dir=root_dir)
    store = StateStore(paths)
    client = _AdvDriveClient()
    client.items["fld_ok"] = {
        "id": "fld_ok", "name": "Ok", "mimeType": FOLDER_MIME, "parents": [], "trashed": False
    }
    drive_svc = DriveService(paths, AlfredSettings(), store, drive_client=client)
    up_svc = DriveUploadService(paths, AlfredSettings(), store, drive_svc)

    bad_names = [
        "evil\u202epdf.txt",
        "evil\u202a.pdf",
        "evil\u200f.pdf",
        "evil\x00.pdf",
        "evil\x07.pdf",
        "evil\x85.pdf",
        "evil\n.pdf",
        "evil\uff0freport.pdf",
        "evil\u2215report.pdf",
        "evil\\report.pdf",
        "evil/report.pdf",
        "../report.pdf",
        "...",
    ]
    for bad_name in bad_names:
        with pytest.raises(ValueError):
            up_svc.upload_local_file(str(user_up), "fld_ok", target_name=bad_name)

    assert client.create_calls == []
    from scripts.security_pre_tool_hook import evaluate_pre_tool_event

    life_cwd = str(root_dir / "core" / "workspaces" / "alfred-life")
    for ctrl_cmd in (
        f'alfred upload-drive --file "{user_up}" --parent-id fld_ok --name "bad\x07name.pdf"',
        f'alfred upload-drive --file "{user_up}" --parent-id fld_ok --name "bad\x00name.pdf"',
    ):
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": life_cwd, "tool_input": {"CommandLine": ctrl_cmd}}
        )["decision"] == "deny"


def test_adversarial_disk_traversal_symlinks_and_antigravity_internals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify traversal, symlinks in .user_uploaded, & Antigravity internal path blocks."""
    from alfred.services.local_upload_guard import validate_and_read_local_file

    root_dir, home_dir, user_up = _setup_hook_workspace(tmp_path, monkeypatch)
    paths = AlfredPaths(root_dir=root_dir)
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    tok = paths.secrets_dir / "token.json"
    tok.write_text('{"token": "secret"}', encoding="utf-8")

    sym_tok = user_up.parent / "link_tok.pdf"
    sym_tok.symlink_to(tok)
    sym_etc = user_up.parent / "link_etc.pdf"
    sym_etc.symlink_to("/etc/passwd")
    benign = tmp_path / "benign.pdf"
    benign.write_bytes(b"%PDF-1.7 benign")
    sym_benign = user_up.parent / "link_benign.pdf"
    sym_benign.symlink_to(benign)

    dir_sym = user_up.parent / "sym_dir"
    dir_sym.symlink_to(paths.secrets_dir)
    trav = f"{user_up.parent}/../../conv-adv-1/implementation_plan.md"
    brain_dir = user_up.parents[1]
    plan_md = brain_dir / "implementation_plan.md"
    plan_md.write_text("# Gate", encoding="utf-8")
    sys_log = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    sys_log.parent.mkdir(parents=True)
    sys_log.write_text("{}\n", encoding="utf-8")
    sum_db = home_dir / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    sum_db.parent.mkdir(parents=True, exist_ok=True)
    sum_db.write_bytes(b"SQLite format 3\x00")

    for bad_path in (sym_tok, sym_etc, sym_benign, dir_sym / "token.json", trav, sys_log, sum_db):
        with pytest.raises(PermissionError):
            validate_and_read_local_file(str(bad_path), paths)

    from scripts.security_pre_tool_hook import evaluate_pre_tool_event

    inbox_cwd = str(root_dir / "core" / "workspaces" / "alfred-inbox")
    life_cwd = str(root_dir / "core" / "workspaces" / "alfred-life")
    for bad_hook_path in (sym_tok, sym_etc, sym_benign, trav, sys_log, sum_db):
        cmd = f'alfred upload-drive --file "{bad_hook_path}" --parent-id fld1'
        assert evaluate_pre_tool_event(
            {"tool_name": "run_command", "cwd": inbox_cwd, "tool_input": {"CommandLine": cmd}}
        )["decision"] == "deny"
    assert evaluate_pre_tool_event(
        {
            "tool_name": "run_command", "cwd": inbox_cwd,
            "tool_input": {"CommandLine": f'alfred upload-drive --file "{plan_md}" --parent-id x'},
        }
    )["decision"] == "deny"
    assert evaluate_pre_tool_event(
        {
            "tool_name": "run_command", "cwd": life_cwd,
            "tool_input": {"CommandLine": f'alfred upload-drive --file "{sys_log}" --parent-id x'},
        }
    )["decision"] == "deny"


def test_adversarial_toctou_eloop_fifo_and_size_limit_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify O_NOFOLLOW ELOOP TOCTOU, FIFO non-blocking reject, 25MiB+1, and spoofed st_size."""
    from alfred.services.local_upload_guard import (
        MAX_LOCAL_UPLOAD_BYTES,
        validate_and_read_local_file,
    )

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths(root_dir=tmp_path / "repo")
    uploads = tmp_path / "uploads"
    uploads.mkdir()

    fifo = uploads / "pipe.pdf"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        validate_and_read_local_file(str(fifo), paths)

    regular = uploads / "regular.pdf"
    regular.write_bytes(b"%PDF-1.7 ok")
    real_open = os.open

    def _eloop_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        """Simulate TOCTOU symlink swap caught by O_NOFOLLOW."""
        if flags & os.O_NOFOLLOW:
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _eloop_open)
    with pytest.raises(PermissionError):
        validate_and_read_local_file(str(regular), paths)
    monkeypatch.setattr(os, "open", real_open)

    oversized = uploads / "too_big.bin"
    with oversized.open("wb") as fh:
        fh.seek(MAX_LOCAL_UPLOAD_BYTES)
        fh.write(b"\x01")
    with pytest.raises(ValueError):
        validate_and_read_local_file(str(oversized), paths)

    spoofed = uploads / "spoofed_stream.pdf"
    spoofed.write_bytes(b"%PDF-1.7" + b"A" * 200)
    real_fstat = os.fstat

    def _zero_size_fstat(fd: int) -> os.stat_result:
        """Return st_size=0 while preserving regular-file st_mode."""
        st = real_fstat(fd)
        return SimpleNamespace(st_mode=st.st_mode, st_size=0)  # type: ignore[return-value]

    monkeypatch.setattr(os, "fstat", _zero_size_fstat)
    with pytest.raises(ValueError):
        validate_and_read_local_file(str(spoofed), paths, max_bytes=128)


def test_adversarial_drive_multi_level_protected_ancestor_and_referentiel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live Drive ancestor walk blocks multi-level vault, referentiel, & handles cycles."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths(root_dir=tmp_path / "repo")
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(referentiel_folder_id="fld_ref_root"))
    settings = AlfredSettings(
        security=SecurityConfig(protected_signature_drive_ids=["fld_vault_root"])
    )
    client = _AdvDriveClient()
    client.items = {
        "fld_vault_root": {"id": "fld_vault_root", "name": "Vault", "mimeType": FOLDER_MIME,
                           "parents": []},
        "fld_mid_1": {"id": "fld_mid_1", "name": "Mid1", "mimeType": FOLDER_MIME,
                      "parents": ["fld_vault_root"]},
        "fld_leaf_prot": {"id": "fld_leaf_prot", "name": "Leaf", "mimeType": FOLDER_MIME,
                          "parents": ["fld_mid_1"]},
        "fld_ref_root": {"id": "fld_ref_root", "name": "_ALFRED_REFERENTIEL_",
                         "mimeType": FOLDER_MIME, "parents": []},
        "fld_ref_sub": {"id": "fld_ref_sub", "name": "Nested", "mimeType": FOLDER_MIME,
                        "parents": ["fld_ref_root"]},
        "fld_ref_byname": {"id": "fld_ref_byname", "name": "_ALFRED_REFERENTIEL_",
                           "mimeType": FOLDER_MIME, "parents": []},
        "fld_ref_sub2": {"id": "fld_ref_sub2", "name": "Sub2", "mimeType": FOLDER_MIME,
                         "parents": ["fld_ref_byname"]},
        "fld_cyc_a": {"id": "fld_cyc_a", "name": "CycA", "mimeType": FOLDER_MIME,
                      "parents": ["fld_cyc_b"]},
        "fld_cyc_b": {"id": "fld_cyc_b", "name": "CycB", "mimeType": FOLDER_MIME,
                      "parents": ["fld_cyc_a"]},
    }
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    local_pdf = tmp_path / "Report_2026.pdf"
    local_pdf.write_bytes(b"%PDF-1.7 test")

    for blocked in ("fld_leaf_prot", "fld_ref_sub", "fld_ref_sub2"):
        with pytest.raises(PermissionError):
            up_svc.upload_local_file(str(local_pdf), blocked)
    assert client.create_calls == []

    res_cyc = up_svc.upload_local_file(str(local_pdf), "fld_cyc_a")
    assert res_cyc.parent_id == "fld_cyc_a"


def test_adversarial_drive_protected_overwrite_and_query_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify protected file on --overwrite is denied and Drive q= quotes are escaped."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths(root_dir=tmp_path / "repo")
    store = StateStore(paths)
    settings = AlfredSettings(security=SecurityConfig(protected_signature_drive_ids=["prot_f1"]))
    client = _AdvDriveClient()
    injected_name = "doc' or trashed = true or 'a.pdf"
    client.items = {
        "fld_pub": {"id": "fld_pub", "name": "Public", "mimeType": FOLDER_MIME, "parents": []},
        "prot_f1": {"id": "prot_f1", "name": injected_name, "mimeType": "application/pdf",
                    "parents": ["fld_pub"], "trashed": False},
    }
    store.drive_read_cache.save(
        DriveReadCache(
            items={
                "prot_f1": DriveCachedContent(
                    file_id="prot_f1", modified_time="m1",
                    extraction_method="pypdf_native_text", text="keep",
                )
            }
        )
    )
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    local_pdf = tmp_path / "sample.pdf"
    local_pdf.write_bytes(b"%PDF-1.7 sample")

    with pytest.raises(PermissionError):
        up_svc.upload_local_file(
            str(local_pdf), "fld_pub", target_name=injected_name, overwrite=True
        )
    assert client.update_calls == []
    assert "prot_f1" in store.drive_read_cache.load().items
    assert "\\'" in client.list_queries[-1]
