"""Rebuild recovery text from original Drive bytes without changing the media cache."""
import hashlib
import json
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import fitz
from stage_susi_details import linked, sources, save, susi_preview, freshness


def verify(doc, root, fetch):
    md5 = doc["md5"]
    path = root / (md5 + ".json")
    if path.exists():
        saved = json.loads(path.read_text())
        if (saved["text"].strip() and saved["md5"] == md5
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
                pages = []
                for page in original:
                    scale = 2000 / max(page.rect.width, page.rect.height)
                    image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY)
                    result = subprocess.run(["tesseract", "stdin", "stdout", "-l", "spa+eng"],
                                            input=image.tobytes("png"), capture_output=True,
                                            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
                                            timeout=120, check=True)
                    # Tesseract terminates each page; the join supplies the boundary.
                    pages.append(result.stdout.decode().removesuffix("\f"))
                text = "\f".join(pages)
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
