"""Normalized newsletter input and output models.

The pipeline hands this package a :class:`Newsletter`; everything downstream
(renderer, mapper, service) reads only these models. Validation happens once,
before any HubSpot call, so a bad input never leaves a half-populated draft.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from .exceptions import NewsletterValidationError

ALLOWED_IMAGE_SCHEMES = {"https"}


def _require_https(value: str, label: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ValueError(f"{label} is empty")
    parsed = urlparse(value)
    if parsed.scheme not in ALLOWED_IMAGE_SCHEMES or not parsed.netloc:
        raise ValueError(f"{label} must be an absolute https URL, got {value!r}")
    return value


class ListingItem(BaseModel):
    id: str
    title: str
    description: str = ""
    price: str = ""
    location: str = ""
    property_type: str = ""
    units: str = ""
    image_url: str
    image_alt: str = ""
    url: str

    @field_validator("image_url")
    @classmethod
    def _image_url(cls, v: str) -> str:
        return _require_https(v, "listing image_url")

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _require_https(v, "listing url")

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("listing title is empty")
        return v

    @field_validator("image_alt")
    @classmethod
    def _alt(cls, v: str) -> str:
        return (v or "").strip()


class ArticleItem(BaseModel):
    id: str
    title: str
    summary: str = ""
    image_url: str
    image_alt: str = ""
    url: str

    @field_validator("image_url")
    @classmethod
    def _image_url(cls, v: str) -> str:
        return _require_https(v, "article image_url")

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _require_https(v, "article url")

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("article title is empty")
        return v


class ResearchSource(BaseModel):
    title: str
    publisher: str
    published_at: str
    url: str

    @field_validator('url')
    @classmethod
    def _url(cls, value):
        return _require_https(value, 'research source URL')


class Newsletter(BaseModel):
    newsletter_id: str
    name: str
    subject: str
    preview_text: str = ""
    headline: str = ""
    intro: str = ""
    body: str = ""
    cta_line: str = ""
    listings: list[ListingItem] = Field(default_factory=list)
    articles: list[ArticleItem] = Field(default_factory=list)

    @field_validator("newsletter_id", "subject")
    @classmethod
    def _required(cls, v: str, info) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError(f"{info.field_name} is required")
        return v

    @model_validator(mode="after")
    def _no_duplicates(self) -> "Newsletter":
        listing_ids = [item.id for item in self.listings]
        article_ids = [item.id for item in self.articles]
        if len(set(listing_ids)) != len(listing_ids):
            raise ValueError("duplicate listing ids in one newsletter")
        if len(set(article_ids)) != len(article_ids):
            raise ValueError("duplicate article ids in one newsletter")
        return self

    def check_capacity(self, *, listing_slots: int, article_slots: int) -> None:
        if len(self.listings) > listing_slots:
            raise NewsletterValidationError(
                f"{len(self.listings)} listings but the template has {listing_slots} slots")
        if len(self.articles) > article_slots:
            raise NewsletterValidationError(
                f"{len(self.articles)} articles but the template has {article_slots} slots")
        if not self.listings and not self.articles:
            raise NewsletterValidationError("newsletter has no listings and no articles")

    @property
    def content_hash(self) -> str:
        """Stable fingerprint of everything that lands in the email."""
        import hashlib
        import json
        payload = self.model_dump(exclude={"name"})
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


class DraftResult(BaseModel):
    newsletter_id: str
    hubspot_email_id: str
    status: str
    verification_passed: bool
    created: bool
    editor_url: str | None = None
    warnings: list[str] = Field(default_factory=list)

    def as_dict(self) -> dict:
        return self.model_dump()


def default_newsletter_id(when: date | None = None) -> str:
    when = when or date.today()
    return f"newsletter-{when.isoformat()}"
