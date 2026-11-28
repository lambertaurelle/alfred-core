"""Pure-Python PNG fixture builder and PIL-free PDF image XObject inspector for tests."""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from typing import Any

PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"

_CHANNELS_BY_COLOR_TYPE: dict[int, int] = {
    0: 1,
    2: 3,
    3: 1,
    4: 2,
    6: 4,
}


def pack_png_chunk(
    chunk_type: bytes,
    data: bytes,
    *,
    crc_override: int | None = None,
    length_override: int | None = None,
) -> bytes:
    """Serialize a single PNG chunk with big-endian length and CRC-32 checksum.

    Args:
        chunk_type: 4-byte ASCII PNG chunk type identifier.
        data: Raw chunk payload bytes.
        crc_override: Optional explicit 32-bit CRC replacing computed checksum.
        length_override: Optional explicit 32-bit length header for malformed tests.

    Returns:
        Encoded PNG chunk byte sequence.
    """
    length = len(data) if length_override is None else length_override
    crc = (zlib.crc32(chunk_type + data) & 0xFFFFFFFF) if crc_override is None else crc_override
    return struct.pack(">I", length) + chunk_type + data + struct.pack(">I", crc)


def paeth_predictor(left: int, above: int, upper_left: int) -> int:
    """Compute the RFC 2083 Paeth predictor byte from three neighboring bytes.

    Args:
        left: Unfiltered byte at the corresponding channel position to the left.
        above: Unfiltered byte at the same position in the previous scanline.
        upper_left: Unfiltered byte above-left of the current position.

    Returns:
        Predicted byte value in 0..255.
    """
    est = left + above - upper_left
    dist_left = abs(est - left)
    dist_above = abs(est - above)
    dist_upper_left = abs(est - upper_left)
    if dist_left <= dist_above and dist_left <= dist_upper_left:
        return left
    if dist_above <= dist_upper_left:
        return above
    return upper_left


def apply_png_filter(raw_row: bytes, prev_row: bytes, filter_type: int, bpp: int) -> bytes:
    """Apply a forward PNG scanline filter (0..4 or raw invalid byte) to one row.

    Args:
        raw_row: Unfiltered packed scanline bytes.
        prev_row: Unfiltered packed scanline bytes from the preceding row (zeros on row 0).
        filter_type: PNG filter method byte (0..4 standard, or >4 for negative tests).
        bpp: Filter byte-offset stride (max(1, bits_per_pixel // 8)).

    Returns:
        Filtered scanline prefixed with the 1-byte filter type selector.
    """
    if filter_type == 0 or filter_type > 4 or filter_type < 0:
        return bytes([filter_type & 0xFF]) + raw_row
    out = bytearray(len(raw_row) + 1)
    out[0] = filter_type
    for idx, cur in enumerate(raw_row):
        left = raw_row[idx - bpp] if idx >= bpp else 0
        above = prev_row[idx]
        upper_left = prev_row[idx - bpp] if idx >= bpp else 0
        if filter_type == 1:
            pred = left
        elif filter_type == 2:
            pred = above
        elif filter_type == 3:
            pred = (left + above) // 2
        else:
            pred = paeth_predictor(left, above, upper_left)
        out[idx + 1] = (cur - pred) & 0xFF
    return bytes(out)


def pack_scanline_samples(row_samples: Sequence[int], bit_depth: int) -> bytes:
    """Pack integer channel values for one scanline into big-endian / MSB-first bytes.

    Args:
        row_samples: Flat sequence of raw integer sample values across one scanline.
        bit_depth: PNG sample bit depth (1, 2, 4, 8, or 16).

    Returns:
        Packed scanline bytes padded to a byte boundary.
    """
    if bit_depth == 8:
        return bytes(row_samples)
    if bit_depth == 16:
        return b"".join(struct.pack(">H", val) for val in row_samples)
    if bit_depth not in {1, 2, 4}:
        raise ValueError(f"Unsupported packing bit_depth: {bit_depth}")
    mask = (1 << bit_depth) - 1
    out = bytearray()
    acc = 0
    bits_filled = 0
    for val in row_samples:
        acc = (acc << bit_depth) | (val & mask)
        bits_filled += bit_depth
        if bits_filled == 8:
            out.append(acc)
            acc = 0
            bits_filled = 0
    if bits_filled > 0:
        out.append(acc << (8 - bits_filled))
    return bytes(out)


def _encode_idat_chunks(compressed: bytes, split_size: int | None) -> list[bytes]:
    """Pack compressed IDAT stream into one or multiple IDAT chunks."""
    if split_size is None or split_size <= 0 or len(compressed) <= split_size:
        return [pack_png_chunk(b"IDAT", compressed)]
    return [
        pack_png_chunk(b"IDAT", compressed[pos : pos + split_size])
        for pos in range(0, len(compressed), split_size)
    ]


def build_png_bytes(
    width: int,
    height: int,
    rows: Sequence[Sequence[int]],
    *,
    color_type: int = 6,
    bit_depth: int = 8,
    row_filters: int | Sequence[int] = 0,
    palette: Sequence[tuple[int, int, int]] | None = None,
    trns: bytes | None = None,
    text_chunks: Sequence[tuple[str, str]] = (),
    extra_chunks_before_idat: Sequence[tuple[bytes, bytes]] = (),
    extra_chunks_after_idat: Sequence[tuple[bytes, bytes]] = (),
    idat_split_size: int | None = None,
    interlace: int = 0,
    compression_method: int = 0,
    filter_method: int = 0,
    include_iend: bool = True,
) -> bytes:
    """Build a synthetic PNG byte stream from explicit per-row integer channel samples.

    Args:
        width: Image width in pixels written to IHDR.
        height: Image height in pixels written to IHDR.
        rows: Per-row flat integer channel values matching color_type and bit_depth.
        color_type: PNG color type (0, 2, 3, 4, 6, or invalid code for negative tests).
        bit_depth: PNG bit depth (1, 2, 4, 8, 16, or invalid depth for negative tests).
        row_filters: Single filter type (0..4) or per-row filter selector sequence.
        palette: Optional RGB palette entries serialized as a PLTE chunk.
        trns: Optional raw tRNS chunk payload bytes.
        text_chunks: Optional (keyword, text) pairs serialized as Latin-1 tEXt chunks.
        extra_chunks_before_idat: Extra (chunk_type, data) pairs placed before IDAT.
        extra_chunks_after_idat: Extra (chunk_type, data) pairs placed after IDAT.
        idat_split_size: Optional max byte size per IDAT chunk to test multi-IDAT streams.
        interlace: IHDR interlace byte (0 standard, 1 Adam7).
        compression_method: IHDR compression byte (0 standard).
        filter_method: IHDR filter method byte (0 standard).
        include_iend: When False, omits the trailing IEND chunk.

    Returns:
        Complete PNG file bytes.
    """
    channels = _CHANNELS_BY_COLOR_TYPE.get(color_type, 1)
    bpp = max(1, (channels * max(1, bit_depth)) // 8)
    eff_depth = bit_depth if bit_depth in {1, 2, 4, 8, 16} else 8
    raw_scanlines = [pack_scanline_samples(r, eff_depth) for r in rows]
    filtered_parts: list[bytes] = []
    prev = bytes(len(raw_scanlines[0])) if raw_scanlines else b""
    for idx, raw_row in enumerate(raw_scanlines):
        flt = row_filters if isinstance(row_filters, int) else row_filters[idx]
        filtered_parts.append(apply_png_filter(raw_row, prev, flt, bpp))
        prev = raw_row

    ihdr = struct.pack(
        ">IIBBBBB",
        width,
        height,
        bit_depth,
        color_type,
        compression_method,
        filter_method,
        interlace,
    )
    chunks: list[bytes] = [pack_png_chunk(b"IHDR", ihdr)]
    if palette is not None:
        plte_bytes = b"".join(bytes((r, g, b)) for r, g, b in palette)
        chunks.append(pack_png_chunk(b"PLTE", plte_bytes))
    if trns is not None:
        chunks.append(pack_png_chunk(b"tRNS", trns))
    for keyword, value in text_chunks:
        text_payload = keyword.encode("latin-1") + b"\x00" + value.encode("latin-1")
        chunks.append(pack_png_chunk(b"tEXt", text_payload))
    for ctype, cdata in extra_chunks_before_idat:
        chunks.append(pack_png_chunk(ctype, cdata))

    compressed = zlib.compress(b"".join(filtered_parts), level=6)
    chunks.extend(_encode_idat_chunks(compressed, idat_split_size))
    for ctype, cdata in extra_chunks_after_idat:
        chunks.append(pack_png_chunk(ctype, cdata))
    if include_iend:
        chunks.append(pack_png_chunk(b"IEND", b""))
    return PNG_MAGIC + b"".join(chunks)


def build_rgba_signature_png(
    width: int = 24,
    height: int = 12,
    *,
    text_marker: str = "",
) -> tuple[bytes, bytes, bytes]:
    """Create a transparent RGBA signature PNG using mixed filters 0..4 and return expected planes.

    Args:
        width: Stamp width in pixels.
        height: Stamp height in pixels.
        text_marker: Optional tEXt Comment payload for metadata non-leakage tests.

    Returns:
        Tuple of (png_bytes, expected_rgb_bytes, expected_alpha_bytes).
    """
    rows: list[list[int]] = []
    rgb = bytearray()
    alpha = bytearray()
    for y in range(height):
        row: list[int] = []
        for x in range(width):
            if y == height // 2 and 2 <= x < width - 2:
                px = (15, 35, 110, 255)
            elif abs(y - height // 2) == 1 and 3 <= x < width - 3:
                px = (30, 60, 140, 128)
            else:
                px = (255, 255, 255, 0)
            row.extend(px)
            rgb.extend(px[:3])
            alpha.append(px[3])
        rows.append(row)
    filters = [idx % 5 for idx in range(height)]
    texts = [("Comment", text_marker)] if text_marker else []
    png_bytes = build_png_bytes(
        width,
        height,
        rows,
        color_type=6,
        bit_depth=8,
        row_filters=filters,
        text_chunks=texts,
        idat_split_size=47,
    )
    return png_bytes, bytes(rgb), bytes(alpha)


def build_opaque_rgb_signature_png(width: int = 20, height: int = 10) -> bytes:
    """Create an opaque RGB signature PNG on near-white paper with anti-aliased and dark strokes.

    Args:
        width: Stamp width in pixels.
        height: Stamp height in pixels.

    Returns:
        Encoded RGB PNG bytes without alpha or tRNS chunks.
    """
    rows: list[list[int]] = []
    for y in range(height):
        row: list[int] = []
        for x in range(width):
            if y == height // 2 and 2 <= x < width - 2:
                row.extend((18, 28, 95))
            elif abs(y - height // 2) == 1 and 2 <= x < width - 2:
                row.extend((233, 238, 244))
            else:
                row.extend((252, 253, 255))
        rows.append(row)
    return build_png_bytes(
        width,
        height,
        rows,
        color_type=2,
        bit_depth=8,
        row_filters=[y % 5 for y in range(height)],
    )


def build_streaming_zlib_bomb_png(
    width: int = 16,
    height: int = 16,
    inflated_megabytes: int = 64,
) -> bytes:
    """Construct a small 16x16 PNG whose IDAT stream inflates to 64 MiB without high builder RAM.

    Args:
        width: Claimed IHDR width in pixels.
        height: Claimed IHDR height in pixels.
        inflated_megabytes: Total uncompressed zero megabytes compressed into IDAT.

    Returns:
        Syntactically valid PNG bytes containing a high-ratio deflate payload.
    """
    compressor = zlib.compressobj(level=9)
    one_mib = b"\x00" * (1024 * 1024)
    compressed_parts = [compressor.compress(one_mib) for _ in range(inflated_megabytes)]
    compressed_parts.append(compressor.flush())
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        PNG_MAGIC
        + pack_png_chunk(b"IHDR", ihdr)
        + pack_png_chunk(b"IDAT", b"".join(compressed_parts))
        + pack_png_chunk(b"IEND", b"")
    )


def inspect_pdf_page_images(page: Any) -> list[dict[str, Any]]:
    """Extract /Image XObject dictionaries and SMask planes from a pypdf PageObject without PIL.

    Args:
        page: pypdf PageObject to inspect via /Resources -> /XObject.

    Returns:
        List of dictionaries describing each /Image XObject on the page.
    """
    resources_ref = page.get("/Resources")
    if resources_ref is None:
        return []
    resources = resources_ref.get_object()
    xobj_ref = resources.get("/XObject")
    if xobj_ref is None:
        return []
    xobjects = xobj_ref.get_object()
    found: list[dict[str, Any]] = []
    for name, raw_ref in xobjects.items():
        obj = raw_ref.get_object()
        if str(obj.get("/Subtype", "")) != "/Image":
            continue
        smask_info: dict[str, Any] | None = None
        if "/SMask" in obj:
            smask_obj = obj["/SMask"].get_object()
            smask_info = {
                "type": str(smask_obj.get("/Type", "")),
                "subtype": str(smask_obj.get("/Subtype", "")),
                "width": int(smask_obj["/Width"]),
                "height": int(smask_obj["/Height"]),
                "bits_per_component": int(smask_obj["/BitsPerComponent"]),
                "color_space": str(smask_obj["/ColorSpace"]),
                "data": smask_obj.get_data(),
            }
        found.append(
            {
                "name": str(name),
                "type": str(obj.get("/Type", "")),
                "subtype": str(obj.get("/Subtype", "")),
                "width": int(obj["/Width"]),
                "height": int(obj["/Height"]),
                "bits_per_component": int(obj["/BitsPerComponent"]),
                "color_space": str(obj["/ColorSpace"]),
                "data": obj.get_data(),
                "has_smask": smask_info is not None,
                "smask": smask_info,
            }
        )
    return found
