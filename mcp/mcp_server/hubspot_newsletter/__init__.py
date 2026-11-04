"""HubSpot newsletter draft creation for the Susi MacDonald Wix pipeline.

Reads listings and articles that the existing MCP/Wix pipeline already
publishes, asks the configured text model for newsletter copy in Susi's
editorial voice, and writes the result into a clone of the master HubSpot
marketing email.

This package never sends, schedules, or publishes an email, and never writes to
the master template.
"""

from .exceptions import (
    HubSpotAPIError,
    HubSpotAuthenticationError,
    HubSpotDraftVerificationError,
    HubSpotModuleNotFoundError,
    HubSpotModuleTypeError,
    HubSpotNewsletterError,
    HubSpotRateLimitError,
    HubSpotTemplateMismatchError,
    NewsletterValidationError,
)

__all__ = [
    "HubSpotAPIError",
    "HubSpotAuthenticationError",
    "HubSpotDraftVerificationError",
    "HubSpotModuleNotFoundError",
    "HubSpotModuleTypeError",
    "HubSpotNewsletterError",
    "HubSpotRateLimitError",
    "HubSpotTemplateMismatchError",
    "NewsletterValidationError",
]
