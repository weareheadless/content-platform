"""Where generated site content goes when the Webflow CMS mirror is retired.

The Casamigo pages read their live data from ``static.casamigo.net``. The
Webflow collections were only a rendering input for the retired Webflow site,
so once that mirror is switched off the same generated content is written to
the site's own data host instead of being dropped or failing the job.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DATA_ROOT = Path(os.getenv("CASAMIGO_DATA_ROOT", "/var/www/reai_assets/casamigo"))
LOCALE = re.compile(r"[a-z]{2}")


def webflow_configured() -> bool:
    """The Webflow mirror stays active until it is explicitly retired."""
    return bool(os.getenv("WEBFLOW_API_KEY")) and os.getenv("PUBLISH_TARGET", "webflow") != "site"


def _checked_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError("dataset name must contain lowercase letters, digits and hyphens")
    return name


@contextmanager
def _dataset_lock(name: str):
    """Serialize read-modify-write so two locales cannot drop each other."""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    with open(DATA_ROOT / f".{name}.lock", "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_dataset(name: str) -> dict | None:
    """Return the published dataset body, or ``None`` when it is absent."""
    path = DATA_ROOT / f"{_checked_name(name)}.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise RuntimeError(f"published dataset {name} is unreadable: {error}") from error
    return body.get("data") if isinstance(body, dict) else None


def write_dataset(name: str, payload) -> Path:
    """Atomically replace a complete dataset; never expose partial JSON."""
    name = _checked_name(name)
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    path = DATA_ROOT / f"{name}.json"
    body = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "reaiupdate",
        "data": payload,
    }
    content = json.dumps(body, ensure_ascii=False, indent=1) + "\n"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_ROOT,
                                         prefix=f".{name}-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            # The existing static host must be able to read the replacement.
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def write_localized_dataset(name: str, locale: str, payload) -> Path:
    """Merge one locale fragment into a dataset without dropping the other locale.

    The generators run once per locale. Writing ``<name>.json`` directly from
    each pass would leave only whichever locale finished last, so the two
    fragments are merged under an exclusive lock and the whole file is replaced
    atomically.
    """
    if not LOCALE.fullmatch(locale):
        raise ValueError("locale must be a two-letter code")
    with _dataset_lock(name):
        current = read_dataset(name) or {}
        if not isinstance(current, dict):
            raise RuntimeError(f"published dataset {name} is not a locale map")
        merged = {**current, locale: payload}
        return write_dataset(name, merged)

