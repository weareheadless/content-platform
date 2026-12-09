#!/usr/bin/env python3
"""Ask the editorial service for one city guide, per city.

The weekly guide job used to write its own copy: a model call per city, a
factual review, a repair, a Spanish translation and an EN↔ES parity review,
all inside the Wix writer. Stage P4 moves the authoring to the shared editorial
service, and the Wix adapter becomes a renderer and deliverer.

One city, in this order:

1. compose one ``manifest/1`` at the evidence provider, with
   ``purpose: "guide"``, the city as the scope and the languages the site
   publishes in;
2. request one ``guide`` generation and poll it to a terminal state;
3. with ``--spanish``, request one ``translation`` of that guide, naming the
   English artifact's content hash — a locale list is not a relationship;
4. read the posts and hand the documents, their statuses and the artifacts'
   sources to the adapter.

Nothing here writes to Wix. A held or ``needs_input`` artifact is returned as
held so the caller reports it and writes nothing; a generation the service
failed is returned as failed with its code, because a hold is an editorial
decision and a failure is not. A provider or service failure is raised as a
:class:`~run_editorial_generation.LaneError` with its code; it never falls back
to the in-repo writer, because two authors on one lane is two different guides.

The HTTP client is ``run_editorial_generation``: the same httpx transport, the
same stable error codes and no second implementation. Credentials are the
existing app-to-app ones (``EVIDENCE_PROVIDER_URL``/``EVIDENCE_PROVIDER_TOKEN``,
``EDITORIAL_URL``/``EDITORIAL_TOKEN``); tenant and project are request
parameters and nothing here reads them from a per-tenant mapping.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Mapping

from reaiupdate.scripts import run_editorial_generation as lane

MANIFEST_PURPOSE = "guide"
SPANISH_LOCALE = "es"
# The service's own terminal states that mean "the guide was written and is
# readable". `ready` is what a generation-only post ends at (it publishes
# nothing); `published` is accepted because a disposable run may ask it to.
DELIVERABLE_STATES = {"ready", "published"}
FAILED_STATES = {"failed", "cancelled"}
NEEDS_INPUT = "needs_input"
# Artifact states the destination accepts. `incomplete` is an artifact whose
# claims the verifier could not all assess, not an unfinished draft: the report
# carries that evidence, exactly as it did on the in-repo path.
DELIVERABLE_ARTIFACT_STATUSES = {"verified", "incomplete", "published"}
_ERROR_CODE = re.compile(r"^([a-z][a-z0-9_]{2,}):")
# Bounds used when the caller does not pass one. A guide is a single locale; the
# service's own per-locale deadline is 900s by default and a queue wait sits on
# top of it.
DEFAULT_POLL_SECONDS = 15.0


def city_slug(city: str) -> str:
    """A city's key for an idempotency key, never a path or a slug claim."""
    return re.sub(r"[^a-z0-9]+", "-", str(city or "").casefold()).strip("-")


def _topic(city: str) -> dict[str, str]:
    return {
        "question": f"What should a buyer know about the {city} market right now?",
        "primary_keyword": f"{city} real estate market",
    }


def compose_request(*, city: str, tenant: str, project: str, languages: list[str],
                    now: datetime) -> dict[str, Any]:
    """The provider's frozen ``manifest_request`` for one city guide.

    Reuses the weekly article lane's composer rather than deriving the request
    a second time: the shape is the provider's, and a guide differs only in its
    purpose, scope city and languages.
    """
    brief = {
        "tenant": tenant,
        "deliverable": MANIFEST_PURPOSE,
        "locales": list(languages),
        "topic": _topic(city),
        "metadata": {"lead_city": city},
    }
    return lane.manifest_request(brief, tenant=tenant, project=project, now=now)


def guide_brief(*, tenant: str, city: str, manifest_hash: str,
                idempotency_key: str) -> dict[str, Any]:
    """One generation request for the English guide.

    Delivery is requested from nobody: the adapter in this repository writes
    the item, so the brief is generation-only (``publish: false``) and the
    service's destination adapter is not the Wix site.
    """
    return {
        "tenant": tenant,
        "destination": {"adapter": "filesystem"},
        "mode": "brief",
        "deliverable": "guide",
        "locales": ["en"],
        "topic": _topic(city),
        "evidence": {"manifest_hash": manifest_hash, "min_sources": 1},
        "voice": "susi",
        "target": {"mode": "auto"},
        "policy": {
            "approval": "none",
            "publish": False,
            "on_unverified": "hold",
            "min_words": 350,
            "max_words": 1600,
            "fact_check_rounds": 2,
            "deadline_seconds": 900,
        },
        "idempotency_key": idempotency_key,
        "metadata": {"lead_city": city},
    }


def translation_brief(*, tenant: str, city: str, parent_hash: str,
                      idempotency_key: str) -> dict[str, Any]:
    """One generation request for the Spanish localisation of that guide.

    The parent is named by the artifact hash it translates. That is the frozen
    contract: a locale list is not a statement about parentage, and the service
    refuses a translation that does not name its parent. No evidence is named:
    a localisation reads the parent artifact, never the manifest again.
    """
    return {
        "tenant": tenant,
        "destination": {"adapter": "filesystem"},
        "mode": "brief",
        "deliverable": "translation",
        "parent_artifact_hash": parent_hash,
        "locales": [SPANISH_LOCALE],
        "topic": _topic(city),
        "voice": "susi",
        "target": {"mode": "auto"},
        "policy": {
            "approval": "none",
            "publish": False,
            "on_unverified": "hold",
            "min_words": 350,
            "max_words": 1600,
            "fact_check_rounds": 2,
            "deadline_seconds": 900,
        },
        "idempotency_key": idempotency_key,
        "metadata": {"lead_city": city},
    }


def _artifact_of(envelope: Mapping[str, Any], locale: str) -> dict[str, Any] | None:
    for artifact in envelope.get("artifacts") or []:
        if isinstance(artifact, Mapping) and artifact.get("locale") == locale:
            return dict(artifact)
    return None


def _error_code(message: str) -> str:
    match = _ERROR_CODE.match(message or "")
    return match.group(1) if match else ""


def _held(city: str, envelope: Mapping[str, Any], *, locale: str) -> dict[str, Any]:
    """The city result for a generation the service held for that city."""
    state = str(envelope.get("state") or "")
    outcome = str(envelope.get("outcome") or "")
    reason = str(envelope.get("error") or "").strip()
    return {
        "status": "held",
        "city": city,
        "locale": locale,
        "post_id": envelope.get("requestId"),
        "state": state,
        "outcome": outcome,
        "error": reason or f"the service held the {locale} guide ({state or outcome})",
    }


def _failed(city: str, envelope: Mapping[str, Any], *, locale: str) -> dict[str, Any]:
    """The city result for a generation the service failed, not held.

    A hold is an editorial decision; a failure is the lane's. Reporting one as
    the other would tell an operator "a human will read this" when nobody will.
    """
    state = str(envelope.get("state") or "")
    reason = str(envelope.get("error") or "").strip()
    return {
        "status": "failed",
        "city": city,
        "locale": locale,
        "post_id": envelope.get("requestId"),
        "state": state,
        "outcome": envelope.get("outcome"),
        "code": _error_code(reason),
        "error": reason or f"the service failed the {locale} guide ({state})",
    }


def _generation_timeout(brief: Mapping[str, Any], *, override: float) -> float:
    if override and override > 0:
        return float(override)
    policy = brief.get("policy") or {}
    deadline = float(policy.get("deadline_seconds") or 900)
    return deadline * max(1, len(brief.get("locales") or ["en"])) + 300


def _deliverable_document(post: Mapping[str, Any], locale: str) -> dict[str, Any]:
    """One locale's typed document from a post view, or a named failure.

    The generation envelope answers the document; the post view answers it with
    the sources it rests on. The caller needs both, and a missing one is a
    response defect, not an empty guide.
    """
    artifacts = post.get("artifacts")
    artifact = artifacts.get(locale) if isinstance(artifacts, Mapping) else None
    if not isinstance(artifact, Mapping):
        raise lane.LaneError(
            "editorial_no_artifact",
            f"the post carries no {locale} artifact after a completed generation",
        )
    document = artifact.get("document")
    if not isinstance(document, Mapping) or not document:
        raise lane.LaneError(
            "editorial_no_document",
            f"the {locale} artifact carries no typed document",
        )
    sources = artifact.get("sources")
    return {
        "locale": locale,
        "status": str(artifact.get("status") or ""),
        "content_hash": str(artifact.get("content_hash") or ""),
        "document": dict(document),
        "sources": [dict(source) for source in sources or [] if isinstance(source, Mapping)],
    }


def editorial_city_guide_preview(
    city: str,
    *,
    post_id: str,
    editorial_url: str,
    editorial_token: str,
    spanish_post_id: str = "",
) -> dict[str, Any]:
    """Read a stored guide (and its localisation) without generating anything.

    A dry run of this lane used to cost a paid guide and translation. The
    renderer and the Wix delivery are the parts an operator wants to exercise
    against a real page, and they only need the artifact a previous run already
    stored. This reads that post and returns the same shape a generation does,
    with ``compose`` and ``generate`` never called.

    It refuses a post whose artifact is not deliverable: a preview is a reading
    of what exists, not a way to make a held draft publishable.
    """
    city = str(city or "").strip()
    if not city:
        raise lane.LaneError("lane_city_missing", "a city guide names a city")
    if not post_id:
        raise lane.LaneError(
            "lane_preview_missing", "a preview names the post whose artifact it reads"
        )
    if not editorial_token:
        raise lane.LaneError(
            "lane_editorial_missing",
            "EDITORIAL_TOKEN is not set, so a stored post cannot be read",
        )
    post = lane.read_post(
        post_id=post_id, editorial_url=editorial_url, editorial_token=editorial_token
    )
    guide = _deliverable_document(post, "en")
    evidence = post.get("evidence_source")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    summary = {
        # The composition the artifact rested on, so the report still names the
        # digest and pins its generation recorded.
        "manifest": {"createdAt": str(evidence.get("created_at") or "")},
        "pins": evidence.get("pins") or {},
        "gaps": evidence.get("gaps") or [],
        "passages": int(evidence.get("passages") or 0)
        if isinstance(evidence.get("passages"), int)
        else 0,
    }
    if guide["status"] not in DELIVERABLE_ARTIFACT_STATUSES:
        return {
            "status": "held",
            "city": city,
            "locale": "en",
            "post_id": post_id,
            "state": str(post.get("state") or ""),
            "outcome": post.get("outcome"),
            "error": f"the stored English guide is {guide['status']!r}, so it is not deliverable",
            **summary,
        }
    result: dict[str, Any] = {
        "status": "ready",
        "city": city,
        "guide": guide,
        "translation": None,
        "post_id": post_id,
        "state": str(post.get("state") or ""),
        "outcome": post.get("outcome"),
        "delivery": post.get("delivery") or {},
        **summary,
    }
    if spanish_post_id:
        es_post = lane.read_post(
            post_id=spanish_post_id,
            editorial_url=editorial_url,
            editorial_token=editorial_token,
        )
        translation = _deliverable_document(es_post, SPANISH_LOCALE)
        if translation["status"] not in DELIVERABLE_ARTIFACT_STATUSES:
            return {
                "status": "held",
                "city": city,
                "locale": SPANISH_LOCALE,
                "post_id": post_id,
                "state": str(es_post.get("state") or ""),
                "outcome": es_post.get("outcome"),
                "error": (
                    f"the stored Spanish guide is {translation['status']!r}, "
                    "so it is not deliverable"
                ),
                **summary,
            }
        result["translation"] = translation
        result["translation_post_id"] = spanish_post_id
    return result


def editorial_city_guide(
    city: str,
    *,
    tenant: str,
    project: str,
    provider_url: str,
    provider_token: str,
    editorial_url: str,
    editorial_token: str,
    spanish: bool = False,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    timeout_seconds: float = 0.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compose, generate and read back one city's guide artifact pair.

    Returns ``{"status": "ready", "guide": ..., "translation": ..., ...}`` when
    both requested locales are deliverable, ``{"status": "held", ...}`` when the
    service held either of them, and ``{"status": "failed", "code": ...}`` when a
    generation failed. Raises ``LaneError`` for a missing credential, an
    unreachable service or a malformed answer; the caller reports the code for
    that city and writes nothing.
    """
    city = str(city or "").strip()
    if not city:
        raise lane.LaneError("lane_city_missing", "a city guide names a city")
    if not tenant:
        raise lane.LaneError(
            "lane_tenant_missing",
            "the editorial service is addressed per tenant; pass --tenant",
        )
    if not project:
        raise lane.LaneError(
            "lane_project_missing",
            "a manifest is composed for one project; set CRAWLSEO_PROJECT_ID or --project",
        )
    if not provider_token:
        raise lane.LaneError(
            "lane_provider_missing",
            "EVIDENCE_PROVIDER_TOKEN is not set, so no manifest can be composed",
        )
    if not editorial_token:
        raise lane.LaneError(
            "lane_editorial_missing",
            "EDITORIAL_TOKEN is not set, so the guide cannot be requested",
        )
    now = now or datetime.now(timezone.utc)
    languages = ["en"] + ([SPANISH_LOCALE] if spanish else [])

    request = compose_request(city=city, tenant=tenant, project=project,
                              languages=languages, now=now)
    pinned = lane.compose(request, provider_url=provider_url,
                          provider_token=provider_token)
    manifest = lane.read_manifest(
        tenant=tenant, manifest_hash=pinned["hash"],
        provider_url=provider_url, provider_token=provider_token)
    summary = lane.summary_of(manifest)
    if not summary["passages"]:
        # The manifest carries no passage, so a generation could only hold with
        # `needs_input`. Saying that here is one provider read instead of a paid
        # generation that can produce nothing.
        return {
            "status": "held",
            "city": city,
            "state": NEEDS_INPUT,
            "outcome": NEEDS_INPUT,
            "error": "the manifest carries no passage to write a guide from ("
                     + ", ".join(str(gap.get("field")) for gap in summary["gaps"]
                                 if isinstance(gap, Mapping)) + ")",
            **summary,
        }

    key = f"city-guide-{city_slug(city)}-{pinned['id']}"
    brief = guide_brief(tenant=tenant, city=city, manifest_hash=pinned["hash"],
                        idempotency_key=f"{key}-en")
    envelope = lane.generate(
        brief,
        editorial_url=editorial_url,
        editorial_token=editorial_token,
        poll_seconds=poll_seconds,
        timeout_seconds=_generation_timeout(brief, override=timeout_seconds),
    )
    guide_artifact = _artifact_of(envelope, "en")
    state = str(envelope.get("state") or "")
    outcome = str(envelope.get("outcome") or "")
    if state in FAILED_STATES:
        return {**_failed(city, envelope, locale="en"), **summary}
    if state == "held" or outcome == NEEDS_INPUT:
        return {**_held(city, envelope, locale="en"), **summary}
    if state not in DELIVERABLE_STATES:
        raise lane.LaneError(
            "editorial_unfinished",
            f"the guide generation ended as {state!r}, which is not a readable guide",
        )
    if guide_artifact is None:
        raise lane.LaneError(
            "editorial_no_artifact",
            "a completed guide generation carries no English artifact",
        )
    if str(guide_artifact.get("status") or "") not in DELIVERABLE_ARTIFACT_STATUSES:
        # The artifact exists but the service kept it back; that is a hold, and
        # its draft must not be written.
        return {**_held(city, envelope, locale="en"), **summary}
    guide_post = lane.read_post(post_id=str(envelope["requestId"]),
                                editorial_url=editorial_url,
                                editorial_token=editorial_token)
    guide = _deliverable_document(guide_post, "en")

    translation = None
    translation_window: dict[str, Any] = {}
    if spanish:
        parent_hash = guide["content_hash"] or str(guide_artifact.get("hash") or "")
        if not parent_hash:
            raise lane.LaneError(
                "editorial_bad_response",
                "the English guide carries no content hash, so there is nothing to localise",
            )
        es_brief = translation_brief(
            tenant=tenant, city=city, parent_hash=parent_hash,
            idempotency_key=f"{key}-es")
        es_envelope = lane.generate(
            es_brief,
            editorial_url=editorial_url,
            editorial_token=editorial_token,
            poll_seconds=poll_seconds,
            timeout_seconds=_generation_timeout(es_brief, override=timeout_seconds),
        )
        es_artifact = _artifact_of(es_envelope, SPANISH_LOCALE)
        es_state = str(es_envelope.get("state") or "")
        es_outcome = str(es_envelope.get("outcome") or "")
        if es_state in FAILED_STATES:
            return {**_failed(city, es_envelope, locale=SPANISH_LOCALE), **summary}
        if es_state == "held" or es_outcome == NEEDS_INPUT:
            return {**_held(city, es_envelope, locale=SPANISH_LOCALE), **summary}
        if es_state not in DELIVERABLE_STATES:
            raise lane.LaneError(
                "editorial_unfinished",
                f"the translation ended as {es_state!r}, which is not a readable localisation",
            )
        if es_artifact is None:
            raise lane.LaneError(
                "editorial_no_artifact",
                "a completed translation carries no Spanish artifact",
            )
        if str(es_artifact.get("status") or "") not in DELIVERABLE_ARTIFACT_STATUSES:
            return {**_held(city, es_envelope, locale=SPANISH_LOCALE), **summary}
        es_post = lane.read_post(post_id=str(es_envelope["requestId"]),
                                 editorial_url=editorial_url,
                                 editorial_token=editorial_token)
        translation = _deliverable_document(es_post, SPANISH_LOCALE)
        translation_window = {"translation_post_id": es_envelope.get("requestId"),
                              "translation_state": es_state,
                              "translation_outcome": es_envelope.get("outcome")}

    return {
        "status": "ready",
        "city": city,
        "guide": guide,
        "translation": translation,
        "post_id": envelope.get("requestId"),
        "state": state,
        "outcome": envelope.get("outcome"),
        "evidence": envelope.get("evidence") or {},
        "delivery": envelope.get("delivery") or {},
        **translation_window,
        **summary,
    }
