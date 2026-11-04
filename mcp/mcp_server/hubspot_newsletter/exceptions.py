"""Typed errors for the HubSpot newsletter integration.

Every error carries the context an operator needs to recover by hand: which
email, which module, and whether a draft already exists in the portal.
"""

from __future__ import annotations


class HubSpotNewsletterError(Exception):
    """Base class. ``retryable`` tells the caller whether a retry can help."""

    retryable = False

    def __init__(self, message: str, *, email_id: str | None = None,
                 module: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.email_id = email_id
        self.module = module
        self.status_code = status_code

    def context(self) -> dict:
        return {
            "error": type(self).__name__,
            "message": str(self),
            "email_id": self.email_id,
            "module": self.module,
            "status_code": self.status_code,
            "retryable": self.retryable,
        }


class HubSpotAuthenticationError(HubSpotNewsletterError):
    """401/403 from HubSpot: bad or under-scoped token. Never retryable."""


class HubSpotRateLimitError(HubSpotNewsletterError):
    """429 from HubSpot. ``retry_after`` is the server-supplied delay."""

    retryable = True

    def __init__(self, message: str, *, retry_after: float | None = None, **kw):
        super().__init__(message, **kw)
        self.retry_after = retry_after


class HubSpotAPIError(HubSpotNewsletterError):
    """Any other HubSpot response we cannot interpret."""

    def __init__(self, message: str, *, retryable: bool = False, **kw):
        super().__init__(message, **kw)
        self.retryable = retryable


class HubSpotTemplateMismatchError(HubSpotNewsletterError):
    """The cloned email does not have the module structure the mapping expects."""


class HubSpotModuleNotFoundError(HubSpotNewsletterError):
    """A mapped widget name is absent from the cloned email."""


class HubSpotModuleTypeError(HubSpotNewsletterError):
    """A mapped widget exists but is not the module type the mapping declares."""


class HubSpotDraftVerificationError(HubSpotNewsletterError):
    """The draft saved but does not read back as expected."""


class NewsletterValidationError(HubSpotNewsletterError):
    """The normalized newsletter input is unusable. Never retryable."""


class NewsletterCopyError(HubSpotNewsletterError):
    """The copy model failed or returned something unusable. Never retryable here."""


class NewsletterDraftExistsError(HubSpotNewsletterError):
    """A draft for this newsletter_id already exists and must not be overwritten."""

    def __init__(self, message: str, *, newsletter_id: str, email_id: str, **kw):
        super().__init__(message, email_id=email_id, **kw)
        self.newsletter_id = newsletter_id
