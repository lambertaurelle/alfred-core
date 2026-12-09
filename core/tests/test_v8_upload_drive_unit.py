"""Unit tests for DriveUpload models, local upload guard, service, CLI, and hook."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from googleapiclient.http import MediaIoBaseUpload
from pydantic import ValidationError

from alfred.domain.feature_models import FeatureFlagsConfig, SecurityConfig
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    DriveReadCache,
    GoogleSyncBookmarks,
)
from alfred.repositories.state_store import StateStore
from alfred.services.drive_service import FOLDER_MIME, DriveService

_QUOTED_LIT_RE = re.compile(r"'((?:\\.|[^'])*)'")


def _extract_q_terms(query: str) -> list[str]:
    """Decode single-quoted Drive query literals handling escaped quotes."""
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


class _FakeDriveFiles:
    """In-memory Google Drive v3 files resource supporting get, list, create, and update."""

    def __init__(self, client: _FakeDriveClient) -> None:
        """Bind files resource to parent client state."""
        self._c = client

    def get(self, **kwargs: Any) -> _ExecBox:
        """Return metadata copy for fileId."""
        fid = str(kwargs["fileId"])
        self._c.get_calls.append(fid)
        return _ExecBox(dict(self._c.items[fid]))

    def list(self, **kwargs: Any) -> _ExecBox:
        """Evaluate Drive q= parent/name/mime/trashed clauses with escaped literals."""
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
        """Create an in-memory Drive file record and capture uploaded MediaIoBaseUpload."""
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        fid = f"drv_up_{self._c.seq}"
        raw = bytes(media.getbytes(0, int(media.size() or 0))) if isinstance(
            media, MediaIoBaseUpload
        ) else b""
        rec = {
            "id": fid, "name": str(body.get("name", fid)),
            "mimeType": str(body.get("mimeType", "application/octet-stream")),
            "parents": [str(p) for p in body.get("parents", [])],
            "modifiedTime": f"2026-12-09T10:{self._c.seq:02d}:00Z",
            "md5Checksum": f"md5_{self._c.seq}", "headRevisionId": f"rev_{self._c.seq}",
            "size": str(len(raw)), "webViewLink": f"https://drive.example.com/file/{fid}",
            "trashed": False,
        }
        self._c.items[fid] = rec
        self._c.contents[fid] = raw
        self._c.create_calls.append((body, media, raw))
        return _ExecBox(dict(rec))

    def update(self, **kwargs: Any) -> _ExecBox:
        """Update an existing Drive file record and capture MediaIoBaseUpload bytes."""
        fid = str(kwargs["fileId"])
        body = dict(kwargs.get("body") or {})
        media = kwargs.get("media_body")
        self._c.seq += 1
        cur = dict(self._c.items[fid])
        if "name" in body:
            cur["name"] = str(body["name"])
        raw = bytes(media.getbytes(0, int(media.size() or 0))) if isinstance(
            media, MediaIoBaseUpload
        ) else b""
        cur["modifiedTime"] = f"2026-12-09T11:{self._c.seq:02d}:00Z"
        cur["md5Checksum"] = f"md5_{self._c.seq}"
        cur["headRevisionId"] = f"rev_{self._c.seq}"
        if raw:
            cur["size"] = str(len(raw))
            self._c.contents[fid] = raw
        self._c.items[fid] = cur
        self._c.update_calls.append((fid, body, media, raw))
        return _ExecBox(dict(cur))


class _FakeDriveClient:
    """Deterministic in-memory Google Drive v3 client recording upload calls."""

    def __init__(self) -> None:
        """Initialize empty file store and call traces."""
        self.items: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.get_calls: list[str] = []
        self.list_queries: list[str] = []
        self.create_calls: list[tuple[dict[str, Any], Any, bytes]] = []
        self.update_calls: list[tuple[str, dict[str, Any], Any, bytes]] = []
        self.seq = 0

    def files(self) -> _FakeDriveFiles:
        """Return fake Drive files resource."""
        return _FakeDriveFiles(self)


def _wire_upload_svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[
    AlfredPaths, StateStore, _FakeDriveClient, Any
]:
    """Create isolated StateStore, FakeDriveClient with fld_target_1, and DriveUploadService."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    store = StateStore(paths)
    store.drive_index.save(
        DriveMetadataIndex(
            start_page_token="tok_keep",
            entries={"fld_target_1": DriveEntry(
                file_id="fld_target_1", name="01_Admin", mime_type=FOLDER_MIME,
                path="/01_Admin", is_folder=True,
            )},
            folder_count=1, file_count=0,
        )
    )
    client = _FakeDriveClient()
    client.items["fld_target_1"] = {
        "id": "fld_target_1", "name": "01_Admin", "mimeType": FOLDER_MIME,
        "parents": [], "trashed": False,
    }
    drive_svc = DriveService(paths, AlfredSettings(), store, drive_client=client)
    return paths, store, client, DriveUploadService(paths, AlfredSettings(), store, drive_svc)


def test_drive_local_upload_result_model_defaults_and_immutability() -> None:
    """Verify DriveLocalUploadResult schema, default values, and frozen immutability."""
    from alfred.domain.drive_upload_models import DriveLocalUploadResult

    result = DriveLocalUploadResult(
        source_path="/tmp/uploads/Report_2026.pdf", source_filename="Report_2026.pdf",
        drive_file_id="drv_1", drive_name="Report_2026.pdf", parent_id="fld_target_1",
        mime_type="application/pdf", size_bytes=1024,
    )
    assert result.web_view_link == "" and result.path == ""
    assert result.deduplicated is False and result.updated is False
    assert result.model_dump(mode="json")["drive_file_id"] == "drv_1"
    full = DriveLocalUploadResult(
        source_path="/tmp/uploads/Report_2026.pdf", source_filename="Report_2026.pdf",
        drive_file_id="drv_2", drive_name="Renamed_2026.pdf", parent_id="fld_target_1",
        mime_type="application/pdf", size_bytes=2048,
        web_view_link="https://drive.example.com/file/drv_2",
        path="/01_Admin/Renamed_2026.pdf", deduplicated=False, updated=True,
    )
    assert full.updated is True and full.path == "/01_Admin/Renamed_2026.pdf"
    with pytest.raises(ValidationError):
        result.drive_name = "Mutated.pdf"
    with pytest.raises(ValidationError):
        DriveLocalUploadResult(source_path="/tmp/x", source_filename="x")  # type: ignore[call-arg]


def test_local_upload_guard_constants_and_mime_inference(tmp_path: Path) -> None:
    """Verify guard constants, explicit extension MIME mapping, and magic byte fallback."""
    from alfred.services.local_upload_guard import (
        FORBIDDEN_SECRET_FILENAMES,
        FORBIDDEN_SECRET_SUFFIXES,
        MAX_LOCAL_UPLOAD_BYTES,
        infer_local_mime_type,
    )

    assert MAX_LOCAL_UPLOAD_BYTES == 25 * 1024 * 1024
    expected_names = {
        "token.json", "agent_token.json", "client_secret.json", "client_secrets.json",
        "mcp_oauth.json", "oauth_pending.json", "leak_terms.txt", "settings.yaml",
        "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".netrc",
        ".bash_history", ".zsh_history", "authorized_keys", "known_hosts",
    }
    assert expected_names.issubset(set(FORBIDDEN_SECRET_FILENAMES))
    assert set(FORBIDDEN_SECRET_SUFFIXES) == {".pem", ".key", ".p12", ".pfx", ".kdbx"}

    assert infer_local_mime_type(tmp_path / "doc.pdf") == "application/pdf"
    assert infer_local_mime_type(tmp_path / "note.md") == "text/markdown"
    assert infer_local_mime_type(tmp_path / "data.csv") == "text/csv"
    assert infer_local_mime_type(tmp_path / "img.png") == "image/png"
    assert infer_local_mime_type(tmp_path / "photo.jpg") == "image/jpeg"
    assert infer_local_mime_type(tmp_path / "anim.gif") == "image/gif"
    assert infer_local_mime_type(tmp_path / "raw_pdf", b"%PDF-1.7\n") == "application/pdf"
    assert infer_local_mime_type(tmp_path / "raw_png", b"\x89PNG\r\n\x1a\n") == "image/png"
    assert infer_local_mime_type(tmp_path / "raw_jpg", b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert infer_local_mime_type(tmp_path / "raw_gif", b"GIF89a") == "image/gif"
    assert infer_local_mime_type(tmp_path / "raw_zip", b"PK\x03\x04") == "application/zip"
    assert infer_local_mime_type(tmp_path / "blob.bin", b"\x00\x01\x02") == (
        "application/octet-stream"
    )


def test_local_upload_guard_validate_and_read_success_and_basics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify valid bilingual file reads, allowed_roots enforcement, and input errors."""
    from alfred.services.local_upload_guard import validate_and_read_local_file

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home_dir))
    paths = AlfredPaths.from_env(tmp_path / "repo")

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    bilingual = uploads / "Attestation_d'hébergement_été_2026.pdf"
    bilingual.write_bytes(b"%PDF-1.7 bilingual body")

    resolved, mime, raw = validate_and_read_local_file(
        str(bilingual), paths, allowed_roots=[uploads]
    )
    assert resolved == bilingual.resolve()
    assert mime == "application/pdf" and raw == b"%PDF-1.7 bilingual body"

    outside = tmp_path / "other" / "Report_2026.txt"
    outside.parent.mkdir()
    outside.write_text("Hello world", encoding="utf-8")
    with pytest.raises(PermissionError):
        validate_and_read_local_file(str(outside), paths, allowed_roots=[uploads])

    for bad in ("", "   ", f"{uploads}/a\x00b.pdf", f"{uploads}/a\nb.pdf", f"{uploads}/a\x85b.pdf"):
        with pytest.raises(ValueError):
            validate_and_read_local_file(bad, paths)
    with pytest.raises(FileNotFoundError):
        validate_and_read_local_file(str(uploads / "missing.pdf"), paths)
    with pytest.raises(ValueError):
        validate_and_read_local_file(str(uploads), paths)


def test_local_upload_guard_blocks_forbidden_paths_and_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify PermissionError on all forbidden directories, Antigravity internals, and secrets."""
    from alfred.services.local_upload_guard import (
        FORBIDDEN_SECRET_FILENAMES,
        FORBIDDEN_SECRET_SUFFIXES,
        validate_and_read_local_file,
    )

    home_dir = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home_dir))
    paths = AlfredPaths.from_env(tmp_path / "repo")

    forbidden_dirs = [
        paths.secrets_dir, paths.signature_vault_dir, paths.settings_path.parent,
        paths.state_dir, paths.cache_dir, paths.root_dir / ".git",
        home_dir / ".ssh", home_dir / ".gnupg", home_dir / ".aws", home_dir / ".config" / "gcloud",
        home_dir / ".gemini" / "antigravity-cli" / "conversations",
        home_dir / ".gemini" / "antigravity-cli" / "annotations",
        home_dir / ".gemini" / "antigravity-cli" / "log",
        tmp_path / "work" / ".system_generated" / "logs",
        tmp_path / "work" / ".git" / "objects",
        tmp_path / "work" / "signature_vault",
    ]
    for d in forbidden_dirs:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / "sample.txt"
        probe.write_text("sensitive", encoding="utf-8")
        with pytest.raises(PermissionError):
            validate_and_read_local_file(str(probe), paths)

    safe_dir = tmp_path / "safe"
    safe_dir.mkdir()
    secret_names = [
        *FORBIDDEN_SECRET_FILENAMES, ".env", ".env.production", "client_secret_999.json",
        "conversation_summaries.db", "conversation_summaries.db-wal",
        *(f"cert{sfx}" for sfx in FORBIDDEN_SECRET_SUFFIXES),
    ]
    for name in secret_names:
        candidate = safe_dir / name
        candidate.write_bytes(b"DUMMY_SECRET_MATERIAL")
        with pytest.raises(PermissionError):
            validate_and_read_local_file(str(candidate), paths)
    with pytest.raises(PermissionError):
        validate_and_read_local_file("/etc/passwd", paths)


def test_drive_upload_service_create_dedup_and_nfc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify upload create, deduplication, atomic drive_index, ledger, audit, and NFC."""
    _, store, client, up_svc = _wire_upload_svc(tmp_path, monkeypatch)
    local_file = tmp_path / "Report_2026.pdf"
    local_file.write_bytes(b"%PDF-1.7 first")
    nfd_name = "Attestation_d'he\u0301bergement_e\u0301te\u0301_2026.pdf"
    nfc_name = "Attestation_d'hébergement_été_2026.pdf"

    res1 = up_svc.upload_local_file(str(local_file), "fld_target_1", target_name=nfd_name)
    assert res1.deduplicated is False and res1.updated is False
    assert res1.drive_name == nfc_name and res1.path == f"/01_Admin/{nfc_name}"
    assert res1.mime_type == "application/pdf" and res1.size_bytes == len(b"%PDF-1.7 first")
    assert "\\'" in client.list_queries[-1]
    assert store.drive_index.load().start_page_token == "tok_keep"
    ledger_ev = store.drive_watcher_ledger.load().events[res1.drive_file_id]
    assert ledger_ev.origin == "alfred_self_mutation" and ledger_ev.outcome == "UPLOAD_LOCAL_FILE"
    assert len(store.drive_governance_audit.read_all()) == 1

    res_dedup = up_svc.upload_local_file(str(local_file), "fld_target_1", target_name=nfc_name)
    assert res_dedup.deduplicated is True and res_dedup.updated is False
    assert res_dedup.drive_file_id == res1.drive_file_id
    assert len(client.create_calls) == 1 and len(client.update_calls) == 0
    assert len(store.drive_governance_audit.read_all()) == 1


def test_drive_upload_service_overwrite_invalidates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify overwrite updates Drive file, invalidates drive_read_cache, and logs audit."""
    _, store, client, up_svc = _wire_upload_svc(tmp_path, monkeypatch)
    local_file = tmp_path / "Report_2026.pdf"
    local_file.write_bytes(b"%PDF-1.7 v1")
    created = up_svc.upload_local_file(str(local_file), "fld_target_1")

    store.drive_read_cache.save(
        DriveReadCache(
            items={
                created.drive_file_id: DriveCachedContent(
                    file_id=created.drive_file_id, modified_time="old",
                    extraction_method="pypdf_native_text", text="stale text",
                ),
                "other_id": DriveCachedContent(
                    file_id="other_id", modified_time="t1",
                    extraction_method="raw_utf8", text="keep me",
                ),
            }
        )
    )
    local_file.write_bytes(b"%PDF-1.7 updated v2")
    updated = up_svc.upload_local_file(str(local_file), "fld_target_1", overwrite=True)
    assert updated.deduplicated is False and updated.updated is True
    assert len(client.update_calls) == 1
    cache_after = store.drive_read_cache.load().items
    assert created.drive_file_id not in cache_after and "other_id" in cache_after
    assert len(store.drive_governance_audit.read_all()) == 2


def test_drive_upload_service_validation_and_protected_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify input validation, target_name rules, folder checks, and protected rejects."""
    from alfred.services.drive_upload_service import DriveUploadService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    store = StateStore(paths)
    store.bookmarks.save(GoogleSyncBookmarks(referentiel_folder_id="fld_ref_bm"))
    settings = AlfredSettings(security=SecurityConfig(protected_signature_drive_ids=["fld_sig"]))
    client = _FakeDriveClient()
    client.items = {
        "fld_ok": {"id": "fld_ok", "name": "Ok", "mimeType": FOLDER_MIME, "parents": []},
        "fld_sig": {"id": "fld_sig", "name": "Vault", "mimeType": FOLDER_MIME, "parents": []},
        "fld_trashed": {
            "id": "fld_trashed", "name": "Old", "mimeType": FOLDER_MIME,
            "parents": [], "trashed": True,
        },
        "file_not_fld": {
            "id": "file_not_fld", "name": "x.pdf", "mimeType": "application/pdf", "parents": [],
        },
        "fld_ref_bm": {
            "id": "fld_ref_bm", "name": "_ALFRED_REFERENTIEL_",
            "mimeType": FOLDER_MIME, "parents": [],
        },
    }
    drive_svc = DriveService(paths, settings, store, drive_client=client)
    up_svc = DriveUploadService(paths, settings, store, drive_svc)
    local_file = tmp_path / "Report_2026.pdf"
    local_file.write_bytes(b"%PDF-1.7")

    for bad_path, bad_parent in (
        ("", "fld_ok"), (str(local_file), ""), (str(local_file), "fld_ok\nX"),
        (str(local_file), "fld_ok\rX"), (str(local_file), "fld_ok\x00X"),
    ):
        with pytest.raises(ValueError):
            up_svc.upload_local_file(bad_path, bad_parent)

    for bad_name in ("a/b.pdf", "a\\b.pdf", "a\uff0fb.pdf", "a\u2215b.pdf", "a..b.pdf", "a\x00b"):
        with pytest.raises(ValueError):
            up_svc.upload_local_file(str(local_file), "fld_ok", target_name=bad_name)
    for empty_after_strip in ("...", "\u202e", "\x07"):
        with pytest.raises(ValueError):
            up_svc.upload_local_file(str(local_file), "fld_ok", target_name=empty_after_strip)

    with pytest.raises(PermissionError):
        up_svc.upload_local_file(str(local_file), "fld_ok", target_name="_ALFRED_REFERENTIEL_")
    for bad_parent in ("fld_sig", "fld_ref_bm"):
        with pytest.raises(PermissionError):
            up_svc.upload_local_file(str(local_file), bad_parent)
    for invalid_folder in ("fld_trashed", "file_not_fld"):
        with pytest.raises(ValueError):
            up_svc.upload_local_file(str(local_file), invalid_folder)


def test_drive_cli_upload_parser_constants_and_feature_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify DRIVE_UPLOAD_COMMANDS, strict parser flags, CliController wiring, and gate."""
    from alfred.controllers.app_factory import build_cli_controller
    from alfred.controllers.drive_cli import DRIVE_UPLOAD_COMMANDS

    assert set(DRIVE_UPLOAD_COMMANDS) == {"upload-drive"}
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = AlfredPaths.from_env(tmp_path / "repo")
    store = StateStore(paths)
    fake_up = MagicMock()

    disabled_cfg = AlfredSettings(
        features=FeatureFlagsConfig(drive_knowledge_sync=False, drive_watcher=False)
    )
    ctrl_off = build_cli_controller(
        paths=paths, settings=disabled_cfg, state_store=store, drive_upload_service=fake_up
    )
    assert ctrl_off.run(["upload-drive", "--file", "/tmp/a.pdf", "--parent-id", "fld1"]) == 0
    out_off = json.loads(capsys.readouterr().out)
    assert out_off["status"] == "SKIPPED_DISABLED"
    assert out_off["feature"] == "drive_knowledge_sync"
    fake_up.upload_local_file.assert_not_called()

    from alfred.domain.drive_upload_models import DriveLocalUploadResult

    watcher_only_cfg = AlfredSettings(
        features=FeatureFlagsConfig(drive_knowledge_sync=False, drive_watcher=True)
    )
    fake_up.upload_local_file.return_value = DriveLocalUploadResult(
        source_path="/tmp/a.pdf", source_filename="a.pdf", drive_file_id="drv_1",
        drive_name="b.pdf", parent_id="fld1", mime_type="application/pdf", size_bytes=10,
    )
    ctrl_on = build_cli_controller(
        paths=paths, settings=watcher_only_cfg, state_store=store, drive_upload_service=fake_up
    )
    rc = ctrl_on.run([
        "upload-drive", "--file", "/tmp/a.pdf", "--folder-id", "fld1",
        "--rename", "b.pdf", "--overwrite",
    ])
    assert rc == 0 and json.loads(capsys.readouterr().out)["drive_file_id"] == "drv_1"
    fake_up.upload_local_file.assert_called_once_with(
        "/tmp/a.pdf", "fld1", target_name="b.pdf", overwrite=True
    )
    with pytest.raises(SystemExit):
        ctrl_on.run(["upload-drive", "--fi", "/tmp/a.pdf", "--par", "fld1"])


def test_hook_helpers_constants_and_symbol_preservation() -> None:
    """Verify hook subcommand sets, validate_upload_drive_command, and exported symbols."""
    from scripts import security_hook_helpers as helpers
    from scripts import security_pre_tool_hook as hook

    assert "upload-drive" in hook.INBOX_ALLOWED_SUBCOMMANDS
    assert "upload-drive" in hook.DRIVE_ALLOWED_SUBCOMMANDS
    assert "upload-drive" in hook.DRIVE_WATCHER_ISOLATED_SUBCOMMANDS
    assert "upload-drive" not in hook.DRIVE_EXCLUSIVE_SUBCOMMANDS
    assert callable(helpers.validate_upload_drive_command)
    assert callable(hook.evaluate_pre_tool_event)
    assert "token.json" in hook.PROTECTED_SECRET_TOKENS
