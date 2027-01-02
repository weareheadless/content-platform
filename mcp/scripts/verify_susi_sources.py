"""Rebuild recovery text from original Drive bytes without changing the media cache."""
import hashlib
import json
import math
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import fitz
from stage_susi_details import linked, sources, save, susi_preview, freshness


def _ocr_page(page):
    # A single long marketing sheet can be dozens of screens tall. Keep
    # its narrow side readable without allocating a full-resolution bitmap.
    rect = page.rect
    long, short = sorted((rect.width, rect.height), reverse=True)
    tiles = min(32, max(1, math.ceil(0.8 * long / short))) if long > 2 * short else 1
    scale = min(2000 * tiles / long, 1600 / short) if tiles > 1 else 2000 / long
    axis = 1 if rect.height >= rect.width else 0
    parts = []
    for index in range(tiles):
        clip = fitz.Rect(rect)
        clip[axis] = rect[axis] + long * index / tiles
        clip[axis + 2] = rect[axis] + long * (index + 1) / tiles
        image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                                colorspace=fitz.csGRAY)
        result = subprocess.run(["tesseract", "stdin", "stdout", "-l", "spa+eng"],
                                input=image.tobytes("png"), capture_output=True,
                                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
                                timeout=120, check=True)
        parts.append(result.stdout.decode().removesuffix("\f"))
    return "\n".join(parts)


def verify(doc, root, fetch):
    md5 = doc["md5"]
    path = root / (md5 + ".json")
    if path.exists():
        saved = json.loads(path.read_text())
        if (saved["text"].strip() and saved["md5"] == md5
                and type(saved.get("page_count")) is int
                and saved["page_count"] == saved["text"].count("\f") + 1
                and saved["sha256"] == hashlib.sha256(saved["text"].encode()).hexdigest()):
            return "cached"
    with TemporaryDirectory(dir=root) as tmp:
        pdf = Path(doc["local_path"] or "")
        origin = "local"
        if not pdf.is_file() or hashlib.md5(pdf.read_bytes()).hexdigest() != md5:
            pdf = Path(tmp) / "original.pdf"
            fetch(doc["drive_file_id"], pdf)
            origin = "drive"
        raw = pdf.read_bytes()
        if hashlib.md5(raw).hexdigest() != md5:
            return "changed"
        with fitz.open(stream=raw, filetype="pdf") as original:
            page_count = len(original)
            text = "\f".join(page.get_text("text") for page in original)
            ocr = not text.strip()
            if ocr:
                text = "\f".join(_ocr_page(page) for page in original)
        save(path, dict(md5=md5, drive_file_id=doc["drive_file_id"], origin=origin,
                        ocr=ocr, page_count=page_count,
                        text=text, sha256=hashlib.sha256(text.encode()).hexdigest()))
        return origin if text.strip() else "no text"


def work(args):
    from mcp_server import drive
    def fetch(fid, dest):
        request = drive.get_drive_service().files().get_media(fileId=fid, supportsAllDrives=True)
        drive._write_media(request, dest)
    try:
        return verify(*args, fetch)
    except Exception as exc:
        return type(exc).__name__


def main(root):
    from collections import Counter
    os.umask(0o077)
    root.mkdir(exist_ok=True, parents=True)
    conn = susi_preview.open_readonly_db()
    docs = {}
    for item in json.loads((root.parent / "inventory.json").read_text()):
        slug, old = item["slug"], item["data"]
        if (slug and old.get("published") and old.get("saleStatus") in ("for-sale","presale","resale")
                and freshness.state_for(slug, conn=conn)["state"] != freshness.EXPIRED):
            if not linked(conn, item):
                continue
            for doc in sources(conn, slug):
                if doc["md5"]:
                    docs.setdefault(doc["md5"], doc)
    with ProcessPoolExecutor(max_workers=4) as pool:
        report = dict(zip(docs, pool.map(work, ((d,root) for d in docs.values()))))
    save(root.parent / "verification.json", report)
    print(Counter(report.values()))


if __name__ == "__main__":
    import sys
    main(Path(sys.argv[1]))
