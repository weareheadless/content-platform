"""Configuration for the HubSpot newsletter integration.

Importing this module pulls in :mod:`mcp_server.config`, which loads the shared
``.env`` files. Nothing here is hardcoded except the API base URL and the
non-secret defaults; the token is read from the environment only.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .. import config as mcp_config

MCP_ROOT = mcp_config.MCP_ROOT

# The versioned Marketing Emails API path. Verified live on portal 21881116:
# 2026-09 and 2026-03 both resolve; 2025-09 404s.
DEFAULT_API_BASE_URL = "https://api.hubapi.com/marketing/emails/2026-09"

# Module path each mapping entry must declare, keyed by slot kind. The mapper
# refuses to write a widget whose real ``body.path`` differs from this.
EXPECTED_MODULE_PATHS = {
    "rich_text": "@hubspot/rich_text",
    "image": "@hubspot/image_email",
    "button": "@hubspot/button_email",
    "divider": "@hubspot/email_divider",
}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    access_token: str
    master_email_id: str
    api_base_url: str = DEFAULT_API_BASE_URL
    portal_id: str = ""
    mapping_file: Path = field(default_factory=lambda: Path(__file__).with_name("mapping_default.json"))
    database_path: Path = field(default_factory=lambda: mcp_config.CATALOG_DB)
    timeout: float = 30.0
    max_retries: int = 4
    backoff_base: float = 1.5
    backoff_cap: float = 20.0
    listing_slots: int = 4
    article_slots: int = 3
    # How many past issues a listing or article stays out of the newsletter.
    reuse_window_issues: int = 0
    # Days before an unsent draft is treated as passed over and its picks freed.
    discard_grace_days: float = 3.0
    text_provider: str = ""
    text_model: str = ""
    # Copy model for newsletter subject/headline/intro. Kept separate from the
    # extraction model so changing one never silently changes the other.
    copy_provider: str = "openrouter"
    # GLM-5.3-flash began mandating reasoning, which consumed the whole
    # completion budget and returned empty copy; the lite Gemini checkpoint
    # answers the same brief directly.
    copy_model: str = "google/gemini-3.1-flash-lite"

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.getenv("MCP_TEXT_PROVIDER", mcp_config.TEXT_PROVIDER)
        model = os.getenv("MCP_LLM_TEXT_MODEL", mcp_config.LLM_TEXT_MODEL)
        return cls(
            access_token=os.getenv("HUBSPOT_ACCESS_TOKEN", "").strip(),
            master_email_id=os.getenv("HUBSPOT_MASTER_EMAIL_ID", "").strip(),
            api_base_url=os.getenv("HUBSPOT_API_BASE_URL", DEFAULT_API_BASE_URL).rstrip("/"),
            portal_id=os.getenv("HUBSPOT_PORTAL_ID", "").strip(),
            mapping_file=Path(os.getenv(
                "HUBSPOT_MODULE_MAPPING_FILE",
                str(Path(__file__).with_name("mapping_default.json")),
            )),
            timeout=float(os.getenv("HUBSPOT_TIMEOUT_SECONDS", "30")),
            max_retries=_int("HUBSPOT_MAX_RETRIES", 4),
            listing_slots=_int("HUBSPOT_NEWSLETTER_LISTING_SLOTS", 4),
            article_slots=_int("HUBSPOT_NEWSLETTER_ARTICLE_SLOTS", 3),
            reuse_window_issues=_int("HUBSPOT_NEWSLETTER_REUSE_WINDOW", 0),
            discard_grace_days=float(os.getenv("HUBSPOT_NEWSLETTER_DISCARD_GRACE_DAYS", "3")),
            text_provider=provider,
            text_model=model,
            copy_provider=os.getenv("HUBSPOT_NEWSLETTER_COPY_PROVIDER", "openrouter"),
            copy_model=os.getenv("HUBSPOT_NEWSLETTER_COPY_MODEL", "google/gemini-3.1-flash-lite"),
        )

    def copy_credentials(self) -> tuple[str, str, str]:
        """(api_key, base_url, model) for the newsletter copy model."""
        if self.copy_provider == "entrim":
            key, base = mcp_config.ENTRIM_API_KEY, mcp_config.ENTRIM_BASE_URL
        else:
            key, base = mcp_config.OPENROUTER_API_KEY, mcp_config.OPENROUTER_BASE_URL
        if not key:
            raise RuntimeError(
                f"No API key for copy provider {self.copy_provider!r}; "
                "set OPENROUTER_API_KEY or ENTRIM_API_KEY in .env"
            )
        return key, base, self.copy_model

    def require_token(self) -> str:
        if not self.access_token:
            raise RuntimeError(
                "HUBSPOT_ACCESS_TOKEN is not set. Add it to /MCP/.env (never commit it)."
            )
        return self.access_token

    def require_master(self) -> str:
        if not self.master_email_id:
            raise RuntimeError(
                "HUBSPOT_MASTER_EMAIL_ID is not set. Build the master template with "
                "`python -m mcp_server.hubspot_newsletter.master` and set its ID."
            )
        return self.master_email_id


def load_mapping(settings: Settings) -> dict:
    path = Path(settings.mapping_file)
    if not path.exists():
        raise FileNotFoundError(
            f"Module mapping file not found: {path}. Run the inspector to generate one."
        )
    return json.loads(path.read_text())
