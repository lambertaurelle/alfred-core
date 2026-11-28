"""Tier-3 E2E CLI and PreToolUse hook tests for native PNG signature stamping."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from pypdf import PdfReader, PdfWriter

from alfred.controllers.cli_controller import build_cli_controller
from alfred.domain.models import AlfredPaths
from tests.png_test_factory import (
    build_opaque_rgb_signature_png,
    build_rgba_signature_png,
    inspect_pdf_page_images,
)


def _write_pdf(target: Path, pages: int = 1) -> bytes:
    """Write a multi-page blank PDF document to target and return its raw bytes."""
    target.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    raw = buf.getvalue()
    target.write_bytes(raw)
    return raw


def _write_settings_yaml(
    paths: AlfredPaths,
    *,
    signature_delegation: bool = True,
    include_threshold: bool = False,
    white_threshold: int | None = 245,
) -> None:
    """Write an isolated instance/config/settings.yaml file for CLI E2E tests."""
    paths.settings_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "features": {"signature_delegation": signature_delegation},
    }
    if include_threshold:
        payload["security"] = {"signature_png_white_threshold": white_threshold}
    paths.settings_path.write_text(yaml.safe_dump(payload), encoding="utf-8")


def _run_cli_json(
    root: Path,
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    """Execute CliController.run(argv) against root and return parsed JSON stdout."""
    rc = build_cli_controller(root_override=str(root)).run(argv)
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert isinstance(parsed, dict)
    return parsed


def _invoke_worktree_pre_tool_hook(
    tool_name: str,
    tool_input: Mapping[str, object],
    cwd: str,
) -> dict[str, object]:
    """Run worktree core/scripts/security_pre_tool_hook.py with a JSON event on stdin."""
    hook_path = Path(__file__).resolve().parents[1] / "scripts" / "security_pre_tool_hook.py"
    assert hook_path.is_file(), f"Missing worktree PreToolUse hook: {hook_path}"
    stdin_payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "cwd": cwd,
            "tool_input": dict(tool_input),
        }
    )
    proc = subprocess.run(
        [sys.executable, str(hook_path)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, f"Hook exited {proc.returncode}: {proc.stderr}"
    verdict = json.loads(proc.stdout)
    assert isinstance(verdict, dict)
    return verdict


def test_cli_e2e_prepare_and_apply_signature_with_rgba_png(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Run full CLI prepare-signature -> consent -> apply-signature flow with RGBA PNG."""
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    monkeypatch.delenv("ALFRED_TRANSCRIPT_PATH", raising=False)
    paths = AlfredPaths.from_env(tmp_path)
    _write_settings_yaml(paths, signature_delegation=True)

    contract_pdf = tmp_path / "docs" / "contract.pdf"
    expected_sha = hashlib.sha256(_write_pdf(contract_pdf, pages=2)).hexdigest()

    prep_argv = [
        "prepare-signature", "--pdf", str(contract_pdf), "--page", "1",
        "--x", "320", "--y", "85", "--width", "150", "--height", "55",
        "--reason", "Approve family office mandate", "--workspace", "alfred-life",
    ]
    prep_json = _run_cli_json(tmp_path, prep_argv, capsys)
    assert prep_json["status"] == "PENDING_CONSENT"
    assert prep_json["document_sha256"] == expected_sha
    preview_reader = PdfReader(prep_json["preview_pdf_path"])
    assert inspect_pdf_page_images(preview_reader.pages[0]) == []
    assert inspect_pdf_page_images(preview_reader.pages[1]) == []

    png_bytes, expected_rgb, expected_alpha = build_rgba_signature_png(24, 12)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_bytes)

    transcript = tmp_path / "consent_turn.jsonl"
    transcript.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": prep_json["created_at"]}) + "\n",
        encoding="utf-8",
    )
    apply_argv = [
        "apply-signature", "--request-id", str(prep_json["request_id"]),
        "--workspace", "alfred-life", "--transcript", str(transcript),
    ]
    apply_json = _run_cli_json(tmp_path, apply_argv, capsys)
    assert apply_json["status"] == "SIGNED"

    signed_reader = PdfReader(apply_json["signed_pdf_path"])
    assert len(signed_reader.pages) == 2
    assert inspect_pdf_page_images(signed_reader.pages[0]) == []
    imgs = inspect_pdf_page_images(signed_reader.pages[1])
    assert len(imgs) == 1 and imgs[0]["color_space"] == "/DeviceRGB"
    assert imgs[0]["data"] == expected_rgb
    assert imgs[0]["has_smask"] is True and imgs[0]["smask"]["data"] == expected_alpha


def test_cli_e2e_settings_yaml_white_threshold_controls_opaque_png_smask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify settings.yaml signature_png_white_threshold drives CLI opaque PNG SMask behavior."""
    opaque_png = build_opaque_rgb_signature_png(20, 10)

    root_on = tmp_path / "cli_knockout_on"
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(root_on))
    paths_on = AlfredPaths.from_env(root_on)
    _write_settings_yaml(paths_on, include_threshold=True, white_threshold=242)
    paths_on.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths_on.signature_vault_dir / "signature.png").write_bytes(opaque_png)
    pdf_on = root_on / "letter_on.pdf"
    _write_pdf(pdf_on)

    tk_on = _run_cli_json(
        root_on, ["prepare-signature", "--pdf", str(pdf_on), "--workspace", "alfred-life"], capsys
    )
    tr_on = root_on / "tr_on.jsonl"
    tr_on.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": tk_on["created_at"]}) + "\n",
        encoding="utf-8",
    )
    res_on = _run_cli_json(
        root_on,
        ["apply-signature", "--request-id", str(tk_on["request_id"]), "--transcript", str(tr_on)],
        capsys,
    )
    imgs_on = inspect_pdf_page_images(PdfReader(res_on["signed_pdf_path"]).pages[0])
    assert len(imgs_on) == 1 and imgs_on[0]["has_smask"] is True
    assert imgs_on[0]["smask"]["data"][0] == 0
    assert imgs_on[0]["smask"]["data"][5 * 20 + 10] == 255

    root_off = tmp_path / "cli_knockout_off"
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(root_off))
    paths_off = AlfredPaths.from_env(root_off)
    _write_settings_yaml(paths_off, include_threshold=True, white_threshold=None)
    paths_off.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths_off.signature_vault_dir / "signature.png").write_bytes(opaque_png)
    pdf_off = root_off / "letter_off.pdf"
    _write_pdf(pdf_off)

    tk_off = _run_cli_json(
        root_off, ["prepare-signature", "--pdf", str(pdf_off), "--workspace", "alfred-life"], capsys
    )
    tr_off = root_off / "tr_off.jsonl"
    tr_off.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": tk_off["created_at"]}) + "\n",
        encoding="utf-8",
    )
    res_off = _run_cli_json(
        root_off,
        ["apply-signature", "--request-id", str(tk_off["request_id"]), "--transcript", str(tr_off)],
        capsys,
    )
    imgs_off = inspect_pdf_page_images(PdfReader(res_off["signed_pdf_path"]).pages[0])
    assert len(imgs_off) == 1 and imgs_off[0]["has_smask"] is False


def test_cli_e2e_env_transcript_with_signature_stamp_png(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI apply-signature honors ALFRED_TRANSCRIPT_PATH with signature_stamp.png."""
    monkeypatch.setenv("ALFRED_ROOT_DIR", str(tmp_path))
    paths = AlfredPaths.from_env(tmp_path)
    _write_settings_yaml(paths, signature_delegation=True)
    png_bytes, expected_rgb, expected_alpha = build_rgba_signature_png(16, 8)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature_stamp.png").write_bytes(png_bytes)

    doc_pdf = tmp_path / "memo.pdf"
    _write_pdf(doc_pdf)
    tk = _run_cli_json(
        tmp_path, ["prepare-signature", "--pdf", str(doc_pdf), "--workspace", "alfred-life"], capsys
    )
    env_transcript = tmp_path / "env_transcript.jsonl"
    env_transcript.write_text(
        json.dumps({"type": "USER_INPUT", "created_at": tk["created_at"]}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ALFRED_TRANSCRIPT_PATH", str(env_transcript))

    res = _run_cli_json(
        tmp_path,
        ["apply-signature", "--request-id", str(tk["request_id"]), "--workspace", "alfred-life"],
        capsys,
    )
    imgs = inspect_pdf_page_images(PdfReader(res["signed_pdf_path"]).pages[0])
    assert len(imgs) == 1
    assert imgs[0]["data"] == expected_rgb and imgs[0]["smask"]["data"] == expected_alpha


def test_pre_tool_use_hook_gates_apply_signature_and_denies_png_vault_paths() -> None:
    """Verify worktree PreToolUse hook blocks PNG vault access and enforces workspace gates."""
    worktree_root = Path(__file__).resolve().parents[2]
    life_cwd = str(worktree_root / "core" / "workspaces" / "alfred-life")
    inbox_cwd = str(worktree_root / "core" / "workspaces" / "alfred-inbox")
    drive_cwd = str(worktree_root / "core" / "workspaces" / "alfred-drive")

    vault_png = str(worktree_root / "instance" / "secrets" / "signature_vault" / "signature.png")
    vault_stamp_png = str(
        worktree_root / "instance" / "secrets" / "signature_vault" / "signature_stamp.png"
    )
    read_res = _invoke_worktree_pre_tool_hook("read_file", {"Path": vault_png}, life_cwd)
    assert read_res["decision"] == "deny"
    write_res = _invoke_worktree_pre_tool_hook(
        "write_file", {"Path": vault_stamp_png}, life_cwd
    )
    assert write_res["decision"] == "deny"
    cp_res = _invoke_worktree_pre_tool_hook(
        "run_command", {"CommandLine": f"cp {vault_png} /tmp/out.png"}, life_cwd
    )
    assert cp_res["decision"] == "deny"

    apply_cmd = {"CommandLine": "/root/Alfred/.venv/bin/alfred apply-signature --request-id sig-1"}
    prep_cmd = {"CommandLine": "/root/Alfred/.venv/bin/alfred prepare-signature --pdf doc.pdf"}
    life_apply = _invoke_worktree_pre_tool_hook("run_command", apply_cmd, life_cwd)
    assert life_apply["decision"] == "force_ask"
    assert _invoke_worktree_pre_tool_hook("run_command", apply_cmd, inbox_cwd)["decision"] == "deny"
    assert _invoke_worktree_pre_tool_hook("run_command", apply_cmd, drive_cwd)["decision"] == "deny"
    assert _invoke_worktree_pre_tool_hook("run_command", prep_cmd, life_cwd)["decision"] == "allow"
    assert _invoke_worktree_pre_tool_hook("run_command", prep_cmd, inbox_cwd)["decision"] == "deny"
    assert _invoke_worktree_pre_tool_hook("run_command", prep_cmd, drive_cwd)["decision"] == "deny"
