"""Where generated site content goes when the Webflow CMS mirror is retired.

The Casamigo pages read their live data from ``static.casamigo.net``. The
Webflow collections were only a rendering input for the retired Webflow site,
so once that mirror is switched off the same generated content is written to
the site's own data host instead of being dropped or failing the job.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

DATA_ROOT = Path(os.getenv("CASAMIGO_DATA_ROOT", "/var/www/reai_assets/casamigo"))


def webflow_configured() -> bool:
    """The Webflow mirror stays active until it is explicitly retired."""
    return bool(os.getenv("WEBFLOW_API_KEY")) and os.getenv("PUBLISH_TARGET", "webflow") != "site"


def write_dataset(name: str, payload) -> Path:
    """Write one dataset to the data host the site already reads."""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    path = DATA_ROOT / f"{name}.json"
    body = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "reaiupdate",
        "data": payload,
    }
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path
