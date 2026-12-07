# -*- coding: utf-8 -*-
"""Build `data:` URLs that state an image's real type.

The vision providers reject a data URL whose declared MIME type does not match
the bytes ("The image data is not a JPEG image, which its data URL says it is").
Every image this service sends used to be labelled `image/jpeg`, including PNG
price lists and WebP photos, so those calls failed with HTTP 400.

One helper: read the type from the magic numbers, and only convert when the
bytes are a format the vision API does not accept. The imaging library is
already a dependency (``image_compressor``); nothing new is added.
"""
from __future__ import annotations

import base64
import io
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Data-URL types the vision APIs accept as image input.
ACCEPTED_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


class UnsupportedImageError(ValueError):
    """The bytes are not an image this service can send, even after conversion."""


def sniff_image_type(data: bytes) -> str | None:
    """The image's MIME type from its magic numbers, or None if unrecognised."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _convert_to_png(data: bytes, source: str) -> bytes:
    """Decode any format Pillow reads and re-encode it as PNG."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.mode not in ("RGB", "RGBA", "L", "LA"):
                image = image.convert("RGB")
            out = io.BytesIO()
            image.save(out, format="PNG")
    except Exception as exc:
        head = data[:12].hex() or "empty"
        raise UnsupportedImageError(
            f"cannot read image {source or '<bytes>'} (first bytes {head}); "
            "refusing to send a data URL with a guessed type") from exc
    return out.getvalue()


def data_url_for_bytes(data: bytes, *, source: str = "") -> str:
    """A `data:` URL whose MIME type matches the bytes.

    Formats the vision API accepts are sent as they are. Anything else that
    Pillow can decode is converted to PNG. Bytes that are not an image raise
    ``UnsupportedImageError`` instead of being mislabelled.
    """
    mime = sniff_image_type(data)
    if mime is None or mime not in ACCEPTED_TYPES:
        if mime is None:
            log.info("image %s has no recognised signature; converting to PNG", source or "<bytes>")
        else:
            log.info("image %s is %s; converting to PNG for the vision API", source or "<bytes>", mime)
        data = _convert_to_png(data, source)
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def data_url_for_path(path: str | Path) -> str:
    """A `data:` URL for an image file, typed from its bytes (not its suffix)."""
    image_path = Path(path)
    return data_url_for_bytes(image_path.read_bytes(), source=str(image_path))
