"""Minimal, retry-safe client for the HubSpot Marketing Emails API.

Only the operations the newsletter pipeline needs are implemented: read, clone,
update, and archive. There is deliberately no send, publish, or schedule call
anywhere in this module, and no generic escape hatch that could reach one.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from .config import Settings
from .exceptions import (
    HubSpotAPIError,
    HubSpotAuthenticationError,
    HubSpotNewsletterError,
    HubSpotRateLimitError,
)

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class HubSpotClient:
    """Thin wrapper over ``/marketing/emails/{version}``."""

    def __init__(self, settings: Settings, *, session: requests.Session | None = None,
                 sleep=time.sleep):
        self.settings = settings
        self.base_url = settings.api_base_url
        self._session = session or requests.Session()
        self._sleep = sleep

    # -- transport ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.require_token()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, *, json_body: dict | None = None,
                 params: dict | None = None, retry: bool = True,
                 email_id: str | None = None) -> Any:
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._session.request(
                    method, url, headers=self._headers(), json=json_body,
                    params=params, timeout=self.settings.timeout,
                )
            except requests.RequestException as exc:
                # A network failure on a non-idempotent call (clone) is
                # ambiguous: the portal may already hold a draft. Surface it
                # rather than retrying blind.
                if not retry or method != "GET":
                    raise HubSpotAPIError(
                        f"{method} {path} failed in transit: {exc}",
                        retryable=False, email_id=email_id,
                    ) from exc
                if attempt > self.settings.max_retries:
                    raise HubSpotAPIError(
                        f"{method} {path} failed in transit after {attempt} attempts: {exc}",
                        retryable=True, email_id=email_id,
                    ) from exc
                self._sleep(self._backoff(attempt))
                continue

            if response.status_code < 400:
                if response.status_code == 204 or not response.content:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return response.text

            error = self._classify(method, path, response, email_id=email_id)
            if not error.retryable or not retry or attempt > self.settings.max_retries:
                raise error
            delay = getattr(error, "retry_after", None) or self._backoff(attempt)
            log.warning("HubSpot %s %s -> %s, retrying in %.1fs",
                        method, path, response.status_code, delay)
            self._sleep(delay)

    def _classify(self, method: str, path: str, response: requests.Response,
                  *, email_id: str | None) -> HubSpotNewsletterError:
        code = response.status_code
        detail = _error_detail(response)
        message = f"HubSpot {method} {path} returned {code}: {detail}"
        if code in (401, 403):
            return HubSpotAuthenticationError(message, email_id=email_id, status_code=code)
        if code == 429:
            return HubSpotRateLimitError(
                message, retry_after=_retry_after(response), email_id=email_id, status_code=code,
            )
        return HubSpotAPIError(message, retryable=code in RETRYABLE_STATUS,
                               email_id=email_id, status_code=code)

    def _backoff(self, attempt: int) -> float:
        return min(self.settings.backoff_cap,
                   self.settings.backoff_base ** attempt)

    # -- operations --------------------------------------------------------
    def list_emails(self, *, limit: int = 50, state: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if state:
            params["state"] = state
        data = self._request("GET", "", params=params) or {}
        return data.get("results") or []

    def get_email(self, email_id: str) -> dict:
        return self._request("GET", f"/{email_id}", email_id=email_id)

    def clone_email(self, source_email_id: str, clone_name: str) -> dict:
        """Clone one email into a new DRAFT.

        Never retried: a retry after an ambiguous failure would create a second
        draft. Callers must reconcile by listing drafts instead.
        """
        return self._request(
            "POST", "/clone",
            json_body={"id": source_email_id, "cloneName": clone_name},
            retry=False, email_id=source_email_id,
        )

    def update_email(self, email_id: str, payload: dict) -> dict:
        return self._request("PATCH", f"/{email_id}", json_body=payload, email_id=email_id)

    def archive_email(self, email_id: str) -> None:
        self._request("DELETE", f"/{email_id}", email_id=email_id)

    def find_drafts_by_name(self, name: str) -> list[dict]:
        """Used to reconcile a clone whose response was lost."""
        return [e for e in self.list_emails(limit=100, state="DRAFT")
                if (e.get("name") or "").strip() == name.strip()]


def _retry_after(response: requests.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _error_detail(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return (response.text or "")[:300]
    if isinstance(body, dict):
        parts = [str(body.get(k)) for k in ("message", "error", "category") if body.get(k)]
        if body.get("errors"):
            parts.append(str(body["errors"])[:300])
        return "; ".join(parts)[:400] or str(body)[:300]
    return str(body)[:300]
