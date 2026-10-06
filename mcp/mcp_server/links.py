# -*- coding: utf-8 -*-
"""
MCP Catalog — signed public links for documents.

Documents are served from nginx at PUBLIC_BASE_URL. Links are signed and
expire after LINK_TTL_SECONDS so they can't be scraped or shared freely.

The signature uses nginx's `secure_link` MD5 scheme so nginx can validate it
natively with zero app involvement at request time:

    md5_base64( secret + uri + expires )

nginx config:
    location /mcp/ {
        alias /MCP/storage/;
        secure_link $arg_md5,$arg_exp;
        secure_link_md5 "$secret$uri$secure_link_expires";
        if ($secure_link = "") { return 403; }
        if ($secure_link = "0") { return 410; }
    }

If PUBLIC_BASE_URL is empty, the local file path is returned instead
(useful for local testing).
"""
import base64
import hashlib
import hmac
import time
from pathlib import Path

from . import config


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_link(uri: str, expires: int) -> str:
    """nginx secure_link MD5 signature over 'secret + uri + expires'."""
    msg = f"{config.LINK_SECRET}{uri}{expires}".encode()
    return _b64url(hashlib.md5(msg).digest())


def make_document_url(local_path: str | Path, lead_id: int | None = None) -> str:
    """Build a signed, expiring public URL for a stored document.

    Returns the local path string when PUBLIC_BASE_URL is not configured.
    """
    local_path = str(local_path)
    if not config.PUBLIC_BASE_URL:
        return local_path

    # Relative path under the storage root, e.g. "aak/docs/brochure/xxx.pdf".
    rel = local_path
    try:
        rel = str(Path(local_path).resolve().relative_to(config.STORAGE_DIR.resolve()))
    except ValueError:
        pass  # not under storage — use as-is

    expires = int(time.time()) + config.LINK_TTL_SECONDS
    # nginx's $uri inside the /mcp/ location includes the /mcp/ prefix, so the
    # signed URI must match that exactly: "/mcp/aak/docs/brochure/xxx.pdf".
    signed_uri = f"/mcp/{rel}"
    sig = sign_link(signed_uri, expires)
    base = config.PUBLIC_BASE_URL.rstrip("/")
    url = f"{base}/{rel}?md5={sig}&exp={expires}"
    if lead_id:
        url += f"&lead_id={lead_id}"
    return url


def verify_link(rel_path: str, expires: int, sig: str) -> bool:
    """Validate a signed link (mirrors nginx secure_link logic)."""
    if int(expires) < time.time():
        return False
    expected = sign_link(rel_path, int(expires))
    return hmac.compare_digest(expected, sig)