# -*- coding: utf-8 -*-
"""
MCP Catalog — image compression.

Converts images to WebP (resized + quality-compressed) to save storage.
Images dominate the catalog footprint (raw Drive photos are 10-40MB each),
so converting to WebP at a reasonable max dimension cuts storage ~80%.

Keeps the original if WebP isn't smaller (some images are already small).
"""
import logging
from pathlib import Path

from PIL import Image, ImageOps

from . import config

log = logging.getLogger(__name__)


def compress_image(src: Path, dst: Path) -> Path | None:
    """Convert src image to a resized WebP at dst.

    Returns dst on success, None on failure. If the WebP isn't smaller than
    IMAGE_COMPRESS_RATIO * original, the original is copied instead.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp.webp")

    try:
        with Image.open(src) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            # Resize longest side to IMAGE_MAX_DIM.
            w, h = img.size
            if max(w, h) > config.IMAGE_MAX_DIM:
                scale = config.IMAGE_MAX_DIM / max(w, h)
                img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
            img.save(tmp, format="WEBP", quality=config.IMAGE_WEBP_QUALITY)
    except Exception as e:
        log.warning(f"Image compression failed for {src.name}: {e}")
        if tmp.exists():
            tmp.unlink()
        return None

    if not tmp.exists():
        return None

    orig_size = src.stat().st_size
    comp_size = tmp.stat().st_size
    if comp_size < orig_size * config.IMAGE_COMPRESS_RATIO:
        tmp.replace(dst)
        log.info(f"Compressed {src.name}: {orig_size // 1024}KB -> {comp_size // 1024}KB (webp)")
    else:
        tmp.unlink()
        # Not worth converting — keep the original. The source may already be the
        # destination: a Drive file that arrives as `.webp` gives
        # `result.with_suffix(".webp") == result`, and copying a file onto itself
        # raises SameFileError. That one file then failed every scan cycle for
        # days and turned healthy runs into failures.
        if src != dst:
            import shutil
            shutil.copy2(src, dst)
        log.info(f"Kept original {src.name} (webp not smaller)")
    return dst