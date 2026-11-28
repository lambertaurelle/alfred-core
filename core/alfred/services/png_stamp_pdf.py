"""In-memory PDF /Image XObject + /SMask stamp builder for decoded PNG signatures."""

from __future__ import annotations

import io

from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    NameObject,
    NumberObject,
)

from alfred.domain.security_models import DecodedPngImage


def _build_flate_image_xobject(
    raw_samples: bytes,
    width: int,
    height: int,
    color_space: str,
) -> EncodedStreamObject:
    """Create a Flate-compressed PDF /Image XObject stream with 8 bits per component."""
    decoded = DecodedStreamObject()
    decoded.set_data(raw_samples)
    encoded = decoded.flate_encode()
    encoded[NameObject("/Type")] = NameObject("/XObject")
    encoded[NameObject("/Subtype")] = NameObject("/Image")
    encoded[NameObject("/Width")] = NumberObject(width)
    encoded[NameObject("/Height")] = NumberObject(height)
    encoded[NameObject("/ColorSpace")] = NameObject(color_space)
    encoded[NameObject("/BitsPerComponent")] = NumberObject(8)
    return encoded


def build_png_stamp_pdf(img: DecodedPngImage) -> bytes:
    """Serialize a DecodedPngImage into a 1-page in-memory PDF with /Image and /SMask.

    Args:
        img: Normalized 8-bit grayscale or RGB image with optional 8-bit alpha plane.

    Returns:
        Complete 1-page PDF document bytes built exclusively in RAM.
    """
    writer = PdfWriter()
    color_space = "/DeviceGray" if img.is_grayscale else "/DeviceRGB"
    image_stream = _build_flate_image_xobject(
        img.color_samples,
        img.width,
        img.height,
        color_space,
    )
    if img.alpha_samples is not None:
        smask_stream = _build_flate_image_xobject(
            img.alpha_samples,
            img.width,
            img.height,
            "/DeviceGray",
        )
        image_stream[NameObject("/SMask")] = writer._add_object(smask_stream)

    image_ref = writer._add_object(image_stream)
    page = writer.add_blank_page(width=img.width, height=img.height)

    xobjects = DictionaryObject()
    xobjects[NameObject("/SigStamp")] = image_ref
    resources = DictionaryObject()
    resources[NameObject("/XObject")] = xobjects
    page[NameObject("/Resources")] = resources

    content_decoded = DecodedStreamObject()
    content_decoded.set_data(
        f"q {img.width} 0 0 {img.height} 0 0 cm /SigStamp Do Q\n".encode("ascii")
    )
    page[NameObject("/Contents")] = writer._add_object(content_decoded.flate_encode())

    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()
