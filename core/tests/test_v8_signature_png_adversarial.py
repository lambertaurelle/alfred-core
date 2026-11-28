"""Swarm 3-axis adversarial, DoS, security-invariant, and fuzz tests for PNG stamping."""

from __future__ import annotations

import io
import json
import random
import struct
import tracemalloc
import zlib
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader, PdfWriter

from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.security_models import SignatureTicketStatus
from alfred.repositories.state_store import StateStore
from alfred.services.signature_vault_service import (
    SignatureFeatureDisabledError,
    SignatureVaultService,
)
from tests.png_test_factory import (
    PNG_MAGIC,
    build_png_bytes,
    build_rgba_signature_png,
    build_streaming_zlib_bomb_png,
    inspect_pdf_page_images,
    pack_png_chunk,
)


def _load_decoder_classes() -> tuple[Any, Any]:
    """Import PngStampDecoder and PngStampDecodeError from png_stamp_decoder."""
    from alfred.services.png_stamp_decoder import PngStampDecodeError, PngStampDecoder

    return PngStampDecoder, PngStampDecodeError


def _load_decoded_png_cls() -> Any:
    """Import DecodedPngImage from alfred.domain.security_models."""
    from alfred.domain.security_models import DecodedPngImage

    return DecodedPngImage


def _load_decoder_and_model() -> tuple[Any, Any, Any]:
    """Return (PngStampDecoder, PngStampDecodeError, DecodedPngImage) tuple."""
    decoder_cls, decode_err = _load_decoder_classes()
    return decoder_cls, decode_err, _load_decoded_png_cls()


def _write_one_page_pdf(target: Path) -> None:
    """Write a minimal 1-page unsigned PDF file for vault security tests."""
    target.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    target.write_bytes(buf.getvalue())


def _mutate_bytes(seed_data: bytes, rng: random.Random, step: int) -> bytes:
    """Produce a deterministic adversarial byte mutation from a valid PNG seed."""
    buf = bytearray(seed_data)
    mode = step % 5
    if mode == 0 and buf:
        idx = rng.randrange(len(buf))
        buf[idx] ^= 1 << rng.randrange(8)
        return bytes(buf)
    if mode == 1:
        cut = rng.randrange(0, len(buf))
        return bytes(buf[:cut])
    if mode == 2 and len(buf) > 4:
        start = rng.randrange(len(buf) - 2)
        end = min(len(buf), start + rng.randint(1, 16))
        del buf[start:end]
        return bytes(buf)
    if mode == 3:
        pos = rng.randrange(len(buf) + 1)
        noise = bytes(rng.randrange(256) for _ in range(rng.randint(1, 12)))
        return bytes(buf[:pos]) + noise + bytes(buf[pos:])
    for _ in range(rng.randint(2, 6)):
        if buf:
            buf[rng.randrange(len(buf))] = rng.randrange(256)
    return bytes(buf)


def test_axis1_bad_magic_malformed_ihdr_and_zero_dimensions() -> None:
    """Reject bad PNG signatures, non-first/wrong-size IHDR, bad methods, and zero sizes."""
    decoder_cls, decode_err, _ = _load_decoder_and_model()
    decoder = decoder_cls()
    valid = build_png_bytes(2, 2, [[10, 20], [30, 40]], color_type=0, bit_depth=8)

    bad_inputs = [
        b"",
        b"\x89PNG",
        b"\xff\xd8\xff\xe0\x00\x10JFIF",
        b"%PDF-1.7\n",
        b"\x88PNG\r\n\x1a\n" + valid[8:],
        PNG_MAGIC + pack_png_chunk(b"tEXt", b"k\x00v") + valid[8:],
        PNG_MAGIC + pack_png_chunk(b"IHDR", b"\x00" * 12) + pack_png_chunk(b"IEND", b""),
        PNG_MAGIC + pack_png_chunk(b"IHDR", b"\x00" * 14) + pack_png_chunk(b"IEND", b""),
        build_png_bytes(2, 2, [[1, 2], [3, 4]], color_type=0, compression_method=1),
        build_png_bytes(2, 2, [[1, 2], [3, 4]], color_type=0, filter_method=1),
        build_png_bytes(0, 4, [], color_type=0, bit_depth=8),
        build_png_bytes(4, 0, [], color_type=0, bit_depth=8),
        build_png_bytes(0, 0, [], color_type=0, bit_depth=8),
    ]
    for payload in bad_inputs:
        with pytest.raises(decode_err):
            decoder.decode(payload)


def test_axis1_bad_crc_truncated_chunks_missing_idat_iend_and_unknown_critical() -> None:
    """Reject bad CRCs, truncated chunk lengths, missing IDAT/IEND, and unknown criticals."""
    decoder_cls, decode_err, _ = _load_decoder_and_model()
    decoder = decoder_cls()
    ihdr_ok = pack_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 3, 0, 0, 0))
    plte_ok = pack_png_chunk(b"PLTE", b"\x10\x20\x30")
    idat_raw = zlib.compress(b"\x00\x00")
    idat_ok = pack_png_chunk(b"IDAT", idat_raw)
    iend_ok = pack_png_chunk(b"IEND", b"")

    bad_crc_ihdr = pack_png_chunk(
        b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 3, 0, 0, 0), crc_override=0x12345678
    )
    bad_crc_plte = pack_png_chunk(b"PLTE", b"\x10\x20\x30", crc_override=0x12345678)
    bad_crc_trns = pack_png_chunk(b"tRNS", b"\x80", crc_override=0x12345678)
    bad_crc_idat = pack_png_chunk(b"IDAT", idat_raw, crc_override=0x12345678)
    oversized_len = pack_png_chunk(b"IDAT", idat_raw, length_override=999_999)

    corrupt_streams = [
        PNG_MAGIC + bad_crc_ihdr + plte_ok + idat_ok + iend_ok,
        PNG_MAGIC + ihdr_ok + bad_crc_plte + idat_ok + iend_ok,
        PNG_MAGIC + ihdr_ok + plte_ok + bad_crc_trns + idat_ok + iend_ok,
        PNG_MAGIC + ihdr_ok + plte_ok + bad_crc_idat + iend_ok,
        PNG_MAGIC + ihdr_ok + plte_ok + oversized_len + iend_ok,
        (PNG_MAGIC + ihdr_ok + plte_ok + idat_ok + iend_ok)[:-5],
        build_png_bytes(2, 2, [[1, 2], [3, 4]], color_type=0, include_iend=False),
        PNG_MAGIC + ihdr_ok + plte_ok + iend_ok,
        PNG_MAGIC + ihdr_ok + plte_ok + pack_png_chunk(b"IDAT", b"") + iend_ok,
        build_png_bytes(
            2, 2, [[1, 2], [3, 4]], color_type=0, extra_chunks_before_idat=[(b"BLAH", b"x")]
        ),
    ]
    for stream in corrupt_streams:
        with pytest.raises(decode_err):
            decoder.decode(stream)

    ancillary_ok = build_png_bytes(
        2, 1, [[12, 34]], color_type=0, extra_chunks_before_idat=[(b"bLAH", b"ignored")]
    )
    assert decoder.decode(ancillary_ok).color_samples == bytes([12, 34])


def test_axis1_invalid_color_depths_filter_palette_trns_interlace_and_zlib() -> None:
    """Reject illegal color/depth pairs, filter>=5, bad PLTE/tRNS, Adam7, and bad deflate."""
    decoder_cls, decode_err, _ = _load_decoder_and_model()
    decoder = decoder_cls()

    for ctype, bdepth in ((0, 3), (2, 4), (3, 16), (4, 4), (6, 4), (1, 8), (5, 8), (7, 8)):
        bad_pair = build_png_bytes(1, 1, [[0, 0, 0, 0]], color_type=ctype, bit_depth=bdepth)
        with pytest.raises(decode_err):
            decoder.decode(bad_pair)

    for bad_filter in (5, 99, 255):
        with pytest.raises(decode_err):
            decoder.decode(build_png_bytes(2, 1, [[10, 20]], color_type=0, row_filters=bad_filter))

    ihdr_idx = pack_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 3, 0, 0, 0))
    idat_idx = pack_png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x01"))
    iend = pack_png_chunk(b"IEND", b"")
    plte_bad_cases = [
        PNG_MAGIC + ihdr_idx + idat_idx + iend,
        PNG_MAGIC + ihdr_idx + pack_png_chunk(b"PLTE", b"") + idat_idx + iend,
        PNG_MAGIC + ihdr_idx + pack_png_chunk(b"PLTE", b"\x01" * 7) + idat_idx + iend,
        PNG_MAGIC + ihdr_idx + pack_png_chunk(b"PLTE", b"\x01" * 771) + idat_idx + iend,
        build_png_bytes(2, 1, [[0, 2]], color_type=3, bit_depth=8, palette=[(1, 2, 3), (4, 5, 6)]),
        build_png_bytes(
            2, 1, [[0, 1]], color_type=3, bit_depth=8, palette=[(1, 2, 3)], trns=b"\x00\xff"
        ),
        build_png_bytes(2, 1, [[10, 20]], color_type=0, bit_depth=8, trns=b"\x01"),
        build_png_bytes(2, 1, [[10, 20]], color_type=0, bit_depth=8, trns=b"\x01\x02\x03"),
        build_png_bytes(1, 1, [[10, 20, 30]], color_type=2, bit_depth=8, trns=b"\x01\x02\x03\x04"),
    ]
    for bad_plte in plte_bad_cases:
        with pytest.raises(decode_err):
            decoder.decode(bad_plte)

    with pytest.raises(decode_err) as adam7_exc:
        decoder.decode(build_png_bytes(2, 2, [[1, 2], [3, 4]], color_type=0, interlace=1))
    assert "interlaced" in str(adam7_exc.value).lower()
    with pytest.raises(decode_err):
        decoder.decode(build_png_bytes(2, 2, [[1, 2], [3, 4]], color_type=0, interlace=2))

    ihdr_g = pack_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0))
    for bad_idat in (
        zlib.compress(b"\x00\x01\x02"),
        b"not-valid-deflate-stream",
        zlib.compress(b"\x00" * 9),
        zlib.compress(b"\x00\x01\x02\x00\x03\x04") + b"TRAILING_GARBAGE",
    ):
        with pytest.raises(decode_err):
            decoder.decode(PNG_MAGIC + ihdr_g + pack_png_chunk(b"IDAT", bad_idat) + iend)


def test_axis2_dimension_pixel_filesize_and_chunk_count_bounds() -> None:
    """Reject oversized dimensions, >4M pixels, >16MiB payloads, and >4096 chunks fast."""
    decoder_cls, decode_err, _ = _load_decoder_and_model()
    decoder = decoder_cls()
    iend = pack_png_chunk(b"IEND", b"")

    for w_px, h_px in ((5000, 10), (10, 5000), (4096, 2048)):
        ihdr = pack_png_chunk(b"IHDR", struct.pack(">IIBBBBB", w_px, h_px, 8, 0, 0, 0, 0))
        uncompressed_bomb_marker = pack_png_chunk(b"IDAT", b"UNREAD_INVALID_ZLIB")
        with pytest.raises(decode_err):
            decoder.decode(PNG_MAGIC + ihdr + uncompressed_bomb_marker + iend)

    oversized_file = PNG_MAGIC + (b"\x00" * (16 * 1024 * 1024))
    with pytest.raises(decode_err):
        decoder.decode(oversized_file)

    many_ancillary = [(b"tEXt", b"k\x00v") for _ in range(4097)]
    too_many_chunks = build_png_bytes(
        1, 1, [[128]], color_type=0, extra_chunks_before_idat=many_ancillary
    )
    with pytest.raises(decode_err):
        decoder.decode(too_many_chunks)


def test_axis2_streaming_64mib_zlib_bomb_bounded_under_32mib() -> None:
    """Verify a 16x16 PNG inflating to 64 MiB is aborted with peak memory well below 32 MiB."""
    decoder_cls, decode_err, _ = _load_decoder_and_model()
    decoder = decoder_cls()
    bomb_png = build_streaming_zlib_bomb_png(width=16, height=16, inflated_megabytes=64)
    assert len(bomb_png) < 256 * 1024

    tracemalloc.start()
    try:
        with pytest.raises(decode_err):
            decoder.decode(bomb_png)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak_bytes < 32 * 1024 * 1024


def test_axis3_corrupt_signature_png_denies_without_leak_and_keeps_ticket_retryable(
    tmp_path: Path,
) -> None:
    """Verify corrupt signature.png logs DENY_INVALID_STAMP, hides bytes, and keeps ticket."""
    _, decode_err, _ = _load_decoder_and_model()
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(features=FeatureFlagsConfig(signature_delegation=True))
    store = StateStore(paths)
    svc = SignatureVaultService(paths, settings, store)

    source_pdf = tmp_path / "retryable.pdf"
    _write_one_page_pdf(source_pdf)
    secret_bytes_marker = "TOP_SECRET_VAULT_BYTES_4499"
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    sig_png_path = paths.signature_vault_dir / "signature.png"
    sig_png_path.write_bytes(PNG_MAGIC + secret_bytes_marker.encode("ascii"))

    ticket = svc.prepare_signature(source_pdf, workspace="alfred-life")
    transcript = tmp_path / "consent.jsonl"
    transcript.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": ticket.created_at}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(decode_err) as exc_info:
        svc.apply_signature(ticket.request_id, workspace="alfred-life", transcript_path=transcript)
    assert secret_bytes_marker not in str(exc_info.value)
    assert not Path(ticket.signed_output_path).exists()

    persisted_after_fail = store.signature_requests.load().requests[ticket.request_id]
    assert persisted_after_fail.status == SignatureTicketStatus.PENDING_CONSENT
    assert persisted_after_fail.consumed_at is None

    deny_events = [
        ev for ev in store.signature_audit.read_all()
        if ev.request_id == ticket.request_id and ev.action == "DENY_INVALID_STAMP"
    ]
    assert len(deny_events) == 1
    assert secret_bytes_marker not in deny_events[0].details

    valid_png, expected_rgb, expected_alpha = build_rgba_signature_png(20, 10)
    sig_png_path.write_bytes(valid_png)
    signed_out = svc.apply_signature(
        ticket.request_id, workspace="alfred-life", transcript_path=transcript
    )
    assert signed_out.is_file()
    assert (
        store.signature_requests.load().requests[ticket.request_id].status
        == SignatureTicketStatus.CONSUMED
    )
    imgs = inspect_pdf_page_images(PdfReader(str(signed_out)).pages[0])
    assert len(imgs) == 1 and imgs[0]["data"] == expected_rgb
    assert imgs[0]["smask"]["data"] == expected_alpha


def test_axis3_png_vault_security_gates_non_regression(tmp_path: Path) -> None:
    """Verify disabled flag, forbidden workspaces, SHA tamper, and replay gates with PNG vault."""
    paths = AlfredPaths.from_env(tmp_path)
    store = StateStore(paths)
    valid_png, _, _ = build_rgba_signature_png(18, 9)
    paths.signature_vault_dir.mkdir(parents=True, exist_ok=True)
    (paths.signature_vault_dir / "signature.png").write_bytes(valid_png)
    doc = tmp_path / "gated.pdf"
    _write_one_page_pdf(doc)

    disabled_svc = SignatureVaultService(paths, AlfredSettings(), store)
    with pytest.raises(SignatureFeatureDisabledError):
        disabled_svc.prepare_signature(doc, workspace="alfred-life")

    svc = SignatureVaultService(
        paths, AlfredSettings(features=FeatureFlagsConfig(signature_delegation=True)), store
    )
    for bad_ws in ("alfred-inbox", "inbox", "mcp", "alfred-mcp"):
        with pytest.raises(PermissionError):
            svc.prepare_signature(doc, workspace=bad_ws)

    tk = svc.prepare_signature(doc, workspace="alfred-life")
    transcript = tmp_path / "consent.jsonl"
    transcript.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": tk.created_at}) + "\n",
        encoding="utf-8",
    )
    for bad_ws in ("alfred-inbox", "inbox", "mcp", "alfred-mcp"):
        with pytest.raises(PermissionError):
            svc.apply_signature(tk.request_id, workspace=bad_ws, transcript_path=transcript)

    signed = svc.apply_signature(tk.request_id, workspace="alfred-life", transcript_path=transcript)
    assert len(inspect_pdf_page_images(PdfReader(str(signed)).pages[0])) == 1
    with pytest.raises(PermissionError):
        svc.apply_signature(tk.request_id, workspace="alfred-life", transcript_path=transcript)

    tamper_doc = tmp_path / "tamper.pdf"
    _write_one_page_pdf(tamper_doc)
    tk_tamper = svc.prepare_signature(tamper_doc, workspace="alfred-life")
    tr_tamper = tmp_path / "consent2.jsonl"
    tr_tamper.write_text(
        json.dumps({"source": "USER_EXPLICIT", "created_at": tk_tamper.created_at}) + "\n",
        encoding="utf-8",
    )
    tamper_doc.write_bytes(tamper_doc.read_bytes() + b"\n%tampered")
    with pytest.raises(PermissionError):
        svc.apply_signature(
            tk_tamper.request_id, workspace="alfred-life", transcript_path=tr_tamper
        )


def test_axis3_seeded_300_mutation_fuzz_campaign() -> None:
    """Run 300 seeded mutations asserting ONLY DecodedPngImage or PngStampDecodeError."""
    decoder_cls, decode_err, decoded_cls = _load_decoder_and_model()
    decoder = decoder_cls()
    rng = random.Random(1337)

    seed_rgba, _, _ = build_rgba_signature_png(8, 6)
    seed_idx = build_png_bytes(
        5,
        4,
        [[(x + y) % 4 for x in range(5)] for y in range(4)],
        color_type=3,
        bit_depth=4,
        palette=[(10, 20, 30), (40, 50, 60), (70, 80, 90), (200, 210, 220)],
        trns=bytes([0, 128]),
        row_filters=[0, 1, 3, 4],
    )
    seed_gray16 = build_png_bytes(
        4,
        3,
        [[257 * (x * 40 + y * 20) for x in range(4)] for y in range(3)],
        color_type=0,
        bit_depth=16,
        row_filters=[2, 4, 1],
    )
    seeds = (seed_rgba, seed_idx, seed_gray16)

    for step in range(300):
        mutated = _mutate_bytes(seeds[step % len(seeds)], rng, step)
        try:
            decoded = decoder.decode(mutated)
        except decode_err:
            continue
        assert isinstance(decoded, decoded_cls)
        px_stride = 1 if decoded.is_grayscale else 3
        assert len(decoded.color_samples) == decoded.width * decoded.height * px_stride
        if decoded.alpha_samples is not None:
            assert len(decoded.alpha_samples) == decoded.width * decoded.height
