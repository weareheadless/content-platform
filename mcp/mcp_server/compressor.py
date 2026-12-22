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

