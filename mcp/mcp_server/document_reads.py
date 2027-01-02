"""Paid-work eligibility and replay. Missing fields never authorize a read."""
from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import contextmanager
from functools import lru_cache

from . import config, db

PRICE_TYPES = ("price_list", "availability_map")


def version(doc):
    return doc.get("md5") or doc.get("modified_time")


def matches(doc, row):
    role = doc.get("doc_type_override") or doc.get("doc_type")
    return bool(row and version(doc) and row.get("document_hash") == version(doc)
                and row.get("drive_file_id") == doc.get("drive_file_id")
                and (not role or row.get("doc_type") == role))


def matching_extraction(doc):
    from . import extract_info
    row = extract_info.get_extraction(doc["dev_slug"], doc["drive_file_id"])
    return row if matches(doc, row) else None


def key(doc):
    # Workspace timestamps are comparable only within the same Drive file.
    if doc.get("md5"):
        return "md5:" + doc["md5"]
    if doc.get("modified_time"):
        return f"drive:{doc['drive_file_id']}:{doc['modified_time']}"
    return None


def requested(conn, doc):
    # Allow read-only estimates before the schema upgrade. A writer must
    # still insert a reservation successfully before calling any provider.
    return not key(doc) or bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='document_read_requests'"
    ).fetchone() and conn.execute(
        "SELECT 1 FROM document_read_requests WHERE content_key=?", (key(doc),)
    ).fetchone())


def recovery_marker(directory, digest):
    """A spend guard only. Draft answers never enter the catalog."""
    return directory / ("content-" + hashlib.sha256(digest.encode()).hexdigest() + ".requested")


@contextmanager
def reservation_lock(directory):
    """Serialize the read-only recovery marker with the catalog commit."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "reservations.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def recovery_ref(slug, digest):
    return hashlib.sha256(json.dumps([slug, "susi_detail_read", digest]).encode()).hexdigest()


def recovery_requested(conn, directory, digest):
    if recovery_marker(directory, digest).exists():
        return True
    # Old requests were scoped to the original development. Include copies
    # and requests for a development whose source has since been replaced.
    owners = conn.execute(
        "SELECT dev_slug FROM documents WHERE md5=? UNION "
        "SELECT dev_slug FROM model_calls WHERE purpose='susi_detail_read'", (digest,))
    refs = {recovery_ref(slug, digest) for (slug,) in owners if slug}
    if not refs:
        return False
    if any((directory / (ref + ".requested")).exists() for ref in refs):
        return True
    return bool(conn.execute(
        f"SELECT 1 FROM model_calls WHERE ref IN ({','.join('?' for _ in refs)}) LIMIT 1",
        tuple(refs)).fetchone())


@lru_cache(maxsize=2)
def _legacy_improvement_keys(path, stamp):
    from . import improve_drip
    hashes, unversioned = set(), set()
    for name, entry in improve_drip.load_ledger().items():
        if entry["md5"]:
            hashes.add(entry["md5"])
        else:
            unversioned.add(name.split("|")[2])
    return hashes, unversioned


def _external_request(conn, doc):
    from . import improve_drip
    path = improve_drip._ledger_path()
    if path.parent.exists():
        if not path.is_file():
            raise improve_drip.LedgerError("Missing improvement ledger; restore before spending")
        stat = path.stat()
        hashes, unversioned = _legacy_improvement_keys(path, (stat.st_ino, stat.st_mtime_ns))
        if doc.get("md5") in hashes or doc["drive_file_id"] in unversioned:
            return True
    # Legacy attempts were logged against Drive IDs, including failures with
    # unknown charges. Only a later Drive modification rules out a repeat.
    # Check copies too, using each file's own modification time.
    digest = doc.get("md5")
    if conn.execute(
        """SELECT 1 FROM documents d JOIN model_calls m ON m.ref=d.drive_file_id
           WHERE (d.drive_file_id=? OR d.md5=?)
             AND m.purpose IN ('price_list','document_facts','document','developer_cv')
             AND (julianday(d.modified_time) IS NULL OR julianday(m.called_at) IS NULL
                  OR julianday(m.called_at)>=julianday(d.modified_time)) LIMIT 1""",
        (doc["drive_file_id"], digest or None),
    ).fetchone():
        return True
    if not digest:
        return False
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='drip_image_sources'").fetchone():
        if conn.execute("SELECT 1 FROM drip_image_sources WHERE source_md5=? LIMIT 1",
                        (digest,)).fetchone():
            return True
    cache = config.DATA_DIR / "reports" / "susi-readings"
    return recovery_requested(conn, cache, digest)


def known(conn, doc):
    """Include pre-reservation readings, even under another name or reader."""
    if requested(conn, doc):
        return True
    params = {"v": version(doc), "fid": doc["drive_file_id"], "hash": doc.get("md5") or None}
    for table, field in (("extracted", "document_hash"), ("extraction_versions", "document_hash"),
                         ("price_sqm", "source_md5"), ("price_sqm_history", "source_md5")):
        # An unversioned legacy reading blocks a blind purchase for this ID,
        # but can never be copied into a versioned result.
        paid = "AND coalesce(model,'') != 'source_rules'" if field == "document_hash" else ""
        if conn.execute(
            f"""SELECT 1 FROM {table}
                WHERE (({field}=:v AND (:hash IS NOT NULL OR drive_file_id=:fid))
                       OR (drive_file_id=:fid AND nullif({field},'') IS NULL)) {paid}
                LIMIT 1""", params
        ).fetchone():
            return True
    if conn.execute(
        """SELECT 1 FROM developer_cv_reads WHERE
           (drive_file_id=? AND json_extract(payload_json,'$.content_key') IS NULL)
           OR json_extract(payload_json,'$.content_key')=?""",
        (doc["drive_file_id"], key(doc))
    ).fetchone():
        return True
    return _external_request(conn, doc)


@contextmanager
def _write():
    if db.get_conn().in_transaction:
        raise RuntimeError("A document reservation needs its own committed transaction")
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def current(doc, *, saving_receipt=False):
    role = doc.get("doc_type_override") or doc["doc_type"]
    live = db.get_document_by_drive_id(doc["dev_slug"], doc["drive_file_id"])
    relevance = str((live or {}).get("relevance") or "").strip().lower()
    held_receipt = saving_receipt and relevance in ("review", "mismatch")
    if (not live or not key(doc) or key(live) != key(doc)
            or db.remap_pending(doc["dev_slug"])
            or not live.get("publicly_shareable", 1)
            or (not db.public_source(live) and not held_receipt)
            or (live.get("doc_type_override") or live["doc_type"]) != role):
        return False
    if role in PRICE_TYPES:
        # A verdict change must not apply a price, but can still retain the
        # result of a request reserved before the verdict changed.
        return db.is_price_document(live) or (
            held_receipt or (saving_receipt and relevance == "developer"))
    return live.get("is_real_estate") != 0


def reserve_photo(doc, digest, *, new_folder=None):
    """Protect both Drive bytes and the locally compressed image before review."""
    with reservation_lock(config.DATA_DIR / "reports" / "susi-readings"), _write() as conn:
        live = db.get_document_by_drive_id(doc["dev_slug"], doc["drive_file_id"])
        # Photo review establishes is_real_estate, so it starts unset or false.
        if new_folder is not None:
            dev = db.get_development(doc["dev_slug"])
            if live or not new_folder or not dev or dev["drive_folder_id"] != new_folder:
                return False
        elif (not live or live["md5"] != doc["md5"] or live["id"] != doc["id"]
              or live["local_path"] != doc["local_path"] or not db.public_source(live)):
            return False
        if not doc.get("md5") or db.remap_pending(doc["dev_slug"]):
            return False
        photo_key = "photo:" + digest
        # A saved review can predate the ledger. Bind both identities even
        # when the current projection already makes known() true.
        cached = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='drip_image_reviews'"
        ).fetchone() and conn.execute(
            "SELECT 1 FROM drip_image_reviews WHERE sha256=?", (digest,)
        ).fetchone()
        if not cached and known(conn, doc):
            return False
        derivative_reserved = conn.execute(
            "SELECT 1 FROM document_read_requests WHERE content_key=?", (photo_key,)
        ).fetchone()
        derivative_called = conn.execute(
            "SELECT 1 FROM model_calls WHERE purpose='drip_vision' AND ref=? LIMIT 1",
            (digest,)).fetchone()
        # Protect aliases even when an earlier call may already have charged.
        for content in (key(doc), photo_key):
            conn.execute("""INSERT OR IGNORE INTO document_read_requests
                (content_key,dev_slug,drive_file_id,requested_at) VALUES (?,?,?,?)""",
                (content, doc["dev_slug"], doc["drive_file_id"], db._now()))
    return not (cached or derivative_reserved or derivative_called)


def reserve(doc, *, force_id=None):
    """Commit before spending. Only an explicit operator run has a force ID."""
    with reservation_lock(config.DATA_DIR / "reports" / "susi-readings"), _write() as conn:
        if not current(doc) or (not force_id and known(conn, doc)):
            return False
        content = key(doc)
        for request in ([f"force:{force_id}:{content}", content] if force_id else [content]):
            inserted = conn.execute(
                """INSERT OR IGNORE INTO document_read_requests
                   (content_key,dev_slug,drive_file_id,requested_at) VALUES (?,?,?,?)""",
                (request, doc["dev_slug"], doc["drive_file_id"], db._now()))
            if not inserted.rowcount and request != content:
                return False
    return True


def save_pending(doc, result, *, force_id=None):
    """Commit a parsed successful reader result before applying catalog views."""
    content = key(doc)
    if not content:
        return False
    request_key = f"force:{force_id}:{content}" if force_id else content
    with _write() as conn:
        if not current(doc, saving_receipt=True):
            return False
        cursor = conn.execute(
            """UPDATE document_read_requests
                  SET pending_json=?, pending_version=?, pending_role=?, pending_force_id=?
                WHERE content_key=? AND dev_slug=? AND drive_file_id=? AND applied=0""",
            (json.dumps(result, ensure_ascii=False, sort_keys=True), version(doc),
             doc.get("doc_type_override") or doc["doc_type"],
             str(force_id) if force_id is not None else None,
             request_key, doc["dev_slug"], doc["drive_file_id"]))
        return bool(cursor.rowcount)


def consume_pending(doc, apply, *, force_id=None):
    """Read, validate, apply, and clear a receipt under one write lock."""
    content = key(doc)
    if not content:
        return None
    request_key = f"force:{force_id}:{content}" if force_id else content
    with _write() as conn:
        row = conn.execute(
            """SELECT request.pending_json, request.pending_version,
                      request.pending_role, request.pending_force_id
                 FROM document_read_requests request
                WHERE request.content_key=? AND request.dev_slug=? AND request.drive_file_id=?
                  AND NOT EXISTS (
                    SELECT 1 FROM document_read_requests newer
                     WHERE newer.rowid > request.rowid AND newer.applied=1
                       AND newer.dev_slug=request.dev_slug
                       AND newer.drive_file_id=request.drive_file_id
                       AND newer.pending_version=request.pending_version
                       AND newer.pending_role=request.pending_role
                  )""",
            (request_key, doc["dev_slug"], doc["drive_file_id"])).fetchone()
        role = doc.get("doc_type_override") or doc["doc_type"]
        expected_force = str(force_id) if force_id is not None else None
        if (not row or not row["pending_json"]
                or row["pending_version"] != version(doc)
                or row["pending_role"] != role
                or row["pending_force_id"] != expected_force
                or not current(doc)):
            return None
        result = json.loads(row["pending_json"])
        applied = apply(conn, result)
        if applied is None or applied is False:
            return None
        conn.execute(
            "UPDATE document_read_requests SET pending_json=NULL, applied=1 WHERE content_key=?",
            (request_key,))
        if force_id is not None:
            # A successful forced read supersedes any ordinary interrupted
            # receipt for these exact bytes/ID/role in this same commit.
            _clear_superseded_ordinary(conn, doc)
        return result if applied is True else applied


def _clear_superseded_ordinary(conn, doc):
    """Discard an ordinary receipt superseded by a successful forced read."""
    conn.execute(
        """UPDATE document_read_requests
              SET pending_json=NULL,pending_version=NULL,pending_role=NULL,pending_force_id=NULL
            WHERE content_key=? AND dev_slug=? AND drive_file_id=?
              AND applied=0 AND pending_version=? AND pending_role=?""",
        (key(doc), doc["dev_slug"], doc["drive_file_id"], version(doc),
         doc.get("doc_type_override") or doc["doc_type"]))


def claim(doc, *, force_id=None):
    if reserve(doc, force_id=force_id):
        return True
    replay(doc)
    return False


def cached_price(conn, doc):
    """An unsuppressed price reading of this content in this development."""
    from . import price_sqm
    slug, fid, digest = doc["dev_slug"], doc["drive_file_id"], version(doc)
    # Image captioning marks scans as non-gallery media, including price sheets.
    if (not digest or not db.is_price_document(doc) or not db.public_source(doc)
            or db.remap_pending(slug, conn=conn)):
        return None
    if price_sqm._price_suppression_reason(slug, fid, digest, conn,
                                           content_hash=bool(doc.get("md5"))):
        return None
    latest = {}
    for table, order in (("price_sqm", "updated_at"), ("price_sqm_history", "id")):
        rows = conn.execute(
            f"""SELECT p.* FROM {table} p
                 JOIN documents d ON d.dev_slug=p.dev_slug AND d.drive_file_id=p.drive_file_id
                 WHERE p.dev_slug=? AND p.source_md5=?
                   AND d.publicly_shareable=1
                   AND lower(trim(coalesce(d.relevance,''))) NOT IN ('mismatch','review','developer')
                   AND coalesce(nullif(d.doc_type_override,''),d.doc_type)=?
                   AND (d.drive_file_id=? OR (? AND d.md5=p.source_md5))
                 ORDER BY p.{order} DESC, p.drive_file_id""",
            (slug, digest, doc.get("doc_type_override") or doc["doc_type"],
             fid, bool(doc.get("md5"))))
        for row in rows:
            if row["drive_file_id"] == fid:
                # An exact history row outranks another file's current view.
                latest = {fid: dict(row)}
                break
            latest.setdefault(row["drive_file_id"], dict(row))
        if fid in latest:
            break
    selected = None
    for row in latest.values():
        envelope = price_sqm.decode_type_ranges(row.get("type_ranges_json")) or {}
        if (row.get("expired_at") or envelope.get("status_needs_image")
                or price_sqm._currency_contradiction(envelope.get("currency_quote"),
                    str(envelope.get("currency") or row.get("currency") or "").upper())):
            return None
        if len(latest) > 1:
            # Compare the projected content, excluding timestamps and file IDs.
            try:
                payload = (json.loads(row["type_ranges_json"]), json.loads(row["units_json"] or "[]"),
                           row["currency"], row["notes"], row["size_m2_min"], row["size_m2_max"],
                           *(row[col] for col in db.PRICE_SQM_COLUMNS))
            except (TypeError, ValueError):
                return None
            if selected is not None and payload != expected:
                return None
            expected = payload
        if selected is None:
            selected = row
    return selected


def replay(doc):
    """Restore current views only within the same development and source role.

    Preserve the original model, reader version and history. Never transfer a
    reviewed suppression or an expired price to a fresh ID.
    """
    slug, fid, digest = doc["dev_slug"], doc["drive_file_id"], version(doc)
    if not digest:
        return
    role = doc.get("doc_type_override") or doc["doc_type"]
    with _write() as conn:
        if not current(doc):
            return
        archive_id = fid
        recipient_is_developer = False
        if role in PRICE_TYPES:
            row = cached_price(conn, doc)
            if not row or not row["type_ranges_json"]:
                return
            archive_id = row["drive_file_id"]
            if (db.get_price_sqm(slug, fid) or {}).get("source_md5") != digest:
                db.upsert_price_sqm(slug, fid, row["currency"],
                                    {k: row[col] for k, col in db.UNIT_TYPE_TO_COL.items()},
                                    row["notes"], digest, row["size_m2_min"], row["size_m2_max"],
                                    row["type_ranges_json"], row["units_json"], commit=False)
        else:
            live = db.get_document_by_drive_id(slug, fid)
            recipient_is_developer = (
                str(live.get("relevance") or "").strip().lower() == "developer"
            )
        candidates = conn.execute(
            """SELECT drive_file_id, data_json, model, created_at, extractor_version
                 FROM extraction_versions
                WHERE dev_slug=? AND document_hash=? AND doc_type=?
                  AND (drive_file_id=? OR (
                    ? AND EXISTS (
                      SELECT 1 FROM documents donor
                       WHERE donor.dev_slug=extraction_versions.dev_slug
                         AND donor.drive_file_id=extraction_versions.drive_file_id
                         AND donor.md5=extraction_versions.document_hash
                         AND coalesce(nullif(donor.doc_type_override,''), donor.doc_type)=extraction_versions.doc_type
                         AND donor.publicly_shareable=1
                         AND coalesce(donor.is_real_estate,1) != 0
                         AND lower(trim(coalesce(donor.relevance,''))) NOT IN ('mismatch','review')
                         AND (lower(trim(coalesce(donor.relevance,'')))='developer') = ?)))
                  AND coalesce(model,'') != 'source_rules'
               ORDER BY id DESC""", (slug, digest, role, archive_id,
                                     bool(doc.get("md5")) and role not in PRICE_TYPES,
                                     recipient_is_developer))
        saved = candidates.fetchone()
        if saved is None:
            return
        if role not in PRICE_TYPES and saved["drive_file_id"] != fid:
            # A different file ID is only a donor when no exact archive exists.
            # Compare the latest eligible result from each donor, even if an
            # intervening source-rule result was written afterward.
            latest = {saved["drive_file_id"]: saved}
            for row in candidates:
                if row["drive_file_id"] == fid:
                    saved = row
                    break
                latest.setdefault(row["drive_file_id"], row)
            else:
                try:
                    expected = json.loads(saved["data_json"])
                    if any(json.loads(row["data_json"]) != expected for row in latest.values()):
                        return
                except (TypeError, ValueError):
                    return
        conn.execute(
            """INSERT INTO extracted(dev_slug, drive_file_id, doc_type, data, model,
                                     created_at, document_hash, extractor_version)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug,drive_file_id) DO UPDATE SET
                 doc_type=excluded.doc_type, data=excluded.data, model=excluded.model,
                 created_at=excluded.created_at, document_hash=excluded.document_hash,
                 extractor_version=excluded.extractor_version
                 WHERE extracted.document_hash IS NOT excluded.document_hash
                    OR extracted.doc_type IS NOT excluded.doc_type
                    OR extracted.model='source_rules'""",
             (slug, fid, role, saved["data_json"], saved["model"], saved["created_at"],
              digest, saved["extractor_version"]))
