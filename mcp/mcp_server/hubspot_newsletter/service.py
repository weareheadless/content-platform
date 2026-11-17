"""Draft creation orchestration.

Order of operations, deliberately:

1. validate the newsletter and its slot capacity (no API calls yet)
2. claim the newsletter_id, then reconcile any draft a previous run left behind
3. clone the master (never retried blind)
4. record the clone's ID immediately
5. read the clone, check every mapped module, populate a deep copy
6. update name, subject, and content in one call
7. read back and verify, then record VERIFIED and the content that was used

Nothing in this module can send, schedule, or publish an email, and the master
template is only ever read.
"""

from __future__ import annotations

import copy
import logging
from datetime import date
from typing import Any

from . import renderer, select, store
from .client import HubSpotClient
from .config import Settings, load_mapping
from .exceptions import (
    HubSpotDraftVerificationError,
    NewsletterValidationError,
)
from .mapping import ModuleMapper
from .models import DraftResult, Newsletter
from .voice import CopyWriter

log = logging.getLogger(__name__)


# ── composition ────────────────────────────────────────────────────────────

def compose_newsletter(*, settings: Settings | None = None, db_path=None,
                       issue_date: date | None = None,
                       writer: CopyWriter | None = None,
                       session=None,
                       option_label: str | None = None) -> tuple[Newsletter, list[str]]:
    """Build a newsletter from what the pipeline already published."""
    settings = settings or Settings.from_env()
    from . import editorial
    warnings: list[str] = []

    used_listings = store.recently_used(
        "listing", window_issues=settings.reuse_window_issues, db_path=db_path)
    used_articles = store.recently_used(
        "article", window_issues=settings.reuse_window_issues, db_path=db_path)

    listing_pool = select.listing_candidates(limit=max(40, settings.listing_slots * 8),
                                             db_path=db_path)
    listing_pool = [i for i in listing_pool if i.id not in used_listings]

    article_pool = select.article_candidates(limit=max(9, settings.article_slots * 4),
                                             session=session)
    article_pool = [i for i in article_pool if i.id not in used_articles]

    when = issue_date or date.today()
    label = when.strftime("%B %Y")
    writer = writer or CopyWriter(settings)
    edition = editorial.compose(writer, listing_pool, article_pool,
                                editorial.research_context())
    copy_block = edition.copy

    # The model's notes replace the raw excerpt/description: it read the whole
    # article and the listing's facts, so its summary is the accurate one.
    # The letter carries the argument, so a referenced article keeps its own
    # published standfirst rather than a rewritten one.
    articles = list(edition.articles)
    listings = [item.model_copy(update={"description": edition.listing_notes.get(
        item.id, item.description)}) for item in edition.listings]

    # Each option is its own newsletter_id: a different theme, its own draft, its
    # own idempotency record, so neither can overwrite the other.
    suffix = f"-{option_label.lower()}" if option_label else ""
    title = f"Newsletter — {when.strftime('%B %-d, %Y')}"
    if option_label:
        title = f"{title} · Option {option_label}"
    newsletter = Newsletter(
        newsletter_id=f"newsletter-{when.isoformat()}{suffix}",
        name=title,
        subject=copy_block["subject"],
        preview_text=copy_block["preview_text"],
        headline=copy_block["headline"],
        intro=copy_block["intro"],
        body=copy_block.get("body", ""),
        cta_line=copy_block.get("cta_line", ""),
        listings=listings,
        articles=articles,
    )
    newsletter.check_capacity(listing_slots=settings.listing_slots,
                              article_slots=settings.article_slots)
    return newsletter, warnings


# ── draft creation ─────────────────────────────────────────────────────────

def reconcile_unsent(settings: Settings, client: HubSpotClient, *,
                     db_path=None, grace_days: float | None = None) -> list[dict]:
    """Return the picks of options nobody sent, and archive those drafts.

    A sent newsletter is PUBLISHED in HubSpot; an option still sitting in DRAFT
    after the grace period was passed over. Its listings and articles go back
    into the pool so a later issue can use them, and the draft is archived so it
    does not clutter the portal.
    """
    grace = settings.discard_grace_days if grace_days is None else grace_days
    released: list[dict] = []
    for row in store.unsent_issues(older_than_days=grace, db_path=db_path):
        email_id = str(row["hubspot_email_id"])
        try:
            email = client.get_email(email_id)
        except Exception as exc:  # noqa: BLE001 - a missing draft is already gone
            log.warning("could not read draft %s: %s", email_id, exc)
            store.update(row["newsletter_id"], status=store.STATUS_DISCARDED,
                         db_path=db_path)
            store.release_usage(row["newsletter_id"], db_path=db_path)
            continue
        if email.get("isPublished") or email.get("state") != "DRAFT":
            continue  # it was sent, or already archived by hand: picks stay used
        freed = store.release_usage(row["newsletter_id"], db_path=db_path)
        store.update(row["newsletter_id"], status=store.STATUS_DISCARDED, db_path=db_path)
        try:
            client.archive_email(email_id)
        except Exception as exc:  # noqa: BLE001 - the picks are already released
            log.warning("could not archive %s: %s", email_id, exc)
        log.info("discarded unsent option %s, released %d picks",
                 row["newsletter_id"], freed)
        released.append({"newsletter_id": row["newsletter_id"],
                         "hubspot_email_id": email_id, "released": freed})
    return released


def create_options(count: int = 2, *, settings: Settings | None = None,
                   client: HubSpotClient | None = None, db_path=None,
                   issue_date: date | None = None) -> list[DraftResult]:
    """Compose and create several independent drafts for the same issue.

    Each option is written from scratch — different theme, different picks — so
    a human can read two letters and send the better one.
    """
    settings = settings or Settings.from_env()
    client = client or HubSpotClient(settings)
    labels = "ABCDEFGH"
    results: list[DraftResult] = []
    for index in range(max(1, count)):
        label = labels[index] if count > 1 else None
        newsletter, warnings = compose_newsletter(
            settings=settings, db_path=db_path, issue_date=issue_date,
            option_label=label)
        result = create_draft(newsletter=newsletter, settings=settings,
                              client=client, db_path=db_path)
        if warnings:
            result.warnings.extend(warnings)
        results.append(result)
    # Only reconcile once every option exists. Archiving passed-over drafts
    # frees their picks, but doing it first meant a compose failure destroyed
    # the options an operator might still have wanted to send and left
    # nothing behind.
    reconcile_unsent(settings, client, db_path=db_path)
    return results


def create_draft(*, newsletter: Newsletter | None = None, settings: Settings | None = None,
                 client: HubSpotClient | None = None, db_path=None,
                 force: bool = False) -> DraftResult:
    settings = settings or Settings.from_env()
    client = client or HubSpotClient(settings)
    warnings: list[str] = []

    if newsletter is None:
        newsletter, compose_warnings = compose_newsletter(settings=settings, db_path=db_path)
        warnings += compose_warnings

    newsletter.check_capacity(listing_slots=settings.listing_slots,
                              article_slots=settings.article_slots)
    mapping = load_mapping(settings)
    mapper = ModuleMapper(mapping)
    master_id = settings.require_master()
    content_hash = newsletter.content_hash

    email_id, created, populate = _acquire_draft(
        client, settings, newsletter, content_hash, master_id,
        db_path=db_path, force=force, warnings=warnings)

    if not populate:
        editor_url = _editor_url(settings, email_id)
        return DraftResult(
            newsletter_id=newsletter.newsletter_id,
            hubspot_email_id=email_id,
            status="DRAFT",
            verification_passed=True,
            created=False,
            editor_url=editor_url,
            warnings=warnings,
        )

    try:
        return _populate_and_verify(
            client, settings, newsletter, mapping, mapper, email_id,
            created=created, warnings=warnings, db_path=db_path)
    except Exception as exc:
        store.update(newsletter.newsletter_id, status=store.STATUS_FAILED,
                     error=f"{type(exc).__name__}: {exc}", db_path=db_path)
        log.error("newsletter %s failed with draft %s preserved: %s",
                  newsletter.newsletter_id, email_id, exc)
        raise


def _acquire_draft(client: HubSpotClient, settings: Settings, newsletter: Newsletter,
                   content_hash: str, master_id: str, *, db_path, force: bool,
                   warnings: list[str]) -> tuple[str, bool, bool]:
    """Return (email_id, created, populate).

    ``populate`` is False when the issue already has a verified draft that must
    be left alone. A previous run's draft is adopted rather than duplicated.
    """
    row = store.get_draft(newsletter.newsletter_id, db_path=db_path)

    if row is None:
        if not store.claim(newsletter.newsletter_id, master_email_id=master_id,
                           content_hash=content_hash, db_path=db_path):
            row = store.get_draft(newsletter.newsletter_id, db_path=db_path)
            if row is None:
                raise NewsletterValidationError(
                    f"could not claim {newsletter.newsletter_id}; another run owns it")
        else:
            row = None

    if row is not None:
        if row["status"] == store.STATUS_VERIFIED:
            email_id = str(row["hubspot_email_id"])
            if row["content_hash"] != content_hash:
                warnings.append(
                    "a verified draft already exists for this issue with different content; "
                    "left untouched")
            if not force:
                log.info("draft %s already verified for %s", email_id, newsletter.newsletter_id)
                return email_id, False, False
            warnings.append(f"explicit force: repopulating existing draft {email_id}")
            store.update(newsletter.newsletter_id, bump_attempts=True, db_path=db_path)
            return email_id, False, True
        if row["hubspot_email_id"]:
            store.update(newsletter.newsletter_id, bump_attempts=True, db_path=db_path)
            warnings.append(f"resumed existing draft {row['hubspot_email_id']}")
            return str(row["hubspot_email_id"]), False, True
        # A previous run died before recording the clone. Look for it by name
        # before creating a second draft.
        existing = client.find_drafts_by_name(newsletter.name)
        if existing:
            email_id = str(existing[0]["id"])
            store.update(newsletter.newsletter_id, email_id=email_id,
                         status=store.STATUS_CLONED, bump_attempts=True, db_path=db_path)
            warnings.append(f"adopted unreconciled draft {email_id} found by name")
            return email_id, False, True

    store.update(newsletter.newsletter_id, status=store.STATUS_CLONING, db_path=db_path)
    clone = client.clone_email(master_id, newsletter.name)
    email_id = str(clone["id"])
    # Record before anything else can fail.
    store.update(newsletter.newsletter_id, email_id=email_id,
                 status=store.STATUS_CLONED, db_path=db_path)
    log.info("cloned master %s into draft %s", master_id, email_id)
    return email_id, True, True


def _populate_and_verify(client: HubSpotClient, settings: Settings, newsletter: Newsletter,
                         mapping: dict, mapper: ModuleMapper, email_id: str, *,
                         created: bool, warnings: list[str], db_path) -> DraftResult:
    clone = client.get_email(email_id)
    if clone.get("state") != "DRAFT" or clone.get("isPublished"):
        raise NewsletterDraftVerificationError(
            f"clone {email_id} is not an unpublished draft (state={clone.get('state')})",
            email_id=email_id)
    content = clone.get("content") or {}
    mapper.validate(content.get("widgets") or {})

    before = copy.deepcopy(content)
    populated = mapper.populate(
        content, newsletter,
        listing_slots=settings.listing_slots, article_slots=settings.article_slots)

    store.update(newsletter.newsletter_id, status=store.STATUS_POPULATING, db_path=db_path)
    client.update_email(email_id, {
        "name": newsletter.name,
        "subject": newsletter.subject,
        "content": populated,
    })

    problems = _verify(client.get_email(email_id), newsletter, mapping,
                       before=before, after=populated)
    if problems:
        raise HubSpotDraftVerificationError(
            f"draft {email_id} did not verify: " + "; ".join(problems[:6]),
            email_id=email_id)

    store.update(newsletter.newsletter_id, status=store.STATUS_VERIFIED,
                 error="", db_path=db_path)
    store.record_usage(newsletter.newsletter_id, "listing",
                       [i.id for i in newsletter.listings], db_path=db_path)
    store.record_usage(newsletter.newsletter_id, "article",
                       [i.id for i in newsletter.articles], db_path=db_path)

    editor_url = _editor_url(settings, email_id)

    return DraftResult(
        newsletter_id=newsletter.newsletter_id,
        hubspot_email_id=email_id,
        status="DRAFT",
        verification_passed=True,
        created=created,
        editor_url=editor_url,
        warnings=warnings,
    )


# ── verification ───────────────────────────────────────────────────────────

def _editor_url(settings: Settings, email_id: str) -> str | None:
    if not settings.portal_id:
        return None
    return f"https://app.hubspot.com/email/{settings.portal_id}/edit/{email_id}/content"


def _verify(saved: dict, newsletter: Newsletter, mapping: dict, *,
            before: dict, after: dict) -> list[str]:
    problems: list[str] = []
    if saved.get("state") != "DRAFT" or saved.get("isPublished"):
        problems.append(f"email is not an unpublished draft (state={saved.get('state')})")
    if (saved.get("name") or "") != newsletter.name:
        problems.append("internal name did not save")
    if (saved.get("subject") or "") != newsletter.subject:
        problems.append("subject did not save")

    saved_content = saved.get("content") or {}
    saved_widgets = saved_content.get("widgets") or {}
    expected_widgets = after.get("widgets") or {}

    missing = sorted(set(expected_widgets) - set(saved_widgets))
    if missing:
        problems.append(f"widgets missing after save: {missing}")

    for name, widget in expected_widgets.items():
        got = saved_widgets.get(name)
        if got is None:
            continue
        expected_body = widget.get("body") or {}
        got_body = got.get("body") or {}
        path = expected_body.get("path")
        if path == "@hubspot/rich_text" and got_body.get("html") != expected_body.get("html"):
            problems.append(f"{name}: rich text did not save")
        elif path == "@hubspot/image_email":
            if (got_body.get("img") or {}).get("src") != (expected_body.get("img") or {}).get("src"):
                problems.append(f"{name}: image src did not save")
        elif path == "@hubspot/button_email":
            if got_body.get("destination") != expected_body.get("destination"):
                problems.append(f"{name}: button destination did not save")
            if got_body.get("text") != expected_body.get("text"):
                problems.append(f"{name}: button label did not save")

    # Untouched widgets (logo, footer, dividers) must be byte-identical.
    touched = set()
    for group in ("listings", "articles"):
        for slot in mapping["slots"].get(group) or []:
            touched.update(entry["module"] for entry in slot.values())
    for label, entry in mapping["slots"].items():
        if label in ("listings", "articles"):
            continue
        if isinstance(entry, dict) and entry.get("module"):
            touched.add(entry["module"])

    before_widgets = before.get("widgets") or {}
    for name, widget in before_widgets.items():
        if name in touched:
            continue
        if saved_widgets.get(name) != widget:
            problems.append(f"unrelated widget {name} changed")

    saved_sections = ((saved_content.get("flexAreas") or {}).get("main") or {}).get("sections") or []
    expected_sections = ((after.get("flexAreas") or {}).get("main") or {}).get("sections") or []
    if len(saved_sections) != len(expected_sections):
        problems.append("layout section count changed")
    # HubSpot normalises some content keys on save, so compare the design
    # values that matter rather than the whole blob.
    saved_style = saved_content.get("styleSettings") or {}
    expected_style = after.get("styleSettings") or {}
    for key in ("backgroundColor", "bodyColor", "primaryFont", "primaryFontColor"):
        if expected_style.get(key) is not None and saved_style.get(key) != expected_style.get(key):
            problems.append(f"style setting {key} changed")
    if expected_style and not saved_style:
        problems.append("style settings were dropped")
    if (after.get("templatePath") and
            saved_content.get("templatePath") != after.get("templatePath")):
        problems.append("template path changed")
    return problems


def preview_summary(newsletter: Newsletter) -> dict[str, Any]:
    """A compact, log-safe description of what would be written."""
    return {
        "newsletter_id": newsletter.newsletter_id,
        "name": newsletter.name,
        "subject": newsletter.subject,
        "preview_text": newsletter.preview_text,
        "headline": newsletter.headline,
        "intro": newsletter.intro,
        "body": newsletter.body,
        "listings": [{"id": i.id, "title": i.title, "url": i.url} for i in newsletter.listings],
        "articles": [{"id": i.id, "title": i.title, "url": i.url} for i in newsletter.articles],
    }


def html_preview(newsletter: Newsletter) -> str:
    """Render the fragments the pipeline would write, for a quick eyeball check."""
    parts = [renderer.render_headline(newsletter.headline),
             renderer.render_intro(newsletter.intro)]
    parts += [renderer.render_listing(i) for i in newsletter.listings]
    parts.append(renderer.render_articles_heading())
    parts += [renderer.render_article(i) for i in newsletter.articles]
    return "\n".join(p for p in parts if p)
