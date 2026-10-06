# -*- coding: utf-8 -*-
"""
MCP Catalog — PDF compression.

Compresses PDFs with Ghostscript. Keeps the original if compression doesn't
save enough (some PDFs are already optimized) — never degrade quality for
<10% savings.
"""
import logging
import shutil
import subprocess
from pathlib import Path

from . import config

log = logging.getLogger(__name__)


def compress_pdf(src: Path, dst: Path) -> Path | None:
    """Compress src -> dst. Returns dst on success, None on failure.

    If the compressed result is not smaller than COMPRESS_RATIO * original,
    the original is kept instead (no quality loss). Handles src == dst
    (in-place compression) by compressing to a temp file first.
    """
    if src.suffix.lower() != ".pdf":
        if src != dst:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        return dst

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp.pdf")
    cmd = [
        "gs", "-sDEVICE=pdfwrite", f"-dPDFSETTINGS={config.GS_PDF_SETTINGS}",
        "-dNOPAUSE", "-dQUIET", "-dBATCH",
        f"-sOutputFile={tmp}", str(src),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception as e:
        log.warning(f"Ghostscript compression failed for {src.name}: {e}")
        if tmp.exists():
            tmp.unlink()
        if src != dst:
            shutil.copy2(src, dst)
        return dst

    if not tmp.exists():
        if src != dst:
            shutil.copy2(src, dst)
        return dst

    orig_size = src.stat().st_size
    comp_size = tmp.stat().st_size
    if comp_size < orig_size * config.COMPRESS_RATIO:
        tmp.replace(dst)
        log.info(f"Compressed {src.name}: {orig_size // 1024}KB -> {comp_size // 1024}KB")
    else:
        tmp.unlink()
        log.info(f"Kept original {src.name} (compression not worth it: {comp_size // 1024}KB vs {orig_size // 1024}KB)")
        if src != dst:
            shutil.copy2(src, dst)
    return dst


def _rasterize_pdf_to_limit(src: Path, dst: Path, max_bytes: int) -> Path | None:
    """Create an image-based PDF when vector compression cannot meet the limit."""
    try:
        import fitz
    except ImportError:
        log.warning("PyMuPDF is unavailable; cannot rasterize %s", src.name)
        return None

    # Keep the first pass readable, then reduce resolution and JPEG quality if
    # the source is still too large for the external CMS.
    profiles = ((72, 50), (60, 45), (50, 40))
    for index, (dpi, quality) in enumerate(profiles):
        candidate = dst.with_name(f".{dst.name}.raster-{index}.tmp")
        source_doc = None
        output_doc = None
        try:
            source_doc = fitz.open(str(src))
            output_doc = fitz.open()
            scale = dpi / 72
            for page in source_doc:
                pixmap = page.get_pixmap(
                    matrix=fitz.Matrix(scale, scale),
                    colorspace=fitz.csRGB,
                    alpha=False,
                )
                image_bytes = pixmap.tobytes("jpg", jpg_quality=quality)
                output_page = output_doc.new_page(
                    width=page.rect.width,
                    height=page.rect.height,
                )
                output_page.insert_image(page.rect, stream=image_bytes)
            output_doc.save(str(candidate), garbage=4, clean=True, deflate=True)
        except Exception as exc:
            log.warning("PDF rasterization failed for %s: %s", src.name, exc)
        finally:
            if output_doc is not None:
                output_doc.close()
            if source_doc is not None:
                source_doc.close()

        if not candidate.exists():
            continue
        size = candidate.stat().st_size
        if size <= max_bytes:
            candidate.replace(dst)
            log.info(
                "Rasterized %s for size limit: %dKB -> %dKB (%ddpi, JPEG %d)",
                src.name,
                src.stat().st_size // 1024,
                size // 1024,
                dpi,
                quality,
            )
            return dst
        candidate.unlink()

    return None


def compress_pdf_to_limit(src: Path, dst: Path, max_bytes: int) -> Path | None:
    """Create a PDF derivative no larger than ``max_bytes``.

    This is intentionally separate from :func:`compress_pdf`: an ordinary
    catalog compression keeps the source when savings are modest, while an
    external CMS may reject the source solely because it exceeds its file
    size limit. The source is never modified.
    """
    if src.stat().st_size <= max_bytes:
        return src
    if src.suffix.lower() != ".pdf":
        return None

    dst.parent.mkdir(parents=True, exist_ok=True)
    attempts = [
        (config.GS_PDF_SETTINGS, []),
        ("/screen", []),
        ("/screen", [
            "-dCompatibilityLevel=1.4",
            "-dDownsampleColorImages=true",
            "-dDownsampleGrayImages=true",
            "-dDownsampleMonoImages=true",
            "-dColorImageResolution=60",
            "-dGrayImageResolution=60",
            "-dMonoImageResolution=120",
            "-dColorImageDownsampleType=/Bicubic",
            "-dGrayImageDownsampleType=/Bicubic",
            "-dMonoImageDownsampleType=/Subsample",
            "-dJPEGQ=50",
            "-dDetectDuplicateImages=true",
        ]),
    ]
    best: Path | None = None
    best_size = 0
    for index, (setting, extra) in enumerate(attempts):
        tmp = dst.with_name(f".{dst.name}.{index}.tmp")
        cmd = [
            "gs", "-sDEVICE=pdfwrite", f"-dPDFSETTINGS={setting}",
            *extra, "-dNOPAUSE", "-dQUIET", "-dBATCH",
            f"-sOutputFile={tmp}", str(src),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True,
                           timeout=300)
        except Exception as e:
            log.warning("PDF size-limit compression failed for %s: %s",
                        src.name, e)
            if tmp.exists():
                tmp.unlink()
            continue
        if not tmp.exists():
            continue
        size = tmp.stat().st_size
        if best is None or size < best_size:
            if best is not None and best.exists():
                best.unlink()
            best, best_size = tmp, size
        else:
            tmp.unlink()
        if size <= max_bytes:
            best.replace(dst)
            log.info("Compressed %s for size limit: %dKB -> %dKB",
                     src.name, src.stat().st_size // 1024, size // 1024)
            return dst

    if best is not None and best.exists():
        best.unlink()
    rasterized = _rasterize_pdf_to_limit(src, dst, max_bytes)
    if rasterized is not None:
        return rasterized
    log.warning("Could not compress %s below %d bytes (smallest result: %d)",
                src.name, max_bytes, best_size)
    return None
