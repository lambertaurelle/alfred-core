"""Pure-Python hardened PNG stamp decoder and optional white-background knockout helper."""

from __future__ import annotations

import binascii
import struct
import zlib
from dataclasses import dataclass, field

from pydantic import ValidationError

from alfred.domain.security_models import DecodedPngImage

PNG_SIGNATURE: bytes = b"\x89PNG\r\n\x1a\n"
MAX_PNG_FILE_BYTES: int = 16 * 1024 * 1024
MAX_PNG_DIMENSION: int = 4096
MAX_PNG_PIXELS: int = 4_194_304
MAX_PNG_CHUNKS: int = 4096
_WHITE_RAMP_WIDTH: int = 24

_VALID_BIT_DEPTHS: dict[int, frozenset[int]] = {
    0: frozenset({1, 2, 4, 8, 16}),
    2: frozenset({8, 16}),
    3: frozenset({1, 2, 4, 8}),
    4: frozenset({8, 16}),
    6: frozenset({8, 16}),
}
_CHANNELS_BY_COLOR_TYPE: dict[int, int] = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_DEPTH_SCALE: dict[int, int] = {1: 255, 2: 85, 4: 17, 8: 1}


class PngStampDecodeError(ValueError):
    """Raised when a PNG signature stamp violates framing, safety bounds, or codec rules."""


@dataclass(frozen=True)
class _PngHeader:
    """Validated IHDR metadata and derived scanline byte geometry."""

    width: int
    height: int
    bit_depth: int
    color_type: int
    channels: int
    bpp: int
    row_bytes: int
    expected_raw_bytes: int


@dataclass
class _DecodeStreamState:
    """Mutable state accumulated while streaming PNG chunks prior to pixel normalization."""

    header: _PngHeader | None = None
    palette: list[tuple[int, int, int]] | None = None
    trns: bytes | None = None
    raw_buf: bytearray = field(default_factory=bytearray)
    seen_idat: bool = False
    idat_closed: bool = False
    seen_iend: bool = False


def _paeth_predictor(left: int, above: int, upper_left: int) -> int:
    """Compute the RFC 2083 Paeth predictor byte from three neighboring bytes."""
    est = left + above - upper_left
    dist_l, dist_a, dist_ul = abs(est - left), abs(est - above), abs(est - upper_left)
    if dist_l <= dist_a and dist_l <= dist_ul:
        return left
    return above if dist_a <= dist_ul else upper_left


def _scale_sample_to_8bit(sample: int, bit_depth: int) -> int:
    """Scale an unsigned integer channel value from bit_depth to 0..255."""
    if bit_depth == 16:
        return (sample + 128) // 257
    return sample * _DEPTH_SCALE[bit_depth]


def _unpack_row_samples(row: bytes, width: int, channels: int, bit_depth: int) -> list[int]:
    """Unpack one unfiltered scanline into integer channel samples."""
    if bit_depth == 8:
        return list(row)
    if bit_depth == 16:
        return list(struct.unpack(f">{width * channels}H", row))
    mask = (1 << bit_depth) - 1
    return [
        (row[(x_idx * bit_depth) >> 3] >> (8 - bit_depth - ((x_idx * bit_depth) & 7))) & mask
        for x_idx in range(width)
    ]


class PngStampDecoder:
    """Hardened pure-Python PNG decoder producing normalized 8-bit color and alpha planes."""

    def decode(self, png_bytes: bytes) -> DecodedPngImage:
        """Decode and validate a PNG byte stream into normalized 8-bit image planes.

        Args:
            png_bytes: Raw PNG file contents read into memory.

        Returns:
            Frozen DecodedPngImage containing 8-bit color_samples and optional alpha_samples.
        """
        if len(png_bytes) > MAX_PNG_FILE_BYTES:
            raise PngStampDecodeError("PNG file exceeds maximum allowed byte size.")
        if len(png_bytes) < 8 or png_bytes[:8] != PNG_SIGNATURE:
            raise PngStampDecodeError("Invalid PNG file magic signature.")

        state = self._parse_chunks(memoryview(png_bytes))
        if state.header is None or not state.seen_idat or not state.seen_iend:
            raise PngStampDecodeError("Incomplete PNG stream missing required critical chunks.")

        rows = self._unfilter_scanlines(bytes(state.raw_buf), state.header)
        is_gray, color_bytes, alpha_bytes = self._normalize_planes(
            rows, state.header, state.palette, state.trns
        )
        try:
            return DecodedPngImage(
                width=state.header.width,
                height=state.header.height,
                is_grayscale=is_gray,
                color_samples=color_bytes,
                alpha_samples=alpha_bytes,
            )
        except ValidationError as exc:
            raise PngStampDecodeError("Decoded PNG planes failed size verification.") from exc

    def _parse_chunks(self, view: memoryview) -> _DecodeStreamState:
        """Iterate PNG chunks enforcing CRC-32, count limits, ordering, and bounded zlib."""
        state = _DecodeStreamState()
        decompressor = zlib.decompressobj()
        offset, total_len, chunk_count = 8, len(view), 0

        while offset < total_len:
            if state.seen_iend:
                raise PngStampDecodeError("Trailing bytes found after PNG IEND chunk.")
            chunk_count += 1
            if chunk_count > MAX_PNG_CHUNKS:
                raise PngStampDecodeError("PNG chunk count exceeds maximum limit.")
            if offset + 12 > total_len:
                raise PngStampDecodeError("Truncated PNG chunk header.")

            length = struct.unpack_from(">I", view, offset)[0]
            if length > 0x7FFFFFFF or offset + 12 + length > total_len:
                raise PngStampDecodeError("PNG chunk length exceeds remaining stream bytes.")

            chunk_type = bytes(view[offset + 4 : offset + 8])
            if not all((65 <= b <= 90) or (97 <= b <= 122) for b in chunk_type):
                raise PngStampDecodeError("Invalid non-ASCII PNG chunk type identifier.")

            payload = view[offset + 8 : offset + 8 + length]
            expected_crc = struct.unpack_from(">I", view, offset + 8 + length)[0]
            if (binascii.crc32(payload, binascii.crc32(chunk_type)) & 0xFFFFFFFF) != expected_crc:
                raise PngStampDecodeError("PNG chunk CRC-32 checksum mismatch.")

            if chunk_count == 1 and chunk_type != b"IHDR":
                raise PngStampDecodeError("First PNG chunk must be IHDR.")
            self._dispatch_chunk(chunk_type, payload, state, decompressor)
            offset += 12 + length

        if state.seen_idat and state.header is not None:
            self._finalize_zlib(state, decompressor)
        return state

    def _dispatch_chunk(
        self,
        chunk_type: bytes,
        payload: memoryview,
        state: _DecodeStreamState,
        decompressor: zlib._Decompress,
    ) -> None:
        """Route one CRC-verified PNG chunk to its structural handler."""
        if state.seen_idat and chunk_type != b"IDAT":
            state.idat_closed = True
        if chunk_type == b"IHDR":
            if state.header is not None:
                raise PngStampDecodeError("Duplicate PNG IHDR chunk.")
            state.header = self._parse_ihdr(payload)
            return
        assert state.header is not None
        if chunk_type == b"PLTE":
            self._parse_plte(payload, state)
        elif chunk_type == b"tRNS":
            self._parse_trns(payload, state)
        elif chunk_type == b"IDAT":
            self._feed_idat(payload, state, decompressor)
        elif chunk_type == b"IEND":
            if len(payload) != 0:
                raise PngStampDecodeError("PNG IEND chunk payload must be empty.")
            state.seen_iend = True
        elif (chunk_type[0] & 0x20) == 0:
            raise PngStampDecodeError("Unsupported critical PNG chunk encountered.")

    def _parse_ihdr(self, payload: memoryview) -> _PngHeader:
        """Validate the 13-byte IHDR chunk and compute bounded scanline dimensions."""
        if len(payload) != 13:
            raise PngStampDecodeError("PNG IHDR chunk must be exactly 13 bytes.")
        width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(
            ">IIBBBBB", payload
        )
        if width <= 0 or height <= 0:
            raise PngStampDecodeError("PNG width and height must be positive.")
        if width > MAX_PNG_DIMENSION or height > MAX_PNG_DIMENSION:
            raise PngStampDecodeError("PNG dimensions exceed maximum allowed pixel bound.")
        if width * height > MAX_PNG_PIXELS:
            raise PngStampDecodeError("PNG total pixel count exceeds maximum allowed bound.")
        if comp != 0 or flt != 0:
            raise PngStampDecodeError("Unsupported PNG compression or filter method.")
        if interlace != 0:
            raise PngStampDecodeError("Interlaced PNG images (Adam7) are not supported.")
        allowed_depths = _VALID_BIT_DEPTHS.get(color_type)
        if allowed_depths is None or bit_depth not in allowed_depths:
            raise PngStampDecodeError("Invalid PNG color type and bit depth combination.")

        channels = _CHANNELS_BY_COLOR_TYPE[color_type]
        bpp = max(1, (channels * bit_depth + 7) // 8)
        row_bytes = (width * channels * bit_depth + 7) // 8
        return _PngHeader(
            width=width,
            height=height,
            bit_depth=bit_depth,
            color_type=color_type,
            channels=channels,
            bpp=bpp,
            row_bytes=row_bytes,
            expected_raw_bytes=height * (1 + row_bytes),
        )

    def _parse_plte(self, payload: memoryview, state: _DecodeStreamState) -> None:
        """Validate and store RGB palette entries from a PLTE chunk."""
        assert state.header is not None
        if state.seen_idat or state.palette is not None:
            raise PngStampDecodeError("Misplaced or duplicate PNG PLTE chunk.")
        if state.header.color_type in {0, 4}:
            raise PngStampDecodeError("PNG PLTE chunk is forbidden for grayscale color types.")
        raw_len = len(payload)
        if raw_len < 3 or raw_len > 768 or raw_len % 3 != 0:
            raise PngStampDecodeError("Invalid PNG PLTE chunk byte length.")
        raw = bytes(payload)
        state.palette = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, raw_len, 3)]

    def _parse_trns(self, payload: memoryview, state: _DecodeStreamState) -> None:
        """Validate a tRNS transparency chunk against color type and bit depth."""
        assert state.header is not None
        if state.seen_idat or state.trns is not None:
            raise PngStampDecodeError("Misplaced or duplicate PNG tRNS chunk.")
        ctype = state.header.color_type
        max_sample = (1 << state.header.bit_depth) - 1
        raw = bytes(payload)
        if ctype == 3:
            if state.palette is None or len(raw) == 0 or len(raw) > len(state.palette):
                raise PngStampDecodeError("Invalid PNG palette tRNS chunk.")
        elif ctype == 0:
            if len(raw) != 2 or struct.unpack(">H", raw)[0] > max_sample:
                raise PngStampDecodeError("Invalid PNG grayscale tRNS colorkey.")
        elif ctype == 2:
            if len(raw) != 6 or any(val > max_sample for val in struct.unpack(">HHH", raw)):
                raise PngStampDecodeError("Invalid PNG RGB tRNS colorkey.")
        else:
            raise PngStampDecodeError("PNG tRNS chunk is forbidden for alpha color types.")
        state.trns = raw

    def _feed_idat(
        self,
        payload: memoryview,
        state: _DecodeStreamState,
        decompressor: zlib._Decompress,
    ) -> None:
        """Stream-decompress one IDAT chunk with strict output byte cap."""
        assert state.header is not None
        if state.idat_closed:
            raise PngStampDecodeError("Non-contiguous PNG IDAT chunks are invalid.")
        if state.header.color_type == 3 and state.palette is None:
            raise PngStampDecodeError("Indexed-color PNG requires PLTE before IDAT.")
        state.seen_idat = True
        if len(payload) == 0:
            return
        if decompressor.eof:
            raise PngStampDecodeError("Trailing compressed data after zlib EOF in IDAT.")

        max_chunk_out = state.header.expected_raw_bytes - len(state.raw_buf) + 1
        try:
            chunk_out = decompressor.decompress(payload, max_chunk_out)
        except zlib.error as exc:
            raise PngStampDecodeError("Corrupt zlib deflate stream in PNG IDAT.") from exc
        state.raw_buf.extend(chunk_out)
        if len(state.raw_buf) > state.header.expected_raw_bytes or decompressor.unconsumed_tail:
            raise PngStampDecodeError("Decompressed PNG IDAT exceeds expected scanline size.")
        if decompressor.unused_data:
            raise PngStampDecodeError("Trailing garbage bytes after zlib stream in IDAT.")

    def _finalize_zlib(
        self, state: _DecodeStreamState, decompressor: zlib._Decompress
    ) -> None:
        """Flush zlib decoder and assert exact expected scanline byte length."""
        assert state.header is not None
        remaining = state.header.expected_raw_bytes - len(state.raw_buf) + 1
        try:
            state.raw_buf.extend(decompressor.flush(remaining))
        except zlib.error as exc:
            raise PngStampDecodeError("Failed flushing PNG IDAT zlib stream.") from exc
        if not decompressor.eof:
            raise PngStampDecodeError("Truncated or empty zlib stream in PNG IDAT.")
        if decompressor.unused_data or decompressor.unconsumed_tail:
            raise PngStampDecodeError("Unexpected trailing data in PNG IDAT stream.")
        if len(state.raw_buf) != state.header.expected_raw_bytes:
            raise PngStampDecodeError("Decompressed PNG scanline byte count mismatch.")

    def _unfilter_scanlines(self, raw_data: bytes, header: _PngHeader) -> list[bytes]:
        """Reconstruct unfiltered scanlines across PNG filter methods 0..4."""
        rows: list[bytes] = []
        prev = bytes(header.row_bytes)
        stride = 1 + header.row_bytes
        for row_idx in range(header.height):
            pos = row_idx * stride
            cur = self._reconstruct_row(
                raw_data[pos], raw_data[pos + 1 : pos + stride], prev, header.bpp
            )
            rows.append(cur)
            prev = cur
        return rows

    def _reconstruct_row(
        self, filter_type: int, scanline: bytes, prev_row: bytes, bpp: int
    ) -> bytes:
        """Apply inverse PNG scanline filter (None, Sub, Up, Average, Paeth) to one row."""
        if filter_type == 0:
            return scanline
        if filter_type > 4:
            raise PngStampDecodeError("Invalid PNG scanline filter type byte.")
        out = bytearray(len(scanline))
        for idx, raw_byte in enumerate(scanline):
            left = out[idx - bpp] if idx >= bpp else 0
            above = prev_row[idx]
            if filter_type == 1:
                pred = left
            elif filter_type == 2:
                pred = above
            elif filter_type == 3:
                pred = (left + above) >> 1
            else:
                pred = _paeth_predictor(left, above, prev_row[idx - bpp] if idx >= bpp else 0)
            out[idx] = (raw_byte + pred) & 0xFF
        return bytes(out)

    def _normalize_planes(
        self,
        rows: list[bytes],
        header: _PngHeader,
        palette: list[tuple[int, int, int]] | None,
        trns: bytes | None,
    ) -> tuple[bool, bytes, bytes | None]:
        """Convert unfiltered scanlines into 8-bit grayscale/RGB and optional alpha planes."""
        if header.color_type == 0:
            return self._decode_grayscale(rows, header, trns)
        if header.color_type == 2:
            return self._decode_rgb(rows, header, trns)
        if header.color_type == 3:
            assert palette is not None
            return self._decode_indexed(rows, header, palette, trns)
        return self._decode_alpha_interleaved(rows, header)

    def _decode_grayscale(
        self, rows: list[bytes], header: _PngHeader, trns: bytes | None
    ) -> tuple[bool, bytes, bytes | None]:
        """Normalize color type 0 grayscale scanlines and optional tRNS colorkey."""
        color = bytearray()
        key = struct.unpack(">H", trns)[0] if trns is not None else None
        alpha = bytearray() if key is not None else None
        for row in rows:
            for raw_val in _unpack_row_samples(row, header.width, 1, header.bit_depth):
                color.append(_scale_sample_to_8bit(raw_val, header.bit_depth))
                if alpha is not None:
                    alpha.append(0 if raw_val == key else 255)
        return True, bytes(color), (bytes(alpha) if alpha is not None else None)

    def _decode_rgb(
        self, rows: list[bytes], header: _PngHeader, trns: bytes | None
    ) -> tuple[bool, bytes, bytes | None]:
        """Normalize color type 2 RGB scanlines and optional 3-channel tRNS colorkey."""
        color = bytearray()
        key_rgb = struct.unpack(">HHH", trns) if trns is not None else None
        alpha = bytearray() if key_rgb is not None else None
        depth = header.bit_depth
        for row in rows:
            samples = _unpack_row_samples(row, header.width, 3, depth)
            for idx in range(0, len(samples), 3):
                rgb = (samples[idx], samples[idx + 1], samples[idx + 2])
                color.extend(_scale_sample_to_8bit(ch, depth) for ch in rgb)
                if alpha is not None:
                    alpha.append(0 if rgb == key_rgb else 255)
        return False, bytes(color), (bytes(alpha) if alpha is not None else None)

    def _decode_indexed(
        self,
        rows: list[bytes],
        header: _PngHeader,
        palette: list[tuple[int, int, int]],
        trns: bytes | None,
    ) -> tuple[bool, bytes, bytes | None]:
        """Expand color type 3 palette indices into 8-bit RGB and optional tRNS alpha."""
        color = bytearray()
        pal_len = len(palette)
        alpha_lut = list(trns) + [255] * (pal_len - len(trns)) if trns is not None else None
        alpha = bytearray() if alpha_lut is not None else None
        for row in rows:
            for idx in _unpack_row_samples(row, header.width, 1, header.bit_depth):
                if idx >= pal_len:
                    raise PngStampDecodeError("PNG palette index exceeds PLTE entry count.")
                color.extend(palette[idx])
                if alpha is not None and alpha_lut is not None:
                    alpha.append(alpha_lut[idx])
        return False, bytes(color), (bytes(alpha) if alpha is not None else None)

    def _decode_alpha_interleaved(
        self, rows: list[bytes], header: _PngHeader
    ) -> tuple[bool, bytes, bytes]:
        """Split color type 4 (Gray+Alpha) or color type 6 (RGBA) into 8-bit planes."""
        is_gray = header.color_type == 4
        color_ch = 1 if is_gray else 3
        stride = color_ch + 1
        depth = header.bit_depth
        color, alpha = bytearray(), bytearray()
        for row in rows:
            samples = _unpack_row_samples(row, header.width, stride, depth)
            for idx in range(0, len(samples), stride):
                color.extend(
                    _scale_sample_to_8bit(samples[idx + ch], depth) for ch in range(color_ch)
                )
                alpha.append(_scale_sample_to_8bit(samples[idx + color_ch], depth))
        return is_gray, bytes(color), bytes(alpha)


def _compute_knockout_alpha(min_channel: int, threshold: int) -> int:
    """Compute soft-ramp alpha in 0..255 from pixel minimum channel brightness."""
    if min_channel >= threshold:
        return 0
    ramp_low = max(0, threshold - _WHITE_RAMP_WIDTH)
    if min_channel <= ramp_low:
        return 255
    span = threshold - ramp_low
    return (((threshold - min_channel) * 255) + (span // 2)) // span


def apply_white_background_removal(
    img: DecodedPngImage, threshold: int | None
) -> DecodedPngImage:
    """Synthesize a soft-ramp alpha mask knocking out near-white paper on opaque PNGs.

    Args:
        img: Normalized decoded PNG image.
        threshold: Brightness threshold in 0..255 above which pixels become transparent,
            or None to disable background removal.

    Returns:
        DecodedPngImage with synthesized alpha_samples when opaque, or img unchanged.
    """
    if threshold is None or img.alpha_samples is not None:
        return img
    if isinstance(threshold, bool) or not isinstance(threshold, int) or not 0 <= threshold <= 255:
        raise ValueError("threshold must be None or an integer in 0..255.")

    samples = img.color_samples
    if img.is_grayscale:
        alpha = bytes(_compute_knockout_alpha(lum, threshold) for lum in samples)
    else:
        alpha = bytes(
            _compute_knockout_alpha(min(samples[i], samples[i + 1], samples[i + 2]), threshold)
            for i in range(0, len(samples), 3)
        )
    return DecodedPngImage(
        width=img.width,
        height=img.height,
        is_grayscale=img.is_grayscale,
        color_samples=img.color_samples,
        alpha_samples=alpha,
    )
