"""Tier-1 unit tests for PngStampDecoder, white-background removal, SecurityConfig, and PDF."""

from __future__ import annotations

import io
import struct
from typing import Any

import pytest
from pydantic import ValidationError
from pypdf import PdfReader

from alfred.domain.feature_models import SecurityConfig
from tests.png_test_factory import build_png_bytes, inspect_pdf_page_images


def _load_decoder_symbols() -> tuple[Any, Any, Any, dict[str, Any]]:
    """Import PngStampDecoder, PngStampDecodeError, white-removal helper, and constants."""
    from alfred.services.png_stamp_decoder import (
        MAX_PNG_CHUNKS,
        MAX_PNG_DIMENSION,
        MAX_PNG_FILE_BYTES,
        MAX_PNG_PIXELS,
        PNG_SIGNATURE,
        PngStampDecodeError,
        PngStampDecoder,
        apply_white_background_removal,
    )

    constants = {
        "PNG_SIGNATURE": PNG_SIGNATURE,
        "MAX_PNG_FILE_BYTES": MAX_PNG_FILE_BYTES,
        "MAX_PNG_DIMENSION": MAX_PNG_DIMENSION,
        "MAX_PNG_PIXELS": MAX_PNG_PIXELS,
        "MAX_PNG_CHUNKS": MAX_PNG_CHUNKS,
    }
    return PngStampDecoder, PngStampDecodeError, apply_white_background_removal, constants


def _load_decoded_png_model() -> Any:
    """Import DecodedPngImage from alfred.domain.security_models."""
    from alfred.domain.security_models import DecodedPngImage

    return DecodedPngImage


def _load_pdf_builder() -> Any:
    """Import build_png_stamp_pdf from alfred.services.png_stamp_pdf."""
    from alfred.services.png_stamp_pdf import build_png_stamp_pdf

    return build_png_stamp_pdf


def test_png_decoder_constants_and_decoded_image_contract() -> None:
    """Verify decoder safety constants, PngStampDecodeError hierarchy, and frozen model rules."""
    _, decode_err_cls, _, consts = _load_decoder_symbols()
    decoded_cls = _load_decoded_png_model()

    assert consts["PNG_SIGNATURE"] == b"\x89PNG\r\n\x1a\n"
    assert consts["MAX_PNG_FILE_BYTES"] == 16 * 1024 * 1024
    assert consts["MAX_PNG_DIMENSION"] == 4096
    assert consts["MAX_PNG_PIXELS"] == 4_194_304
    assert consts["MAX_PNG_CHUNKS"] == 4096
    assert issubclass(decode_err_cls, ValueError)

    img = decoded_cls(
        width=2,
        height=1,
        is_grayscale=True,
        color_samples=b"\x10\xf0",
        alpha_samples=None,
    )
    assert img.alpha_samples is None
    with pytest.raises(ValidationError):
        img.width = 5
    with pytest.raises(ValidationError):
        decoded_cls(width=0, height=1, is_grayscale=True, color_samples=b"")
    with pytest.raises(ValidationError):
        decoded_cls(width=1, height=0, is_grayscale=True, color_samples=b"")


def test_security_config_signature_png_white_threshold_parsing() -> None:
    """Verify SecurityConfig default, None disablement, valid ints, and fail-closed inputs."""
    assert SecurityConfig().signature_png_white_threshold == 245
    assert SecurityConfig.from_dict({}).signature_png_white_threshold == 245
    assert SecurityConfig.from_dict("not-a-mapping").signature_png_white_threshold == 245
    cfg_none = SecurityConfig.from_dict({"signature_png_white_threshold": None})
    assert cfg_none.signature_png_white_threshold is None
    cfg_zero = SecurityConfig.from_dict({"signature_png_white_threshold": 0})
    assert cfg_zero.signature_png_white_threshold == 0
    cfg_max = SecurityConfig.from_dict({"signature_png_white_threshold": 255})
    assert cfg_max.signature_png_white_threshold == 255
    cfg_mid = SecurityConfig.from_dict({"signature_png_white_threshold": 220})
    assert cfg_mid.signature_png_white_threshold == 220

    for bad_val in (True, False, "abc", "245", -1, 256, 300, [245]):
        with pytest.raises(ValueError):
            SecurityConfig.from_dict({"signature_png_white_threshold": bad_val})


def test_decode_grayscale_all_bit_depths_1_2_4_8_16() -> None:
    """Verify color type 0 decoding across bit depths 1, 2, 4, 8, and 16 with row bit-padding."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()

    png_1 = build_png_bytes(5, 2, [[1, 0, 1, 1, 0], [0, 1, 0, 0, 1]], color_type=0, bit_depth=1)
    dec_1 = decoder.decode(png_1)
    assert (dec_1.width, dec_1.height, dec_1.is_grayscale) == (5, 2, True)
    assert dec_1.alpha_samples is None
    assert dec_1.color_samples == bytes([255, 0, 255, 255, 0, 0, 255, 0, 0, 255])

    png_2 = build_png_bytes(5, 2, [[0, 1, 2, 3, 1], [3, 2, 1, 0, 2]], color_type=0, bit_depth=2)
    dec_2 = decoder.decode(png_2)
    assert dec_2.color_samples == bytes([0, 85, 170, 255, 85, 255, 170, 85, 0, 170])

    png_4 = build_png_bytes(3, 2, [[0, 1, 15], [4, 8, 12]], color_type=0, bit_depth=4)
    dec_4 = decoder.decode(png_4)
    assert dec_4.color_samples == bytes([0, 17, 255, 68, 136, 204])

    rows_8 = [[10, 20, 30, 40], [200, 210, 220, 230]]
    dec_8 = decoder.decode(build_png_bytes(4, 2, rows_8, color_type=0, bit_depth=8))
    assert dec_8.color_samples == bytes([10, 20, 30, 40, 200, 210, 220, 230])

    png_16 = build_png_bytes(6, 1, [[0, 128, 129, 257, 32768, 65535]], color_type=0, bit_depth=16)
    dec_16 = decoder.decode(png_16)
    assert dec_16.color_samples == bytes([0, 0, 1, 1, 128, 255])


def test_decode_rgb_8_and_16_bit() -> None:
    """Verify color type 2 RGB decoding at 8-bit and 16-bit sample depths."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()

    rows_8 = [[12, 34, 56, 78, 90, 123], [200, 150, 100, 50, 25, 0]]
    dec_8 = decoder.decode(build_png_bytes(2, 2, rows_8, color_type=2, bit_depth=8))
    assert (dec_8.width, dec_8.height, dec_8.is_grayscale) == (2, 2, False)
    assert dec_8.alpha_samples is None
    assert dec_8.color_samples == bytes(rows_8[0] + rows_8[1])

    rows_16 = [[0, 257 * 64, 65535, 129, 32768, 257 * 200]]
    dec_16 = decoder.decode(build_png_bytes(2, 1, rows_16, color_type=2, bit_depth=16))
    assert dec_16.is_grayscale is False
    assert dec_16.alpha_samples is None
    assert dec_16.color_samples == bytes([0, 64, 255, 1, 128, 200])


def test_decode_indexed_plte_all_bit_depths_1_2_4_8() -> None:
    """Verify color type 3 palette expansion to RGB across bit depths 1, 2, 4, and 8."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()
    palette = [(10, 20, 30), (40, 50, 60), (70, 80, 90), (110, 120, 130)]

    idx_1 = [[0, 1, 1, 0, 1], [1, 0, 0, 1, 0]]
    dec_1 = decoder.decode(
        build_png_bytes(5, 2, idx_1, color_type=3, bit_depth=1, palette=palette[:2])
    )
    assert dec_1.is_grayscale is False and dec_1.alpha_samples is None
    expected_1 = b"".join(bytes(palette[i]) for row in idx_1 for i in row)
    assert dec_1.color_samples == expected_1

    idx_multi = [[0, 1, 2, 3, 1], [3, 2, 1, 0, 2]]
    expected_multi = b"".join(bytes(palette[i]) for row in idx_multi for i in row)
    for depth in (2, 4, 8):
        dec = decoder.decode(
            build_png_bytes(5, 2, idx_multi, color_type=3, bit_depth=depth, palette=palette)
        )
        assert dec.is_grayscale is False
        assert dec.alpha_samples is None
        assert dec.color_samples == expected_multi


def test_decode_gray_alpha_and_rgba_8_and_16_bit_with_multi_idat() -> None:
    """Verify color types 4 and 6 across 8/16-bit depths, split IDATs, and ancillary chunks."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()

    ga_rows = [[10, 0, 200, 255], [50, 128, 90, 64]]
    ga_8 = decoder.decode(build_png_bytes(2, 2, ga_rows, color_type=4, bit_depth=8))
    assert ga_8.is_grayscale is True
    assert ga_8.color_samples == bytes([10, 200, 50, 90])
    assert ga_8.alpha_samples == bytes([0, 255, 128, 64])

    ga_16 = decoder.decode(
        build_png_bytes(2, 1, [[257 * 33, 0, 65535, 257 * 180]], color_type=4, bit_depth=16)
    )
    assert ga_16.color_samples == bytes([33, 255])
    assert ga_16.alpha_samples == bytes([0, 180])

    rgba_rows = [[10, 20, 30, 0, 40, 50, 60, 128], [70, 80, 90, 255, 15, 25, 35, 64]]
    rgba_8 = decoder.decode(
        build_png_bytes(
            2,
            2,
            rgba_rows,
            color_type=6,
            bit_depth=8,
            idat_split_size=7,
            text_chunks=[("Software", "UnitFixture")],
            extra_chunks_before_idat=[(b"gAMA", struct.pack(">I", 45455))],
            extra_chunks_after_idat=[(b"pHYs", struct.pack(">IIB", 2835, 2835, 1))],
        )
    )
    assert rgba_8.is_grayscale is False
    assert rgba_8.color_samples == bytes([10, 20, 30, 40, 50, 60, 70, 80, 90, 15, 25, 35])
    assert rgba_8.alpha_samples == bytes([0, 128, 255, 64])

    rgba_16 = decoder.decode(
        build_png_bytes(
            1,
            2,
            [[257 * 12, 257 * 34, 257 * 56, 0], [65535, 32768, 129, 65535]],
            color_type=6,
            bit_depth=16,
        )
    )
    assert rgba_16.color_samples == bytes([12, 34, 56, 255, 128, 1])
    assert rgba_16.alpha_samples == bytes([0, 255])


def test_decode_all_five_scanline_filters_pixel_exact() -> None:
    """Verify PNG scanline filters 0..4 (None, Sub, Up, Average, Paeth) reconstruct exact pixels."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()
    rows_rgba: list[list[int]] = []
    expected_rgb = bytearray()
    expected_alpha = bytearray()
    for y in range(8):
        row: list[int] = []
        for x in range(8):
            px = (
                (x * 37 + y * 53) & 0xFF,
                (x * 19 + y * 97) & 0xFF,
                (x * 71 + y * 13) & 0xFF,
                (x * 29 + y * 41) & 0xFF,
            )
            row.extend(px)
            expected_rgb.extend(px[:3])
            expected_alpha.append(px[3])
        rows_rgba.append(row)

    for flt in (0, 1, 2, 3, 4):
        png_flt = build_png_bytes(8, 8, rows_rgba, color_type=6, bit_depth=8, row_filters=flt)
        dec = decoder.decode(png_flt)
        assert dec.color_samples == bytes(expected_rgb)
        assert dec.alpha_samples == bytes(expected_alpha)

    mixed_flts = [0, 1, 2, 3, 4, 4, 3, 1]
    mixed = decoder.decode(
        build_png_bytes(8, 8, rows_rgba, color_type=6, bit_depth=8, row_filters=mixed_flts)
    )
    assert mixed.color_samples == bytes(expected_rgb)
    assert mixed.alpha_samples == bytes(expected_alpha)

    rows_16 = [
        [257 * ((x * 23 + y * 47) & 0xFF) for x in range(4) for _ in range(3)]
        for y in range(4)
    ]
    png_16 = build_png_bytes(4, 4, rows_16, color_type=2, bit_depth=16, row_filters=4)
    dec_16 = decoder.decode(png_16)
    assert dec_16.color_samples == bytes(v // 257 for row in rows_16 for v in row)

    rows_2bit = [[(x + y) % 4 for x in range(5)] for y in range(4)]
    dec_2bit = decoder.decode(
        build_png_bytes(5, 4, rows_2bit, color_type=0, bit_depth=2, row_filters=[1, 2, 3, 4])
    )
    assert dec_2bit.color_samples == bytes(v * 85 for row in rows_2bit for v in row)


def test_decode_trns_palette_and_colorkey_gray_and_rgb() -> None:
    """Verify tRNS alpha synthesis for palette entries and raw unscaled gray/RGB colorkeys."""
    decoder_cls, _, _, _ = _load_decoder_symbols()
    decoder = decoder_cls()

    palette = [(10, 20, 30), (40, 50, 60), (70, 80, 90), (100, 110, 120)]
    png_idx = build_png_bytes(
        4, 1, [[0, 1, 2, 3]], color_type=3, bit_depth=8, palette=palette, trns=bytes([0, 140])
    )
    assert decoder.decode(png_idx).alpha_samples == bytes([0, 140, 255, 255])

    dec_g4 = decoder.decode(
        build_png_bytes(3, 1, [[0, 8, 15]], color_type=0, bit_depth=4, trns=struct.pack(">H", 15))
    )
    assert dec_g4.color_samples == bytes([0, 136, 255])
    assert dec_g4.alpha_samples == bytes([255, 255, 0])

    png_g16 = build_png_bytes(
        2, 1, [[0x0100, 0x0101]], color_type=0, bit_depth=16, trns=struct.pack(">H", 0x0100)
    )
    dec_g16 = decoder.decode(png_g16)
    assert dec_g16.color_samples == bytes([1, 1])
    assert dec_g16.alpha_samples == bytes([0, 255])

    dec_rgb8 = decoder.decode(
        build_png_bytes(
            3,
            1,
            [[255, 255, 255, 255, 255, 254, 10, 20, 30]],
            color_type=2,
            bit_depth=8,
            trns=struct.pack(">HHH", 255, 255, 255),
        )
    )
    assert dec_rgb8.alpha_samples == bytes([0, 255, 255])

    dec_rgb16 = decoder.decode(
        build_png_bytes(
            2,
            1,
            [[0x0200, 0x0300, 0x0400, 0x0200, 0x0300, 0x0401]],
            color_type=2,
            bit_depth=16,
            trns=struct.pack(">HHH", 0x0200, 0x0300, 0x0400),
        )
    )
    assert dec_rgb16.alpha_samples == bytes([0, 255])


def test_apply_white_background_removal_rgb_gray_and_noop_cases() -> None:
    """Verify threshold-based white removal ramp on opaque images and no-op on alpha/None."""
    _, _, remove_white_bg, _ = _load_decoder_symbols()
    decoded_cls = _load_decoded_png_model()

    rgb_pixels = bytes(
        [
            255, 255, 255,
            245, 250, 255,
            237, 240, 250,
            233, 240, 245,
            229, 235, 245,
            221, 240, 250,
            15, 30, 180,
        ]
    )
    opaque_rgb = decoded_cls(width=7, height=1, is_grayscale=False, color_samples=rgb_pixels)
    assert remove_white_bg(opaque_rgb, None).alpha_samples is None

    knocked_rgb = remove_white_bg(opaque_rgb, 245)
    assert knocked_rgb.color_samples == rgb_pixels
    assert knocked_rgb.alpha_samples == bytes([0, 0, 85, 128, 170, 255, 255])

    opaque_gray = decoded_cls(
        width=4, height=1, is_grayscale=True, color_samples=bytes([250, 240, 228, 216])
    )
    knocked_gray = remove_white_bg(opaque_gray, 240)
    assert knocked_gray.color_samples == bytes([250, 240, 228, 216])
    assert knocked_gray.alpha_samples == bytes([0, 0, 128, 255])

    existing_alpha = decoded_cls(
        width=2,
        height=1,
        is_grayscale=False,
        color_samples=bytes([255, 255, 255, 0, 0, 0]),
        alpha_samples=bytes([77, 199]),
    )
    assert remove_white_bg(existing_alpha, 245).alpha_samples == bytes([77, 199])


def test_build_png_stamp_pdf_rgb_smask_and_opaque_grayscale() -> None:
    """Verify 1-page PDF generation embeds /Image XObject, optional /SMask, and cm/Do operators."""
    decoded_cls = _load_decoded_png_model()
    build_pdf = _load_pdf_builder()

    rgba_img = decoded_cls(
        width=4,
        height=3,
        is_grayscale=False,
        color_samples=bytes((idx * 17) & 0xFF for idx in range(36)),
        alpha_samples=bytes((idx * 23) & 0xFF for idx in range(12)),
    )
    reader_rgba = PdfReader(io.BytesIO(build_pdf(rgba_img)))
    assert len(reader_rgba.pages) == 1
    page_rgba = reader_rgba.pages[0]
    assert (float(page_rgba.mediabox.width), float(page_rgba.mediabox.height)) == (4.0, 3.0)

    imgs_rgba = inspect_pdf_page_images(page_rgba)
    assert len(imgs_rgba) == 1
    im = imgs_rgba[0]
    assert (im["type"], im["subtype"]) == ("/XObject", "/Image")
    assert (im["width"], im["height"], im["bits_per_component"]) == (4, 3, 8)
    assert im["color_space"] == "/DeviceRGB"
    assert im["data"] == rgba_img.color_samples
    assert im["has_smask"] is True
    assert im["smask"]["subtype"] == "/Image"
    assert im["smask"]["color_space"] == "/DeviceGray"
    assert im["smask"]["bits_per_component"] == 8
    assert im["smask"]["data"] == rgba_img.alpha_samples
    cs_rgba = page_rgba.get_contents()
    assert cs_rgba is not None
    assert b"cm" in cs_rgba.get_data() and b"Do" in cs_rgba.get_data()

    gray_img = decoded_cls(
        width=5,
        height=2,
        is_grayscale=True,
        color_samples=bytes(range(10)),
        alpha_samples=None,
    )
    reader_gray = PdfReader(io.BytesIO(build_pdf(gray_img)))
    assert len(reader_gray.pages) == 1
    imgs_gray = inspect_pdf_page_images(reader_gray.pages[0])
    assert len(imgs_gray) == 1
    assert imgs_gray[0]["color_space"] == "/DeviceGray"
    assert imgs_gray[0]["data"] == gray_img.color_samples
    assert imgs_gray[0]["has_smask"] is False
    cs_gray = reader_gray.pages[0].get_contents()
    assert cs_gray is not None and b"cm" in cs_gray.get_data() and b"Do" in cs_gray.get_data()
