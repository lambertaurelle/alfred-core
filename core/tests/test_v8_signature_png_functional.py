"""Tier-2 functional tests for SignatureVaultService native PNG stamping and precedence."""

from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from alfred.domain.feature_models import FeatureFlagsConfig, SecurityConfig
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.security_models import SignaturePlacementRect, SignatureTicketStatus
from alfred.repositories.state_store import StateStore
from alfred.services.signature_vault_service import SignatureVaultService
from tests.png_test_factory import (
    build_opaque_rgb_signature_png,
    build_rgba_signature_png,
    inspect_pdf_page_images,
)


def _write_multi_page_pdf(target: Path, page_count: int = 1) -> bytes:
    """Create a valid multi-page blank PDF on disk and return its raw bytes."""
    target.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    payload = buf.getvalue()
    target.write_bytes(payload)
    return payload


def _write_marked_vector_pdf(target: Path, line_x: int) -> None:
    """Write a 1-page vector stamp PDF carrying a distinct PDF path endpoint."""
    target.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    page = writer.add_blank_page(width=180, height=60)
    stream = DecodedStreamObject()
    stream.set_data(f"q 1 w 10 10 m {line_x} 50 l S Q\n".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    target.write_bytes(buf.getvalue())


def _write_consent_transcript(target: Path, created_at: str) -> Path:
    """Create a JSONL transcript file recording an explicit post-ticket user turn."""
    target.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": created_at}) + "\n",
        encoding="utf-8",
    )
    return target


def _build_enabled_service(
    tmp_path: Path,
    *,
    security: SecurityConfig | None = None,
) -> tuple[AlfredPaths, StateStore, SignatureVaultService]:
    """Instantiate SignatureVaultService with signature_delegation enabled in tmp_path."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(
        features=FeatureFlagsConfig(signature_delegation=True),
        security=security or SecurityConfig(),
    )
    store = StateStore(paths)
    return paths, store, SignatureVaultService(paths, settings, store)


def test_signature_vault_service_stamps_rgba_signature_png_end_to_end(tmp_path: Path) -> None:
    """Verify prepare works without vault and apply embeds RGBA /Image + /SMask on page."""
    paths, store, svc = _build_enabled_service(tmp_path)
    source_pdf = tmp_path / "mandate.pdf"
    _write_multi_page_pdf(source_pdf, page_count=1)

    assert not paths.signature_vault_dir.exists()
    rect = SignaturePlacementRect(page_index=0, x=340.0, y=80.0, width=150.0, height=55.0)
    ticket = svc.prepare_signature(
        source_pdf, rect=rect, reason="Sign mandate", workspace="alfred-life"
    )

    preview_reader = PdfReader(ticket.preview_pdf_path)
    assert inspect_pdf_page_images(preview_reader.pages[0]) == []

    png_bytes, expected_rgb, expected_alpha = build_rgba_signature_png(24, 12)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_bytes)

    transcript = _write_consent_transcript(tmp_path / "consent.jsonl", ticket.created_at)
    signed_path = svc.apply_signature(
        ticket.request_id,
        workspace="alfred-life",
        transcript_path=transcript,
    )
    assert signed_path.is_file()
    persisted = store.signature_requests.load().requests[ticket.request_id]
    assert persisted.status == SignatureTicketStatus.CONSUMED
    audits = store.signature_audit.read_all()
    assert any(ev.action == "APPLY" and ev.request_id == ticket.request_id for ev in audits)

    signed_reader = PdfReader(str(signed_path))
    imgs = inspect_pdf_page_images(signed_reader.pages[0])
    assert len(imgs) == 1
    assert (imgs[0]["width"], imgs[0]["height"], imgs[0]["color_space"]) == (24, 12, "/DeviceRGB")
    assert imgs[0]["data"] == expected_rgb
    assert imgs[0]["has_smask"] is True
    assert imgs[0]["smask"]["data"] == expected_alpha
    contents = signed_reader.pages[0].get_contents()
    assert contents is not None and b"cm" in contents.get_data() and b"Do" in contents.get_data()


def test_signature_vault_service_supports_signature_stamp_png_fallback(tmp_path: Path) -> None:
    """Verify signature_stamp.png is used when primary PDF and signature.png are absent."""
    paths, _, svc = _build_enabled_service(tmp_path)
    source_pdf = tmp_path / "resolution.pdf"
    _write_multi_page_pdf(source_pdf, page_count=1)
    png_bytes, expected_rgb, expected_alpha = build_rgba_signature_png(18, 9)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature_stamp.png").write_bytes(png_bytes)

    ticket = svc.prepare_signature(source_pdf, workspace="alfred-life")
    transcript = _write_consent_transcript(tmp_path / "consent.jsonl", ticket.created_at)
    signed_path = svc.apply_signature(
        ticket.request_id, workspace="alfred-life", transcript_path=transcript
    )

    imgs = inspect_pdf_page_images(PdfReader(str(signed_path)).pages[0])
    assert len(imgs) == 1
    assert (imgs[0]["width"], imgs[0]["height"]) == (18, 9)
    assert imgs[0]["data"] == expected_rgb
    assert imgs[0]["smask"]["data"] == expected_alpha


def test_signature_vault_precedence_pdf_over_png_and_primary_over_fallback(tmp_path: Path) -> None:
    """Verify order: signature.pdf > signature_stamp.pdf > signature.png > signature_stamp.png."""
    paths, _, svc = _build_enabled_service(tmp_path)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    png_primary, rgb_primary, _ = build_rgba_signature_png(24, 12)
    png_fallback, _, _ = build_rgba_signature_png(14, 8)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_primary)
    (paths.signature_vault_dir / "signature_stamp.png").write_bytes(png_fallback)

    doc_a = tmp_path / "doc_a.pdf"
    _write_multi_page_pdf(doc_a)
    tk_a = svc.prepare_signature(doc_a, workspace="alfred-life")
    tr_a = _write_consent_transcript(tmp_path / "tr_a.jsonl", tk_a.created_at)
    out_a = svc.apply_signature(tk_a.request_id, workspace="alfred-life", transcript_path=tr_a)
    imgs_a = inspect_pdf_page_images(PdfReader(str(out_a)).pages[0])
    assert len(imgs_a) == 1 and (imgs_a[0]["width"], imgs_a[0]["data"]) == (24, rgb_primary)

    _write_marked_vector_pdf(paths.signature_vault_dir / "signature_stamp.pdf", 171)
    doc_b = tmp_path / "doc_b.pdf"
    _write_multi_page_pdf(doc_b)
    tk_b = svc.prepare_signature(doc_b, workspace="alfred-life")
    tr_b = _write_consent_transcript(tmp_path / "tr_b.jsonl", tk_b.created_at)
    out_b = svc.apply_signature(tk_b.request_id, workspace="alfred-life", transcript_path=tr_b)
    page_b = PdfReader(str(out_b)).pages[0]
    assert inspect_pdf_page_images(page_b) == []
    cs_b = page_b.get_contents()
    assert cs_b is not None and b"171 50 l" in cs_b.get_data()

    _write_marked_vector_pdf(paths.signature_vault_dir / "signature.pdf", 163)
    doc_c = tmp_path / "doc_c.pdf"
    _write_multi_page_pdf(doc_c)
    tk_c = svc.prepare_signature(doc_c, workspace="alfred-life")
    tr_c = _write_consent_transcript(tmp_path / "tr_c.jsonl", tk_c.created_at)
    out_c = svc.apply_signature(tk_c.request_id, workspace="alfred-life", transcript_path=tr_c)
    page_c = PdfReader(str(out_c)).pages[0]
    cs_c = page_c.get_contents()
    assert cs_c is not None
    assert b"163 50 l" in cs_c.get_data() and b"171 50 l" not in cs_c.get_data()


def test_signature_vault_multipage_rect_page_index_isolation(tmp_path: Path) -> None:
    """Verify stamping a 3-page PDF at page_index=1 leaves pages 0 and 2 untouched."""
    paths, _, svc = _build_enabled_service(tmp_path)
    png_bytes, expected_rgb, expected_alpha = build_rgba_signature_png(22, 10)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_bytes)

    source_pdf = tmp_path / "three_pages.pdf"
    _write_multi_page_pdf(source_pdf, page_count=3)
    rect = SignaturePlacementRect(page_index=1, x=280.0, y=95.0, width=145.0, height=52.0)
    ticket = svc.prepare_signature(source_pdf, rect=rect, workspace="alfred-life")
    transcript = _write_consent_transcript(tmp_path / "consent.jsonl", ticket.created_at)
    signed_path = svc.apply_signature(
        ticket.request_id, workspace="alfred-life", transcript_path=transcript
    )

    reader = PdfReader(str(signed_path))
    assert len(reader.pages) == 3
    assert inspect_pdf_page_images(reader.pages[0]) == []
    assert inspect_pdf_page_images(reader.pages[2]) == []
    imgs_mid = inspect_pdf_page_images(reader.pages[1])
    assert len(imgs_mid) == 1
    assert imgs_mid[0]["data"] == expected_rgb
    assert imgs_mid[0]["smask"]["data"] == expected_alpha


def test_signature_vault_png_ancillary_text_metadata_never_leaks_to_signed_pdf(
    tmp_path: Path,
) -> None:
    """Verify PNG tEXt metadata chunks are stripped and never appear in the signed PDF."""
    paths, _, svc = _build_enabled_service(tmp_path)
    secret_marker = "VAULT_PRIVATE_META_MARKER_9941"
    png_bytes, _, _ = build_rgba_signature_png(20, 10, text_marker=secret_marker)
    assert secret_marker.encode("latin-1") in png_bytes

    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_bytes)
    source_pdf = tmp_path / "agreement.pdf"
    _write_multi_page_pdf(source_pdf)

    ticket = svc.prepare_signature(source_pdf, workspace="alfred-life")
    transcript = _write_consent_transcript(tmp_path / "consent.jsonl", ticket.created_at)
    signed_path = svc.apply_signature(
        ticket.request_id, workspace="alfred-life", transcript_path=transcript
    )

    raw_signed = signed_path.read_bytes()
    assert secret_marker.encode("latin-1") not in raw_signed
    reader = PdfReader(io.BytesIO(raw_signed))
    assert len(inspect_pdf_page_images(reader.pages[0])) == 1
    for obj_ref in reader.xref.values():
        for obj_id in obj_ref:
            pdf_obj: Any = reader.get_object(obj_id)
            if hasattr(pdf_obj, "get_data"):
                assert secret_marker.encode("latin-1") not in pdf_obj.get_data()


def test_signature_vault_opaque_png_white_background_removal_and_opt_out(tmp_path: Path) -> None:
    """Verify opaque scanned PNG gets soft-alpha white knockout by default and none when None."""
    opaque_png = build_opaque_rgb_signature_png(20, 10)

    root_on = tmp_path / "knockout_on"
    paths_on, _, svc_on = _build_enabled_service(root_on)
    paths_on.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths_on.signature_vault_dir / "signature.png").write_bytes(opaque_png)
    doc_on = root_on / "scan_on.pdf"
    _write_multi_page_pdf(doc_on)
    tk_on = svc_on.prepare_signature(doc_on, workspace="alfred-life")
    tr_on = _write_consent_transcript(root_on / "tr_on.jsonl", tk_on.created_at)
    signed_on = svc_on.apply_signature(
        tk_on.request_id, workspace="alfred-life", transcript_path=tr_on
    )

    imgs_on = inspect_pdf_page_images(PdfReader(str(signed_on)).pages[0])
    assert len(imgs_on) == 1 and imgs_on[0]["has_smask"] is True
    alpha_plane: bytes = imgs_on[0]["smask"]["data"]
    assert alpha_plane[0] == 0
    assert alpha_plane[5 * 20 + 10] == 255
    assert 0 < alpha_plane[4 * 20 + 10] < 255

    root_off = tmp_path / "knockout_off"
    paths_off, _, svc_off = _build_enabled_service(
        root_off,
        security=SecurityConfig(signature_png_white_threshold=None),
    )
    paths_off.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths_off.signature_vault_dir / "signature.png").write_bytes(opaque_png)
    doc_off = root_off / "scan_off.pdf"
    _write_multi_page_pdf(doc_off)
    tk_off = svc_off.prepare_signature(doc_off, workspace="alfred-life")
    tr_off = _write_consent_transcript(root_off / "tr_off.jsonl", tk_off.created_at)
    signed_off = svc_off.apply_signature(
        tk_off.request_id, workspace="alfred-life", transcript_path=tr_off
    )

    imgs_off = inspect_pdf_page_images(PdfReader(str(signed_off)).pages[0])
    assert len(imgs_off) == 1 and imgs_off[0]["has_smask"] is False


def test_signature_vault_png_stamping_creates_zero_disk_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PNG decoding, PDF stamp synthesis, and page overlay run 100% in RAM."""
    paths, _, svc = _build_enabled_service(tmp_path)
    png_bytes, _, _ = build_rgba_signature_png(20, 10)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(png_bytes)

    source_pdf = tmp_path / "ram_only.pdf"
    _write_multi_page_pdf(source_pdf)
    ticket = svc.prepare_signature(source_pdf, workspace="alfred-life")
    transcript = _write_consent_transcript(tmp_path / "consent.jsonl", ticket.created_at)

    real_mkstemp = tempfile.mkstemp
    state_dir_resolved = paths.state_dir.resolve()

    def _guard_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        """Permit atomic state_store JSON writes while forbidding stamp/PDF temp files."""
        raw_dir = kwargs.get("dir")
        if raw_dir is not None and Path(raw_dir).resolve().is_relative_to(state_dir_resolved):
            return real_mkstemp(*args, **kwargs)
        raise AssertionError("Disk temporary files are forbidden during signature stamping")

    def _forbid_named_tempfile(*_args: object, **_kwargs: object) -> Any:
        """Fail immediately if NamedTemporaryFile is called during signature stamping."""
        raise AssertionError("NamedTemporaryFile is forbidden during signature stamping")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _forbid_named_tempfile)
    monkeypatch.setattr(tempfile, "mkstemp", _guard_mkstemp)

    before_files = {
        p for p in tmp_path.rglob("*") if p.is_file() and not p.is_relative_to(paths.state_dir)
    }
    signed_path = svc.apply_signature(
        ticket.request_id, workspace="alfred-life", transcript_path=transcript
    )
    after_files = {
        p for p in tmp_path.rglob("*") if p.is_file() and not p.is_relative_to(paths.state_dir)
    }
    assert after_files - before_files == {signed_path}
    assert len(inspect_pdf_page_images(PdfReader(str(signed_path)).pages[0])) == 1
