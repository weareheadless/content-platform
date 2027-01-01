"""Single-provider vision reads for listing images, keyed by delivered bytes."""
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import fcntl
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps

from . import llm_chain, config, db

PROMPT = """Review this single development image visually. Return JSON only:
{"category":"construction|showroom|interior|exterior|amenity|floor_plan|render|document|other",
"is_real_estate":true,"is_construction":false,"is_showroom":false,
"alt":{"en":"...","es":"..."},"caption":{"en":"...","es":"..."}}
Choose ONE category. An unfinished building or worksite is construction even
in an aerial view. Showroom means a furnished model home. Use render for
architectural visualizations. Floor_plan is a layout drawing. Price sheets,
availability/status charts, advertisements, logos and text graphics are
document. People, unrelated or ambiguous content are other. Document and
other are not real estate. Set is_real_estate false for document and other,
true for all seven remaining categories. Set is_construction true only for
construction and is_showroom true only for showroom; otherwise set each
false. Check all three flags against your category before returning. Describe visible
details in both English and natural Mexican Spanish, concise alt and one
sentence caption each. No inferred facts, locations, dates or sales claims."""


def guard_processing():
    # Drive's dependencies import unittest.mock even in the PM2 scanner.
    scanner = Path(sys.argv[0]).resolve() == Path(__file__).resolve().parents[1] / "scripts/run_mcp_scanner.py"
    if (os.getenv("MCP_TEST_ISOLATION") or os.getenv("PYTEST_CURRENT_TEST")
            or "pytest" in sys.modules or (not scanner and db._running_under_tests())):
        raise RuntimeError("Live photo processing disabled in tests")


class InconsistentFlags(ValueError):
    """A single invalid review must not block unrelated images."""


def read_image(path, slug, *, expected_digest=None):
    guard_processing()
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        raise RuntimeError("Image changed before review")
    with Image.open(io.BytesIO(raw)) as im:
        im.thumbnail((768, 768))
        buf = io.BytesIO()
        ImageOps.exif_transpose(im).convert("RGB").save(buf, "JPEG", quality=85)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    providers = llm_chain.chain(order=["opencode"])
    if len(providers) != 1 or providers[0].name != "opencode":
        raise RuntimeError("No authorized vision provider")
    result, provider = llm_chain.chat(
        messages=[{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": url}},
        ]}],
        payload={"temperature": 0, "max_tokens": 3000, "thinking": {"type": "disabled"},
                 "response_format": {"type": "json_object"}},
        providers=providers, purpose="drip_vision", ref=digest, dev_slug=slug,
    )
    row = json.loads(llm_chain.content_of(result))
    category = row["category"]
    if category not in {"construction", "showroom", "interior", "exterior",
                        "amenity", "floor_plan", "render", "document", "other"}:
        raise ValueError("Invalid image category")
    if (row.get("is_real_estate") is not (category not in {"document", "other"})
            or row.get("is_construction") is not (category == "construction")
            or row.get("is_showroom") is not (category == "showroom")):
        raise InconsistentFlags("Inconsistent image flags")
    for field in ("alt", "caption"):
        for lang in ("en", "es"):
            if not isinstance(row[field][lang], str) or not row[field][lang].strip():
                raise ValueError("Missing bilingual image text")
    return dict(row, sha256=digest, model=provider.model)


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS drip_image_reviews(
        sha256 TEXT PRIMARY KEY, review TEXT NOT NULL,
        reviewed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS drip_image_sources(
        document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
        source_md5 TEXT, sha256 TEXT NOT NULL, public_url TEXT,
        width INTEGER, height INTEGER, mime TEXT, captured_at TEXT)""")


def capture_time(file):
    value = (file.get("imageMediaMetadata") or {}).get("time")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def observe(doc, file):
    conn = db.get_conn()
    initialize(conn)
    stamp = capture_time(file)
    prior = conn.execute("""SELECT captured_at FROM drip_image_sources
        WHERE document_id=? AND source_md5 IS ?""", (doc["id"], doc["md5"])).fetchone()
    if prior is None or (stamp and prior[0] != stamp):
        process(doc, stamp)


@contextmanager
def lock_image(digest):
    locks = config.DATA_DIR / "drip-locks"
    locks.mkdir(exist_ok=True)
    with (locks / digest[:2]).open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def process(doc, captured_at=None):
    """Never attach a review to a replaced source or publish rejected images."""
    guard_processing()
    from . import document_reads
    doc = dict(doc)
    path = Path(doc["local_path"]).resolve()
    if not path.is_relative_to(config.STORAGE_DIR.resolve()):
        raise ValueError("Image outside catalog storage")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    conn = db.get_conn()
    initialize(conn)
    root = (db.get_development(doc["dev_slug"]) or {}).get("drive_folder_id")
    with lock_image(digest):
        cached = conn.execute("SELECT review FROM drip_image_reviews WHERE sha256=?",
                              (digest,)).fetchone()
        if cached:
            row = json.loads(cached[0])
            if row["sha256"] != digest:
                raise RuntimeError("Cached image digest mismatch")
        else:
            if not document_reads.reserve_photo(doc, digest):
                return False  # Held sources must not interrupt unrelated scanner work.
            row = read_image(path, doc["dev_slug"], expected_digest=digest)
            if row["sha256"] != digest:
                raise RuntimeError("Image changed during review")
            with conn:
                conn.execute("INSERT INTO drip_image_reviews(sha256,review) VALUES (?,?)",
                             (digest, json.dumps(row)))
        with Image.open(io.BytesIO(raw)) as im:
            width, height = im.size
            mime = im.get_format_mimetype()
        if cached:
            # Reusing a verified derivative must protect this source hash too;
            # reserve_photo only records the alias here and never calls a provider.
            document_reads.reserve_photo(doc, digest)
        with conn:
            # The receipt is durable already. Recheck after alias reservation
            # and exclude concurrent catalog changes through projection.
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM documents WHERE id=?", (doc["id"],)).fetchone()
            dev = db.get_development(doc["dev_slug"])
            tag = row["category"] if row["category"] in {"construction","showroom"} else None
            fields = ("caption", "caption_category", "is_real_estate", "fresh_tag")
            projection = (row["caption"]["en"], row["category"], row["is_real_estate"], tag)
            saved = tuple(current[k] for k in fields) if current else None
            if (not dev or dev.get("drive_folder_id") != root or db.remap_pending(doc["dev_slug"])
                    or not current or not db.public_source(dict(current))
                    or any(current[k] != doc[k] for k in ("dev_slug", "drive_file_id", "md5", "local_path"))
                    # Allow an identical replay when only the source link was lost.
                    or saved not in (tuple(doc[k] for k in fields), projection)
                    # A fresh scanner snapshot can already include a correction.
                    or (cached and (current["caption"] or "").strip() and saved != projection)
                    or path.read_bytes() != raw):
                raise RuntimeError("Stale photo source")
            url = None
            if (row["is_real_estate"] and current["publicly_shareable"]
                    and len(raw) <= 16*1024*1024 and mime in {"image/webp", "image/jpeg", "image/png"}):
                suffix = {"image/webp":"webp", "image/jpeg":"jpg", "image/png":"png"}[mime]
                target = config.WIRE_IMAGE_DIR / f"{digest}.{suffix}"
                if not target.exists():
                    with tempfile.NamedTemporaryFile(dir=target.parent) as f:
                        f.write(raw)
                        f.flush()
                        os.fchmod(f.fileno(), 0o644)
                        os.link(f.name, target)
                if target.read_bytes() != raw:
                    raise RuntimeError("Origin digest mismatch")
                url = f"{config.WIRE_IMAGE_BASE_URL}/{target.name}"
            changed = conn.execute("""UPDATE documents SET caption=?,caption_category=?,
                is_real_estate=?,fresh_tag=? WHERE id=? AND md5 IS ? AND local_path=?""",
                (*projection, doc["id"],doc["md5"],doc["local_path"]))
            if not changed.rowcount:
                raise RuntimeError("Stale document")
            conn.execute("""INSERT INTO drip_image_sources
                (document_id,source_md5,sha256,public_url,width,height,mime,captured_at)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET
                source_md5=excluded.source_md5,sha256=excluded.sha256,
                public_url=excluded.public_url,width=excluded.width,height=excluded.height,
                mime=excluded.mime,captured_at=coalesce(excluded.captured_at,
                CASE WHEN sha256=excluded.sha256 THEN captured_at END)""",
                (doc["id"],doc["md5"],digest,url,width,height,mime,captured_at))
        if url:
            from . import drip_evidence
            source = conn.execute("""SELECT d.dev_slug,d.publicly_shareable,d.relevance,
                d.modified_time,d.created_at,m.mapping_state,m.folder_kind,m.verified_at,
                m.folder_id,v.drive_folder_id,s.captured_at,s.sha256
                FROM documents d JOIN developments v ON v.slug=d.dev_slug
                JOIN development_drive_mappings m ON m.dev_slug=d.dev_slug AND m.is_current=1
                JOIN drip_image_sources s ON s.document_id=d.id
                WHERE d.id=?""", (doc["id"],)).fetchone()
            if source:
                try:
                    ref = drip_evidence.evidence(dict(source))
                except ValueError:
                    return row
                drip_evidence.publish_reference(ref)
        return row
