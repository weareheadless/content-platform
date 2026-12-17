# -*- coding: utf-8 -*-
"""Spanish (es) copy for the Wix Listings collection.

Wix Multilingual keeps per-locale copy as *translation content* keyed by
``(schemaId, entityId, locale)``, where ``entityId`` is the CMS item id. The
English listing stays the primary locale; this module regenerates the same
source-grounded copy in Spanish and writes it as ``es`` translation content so
the bilingual site does not fall back to English on /es pages.

Nothing here invents facts: Spanish copy is generated from the same
``wix_content.legacy_source_payload`` the English writer consumes, and the
typed, language-neutral values (area, bedrooms, price) are carried over from the
English field set instead of being re-derived.
"""
from __future__ import annotations

import html
import logging
import re

import requests

from . import config, db, extract_info, rental_listing, wix_content, wix_writer

log = logging.getLogger(__name__)


class WixTranslationError(RuntimeError):
    """A safe, operator-displayable Spanish translation failure."""


LOCALE = "es"
# Bumped with the general description rules: the /es overview now states the same
# property rules as the English one and passes the same guard, so cached Spanish
# copy written under the old brief is never reused.
# v3: the Spanish meta is built for the subject the listing is — the typology and
# range of areas a development covers, the sale/delivery status it carries — instead
# of one unit's area, bathroom count and a "departamento" that a development is not.
WRITER_VERSION = "wix-es-writer-v10"
# The slots the SEO values are written into. They are caps, not style: a repaired
# block is accepted only if it still fits the field it replaces.
SEO_TITLE_MAX_CHARS = 60
META_MAX_CHARS = 155
# The collection this schema translates. It was "Recipes" — the retired Editor
# collection — so even a successful lookup would have pointed at the wrong CMS.
# It must match what `wix_service` writes.
SCHEMA_ENTITY_TYPE = config.WIX_LISTINGS_COLLECTION

# Wix shows the primary-locale value for any field we leave untranslated, so only
# values that actually change language are mapped. Vocabulary follows the copy
# already published on the site (Preventa / Reventa / Renta, LUJO).
LISTING_TYPE_LABELS = {
    "presale": "Preventa", "pre-sale": "Preventa", "pre sale": "Preventa",
    "preventa": "Preventa",
    "resale": "Reventa", "re-sale": "Reventa", "re sale": "Reventa",
    "reventa": "Reventa",
    # Finished and sold by the developer: "Entrega inmediata" is the phrase the
    # Spanish market uses, not "Reventa", which would mean an owner is selling.
    "forsale": "Entrega inmediata", "for-sale": "Entrega inmediata",
    "for sale": "Entrega inmediata", "completed": "Entrega inmediata",
    "rental": "Renta", "rent": "Renta", "renta": "Renta",
}
CATEGORY_LABELS = {"luxury": "LUJO", "lujo": "LUJO"}
PROPERTY_TYPE_LABELS = {
    "condo": "Departamento", "apartment": "Departamento",
    "departamento": "Departamento",
    "house": "Casa", "casa": "Casa", "villa": "Villa",
    "townhouse": "Casa adosada", "penthouse": "Penthouse",
    "studio": "Estudio", "lot": "Terreno", "land": "Terreno",
}

# The field the Spanish value is keyed by has to be a field of the collection the
# translation schema describes, so each listing target gets its own map. The
# values are the type the *collection* declares: Wix stores a TEXT column as plain
# text, so HTML sent to one is either rejected or rendered literally, and a
# RICH_TEXT column must keep its markup.
#
# `Listings` — the Headless project's typed collection — as read from the live
# collection schema on 2026-12-13 (`wix-data/v2/collections/Listings`). Every
# language-dependent text column of that collection is listed; the typed,
# language-neutral columns (priceFrom, bedsFrom, baths, builtArea, slug, city,
# saleStatus, propertyTypes, heroImage, gallery, ...) are deliberately absent
# because translating them is how a listing states a different fact in Spanish.
LISTINGS_FIELDS: dict[str, str] = {
    "title": "TEXT",
    "summary": "TEXT",
    "description": "RICH_TEXT",
    "metaDescription": "TEXT",
    "priceNote": "TEXT",
    "warning": "TEXT",
    "notice": "TEXT",
    "developer": "TEXT",
}

# The retired Editor `Recipes` collection, kept only so `wix_service.build_fields`
# (the legacy map, selected when no Headless project is configured) still gets the
# field names its own CMS item uses. `title1`/`introduction2`/`shortDescription`/
# `priceRange` are Editor-only keys: they must never appear for `Listings`.
RECIPES_FIELDS: dict[str, str] = {
    "title": "TEXT",
    "title1": "HTML",
    "title2": "TEXT",
    "title12": "TEXT",
    "shortDescription": "HTML",
    "shortDescription1": "TEXT",
    "metaDescription": "TEXT",
    "introduction2": "HTML",
    "introduction22": "HTML",
    "type": "TEXT",
    "bed": "TEXT",
    "bath": "TEXT",
    "price": "TEXT",
    "priceRange": "TEXT",
    "category": "TEXT",
    "availability": "TEXT",
    "priceDetail": "TEXT",
}

# Field types Wix treats as rich text: markup is the value, not decoration.
RICH_TEXT_TYPES = frozenset({"RICH_TEXT", "HTML"})

STYLE_GUIDE = """\
ROL: Analista senior de bienes raíces y editor de estilo de vida de lujo.
IDIOMA: Español neutro de México. Escribe todo en español. Conserva sin traducir
nombres propios, nombres de desarrollos, colonias, calles, marcas y amenidades que
sean nombres registrados.
TONO: Profesional, directo e informativo. Evita poesía, adjetivos floridos y
relleno de IA.
FACTUALIDAD: La fuente entregada es toda la evidencia. No agregues instalaciones,
comparaciones de mercado, demanda de renta, plusvalía, rendimientos, riesgos ni
detalles de construcción que no estén explícitos en la fuente. Nunca amplíes una
categoría ("alberca" no debe convertirse en "alberca infinita en azotea"). No
conviertas "acceso controlado" en "fraccionamiento cerrado", ni "seguridad" en
"vigilancia o personal de seguridad". No agregues calificativos como eficiente,
premium, amplio o muy demandado si no aparecen en la fuente.
Cuando la fuente incluya una sección marcada como "Owner-provided reference
(highest-priority reviewed source)", usa esos datos corregidos por encima de
mediciones contradictorias de folletos anteriores; nunca repitas ambos valores.
FORMATO: SOLO etiquetas HTML <p>, <ul>, <li>, <h2>, <strong>. Sin markdown, sin
bloques de código y sin estilos en línea.
No describas la fuente, la disponibilidad de datos ni tu proceso: escribe
únicamente el contenido del listado. Si un dato no está en la fuente, omítelo
sin comentarlo."""


# ── HTTP ───────────────────────────────────────────────────────────────────

def _headers() -> dict:
    if not config.WIX_API_KEY or not config.WIX_LISTINGS_SITE_ID:
        raise WixTranslationError("Wix translation sync is not configured")
    return {
        "Authorization": config.WIX_API_KEY,
        "wix-site-id": config.WIX_LISTINGS_SITE_ID,
        "Content-Type": "application/json",
    }


def _request(method, url: str, **kwargs) -> dict:
    try:
        response = method(url, headers=_headers(), timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise WixTranslationError(
            f"Wix translation request failed ({exc.__class__.__name__})"
        ) from exc
    if response.status_code >= 400:
        # Wix error bodies can carry account details; report the status only.
        raise WixTranslationError(
            f"Wix translation API returned HTTP {response.status_code}"
        )
    try:
        return response.json() if response.content else {}
    except (TypeError, ValueError) as exc:
        raise WixTranslationError("Wix returned an unreadable response") from exc


_SCHEMA_CACHE: dict[str, str] = {}

# The fields of `Listings` whose value changes language, as declared to Wix when
# the collection's translation schema is created. The keys are the collection's own
# field keys and the types follow the collection's own types: `description` is the
# only RICH_TEXT column, so it is the only one declared as HTML here. Typed,
# language-neutral values (price, area, bedrooms, images) are deliberately absent:
# translating a number is how a price drifts.
TRANSLATABLE_FIELDS: dict[str, dict] = {
    "title": {"type": "SHORT_TEXT", "displayName": "Listing title", "maxLength": 200},
    "summary": {"type": "LONG_TEXT", "displayName": "Summary", "maxLength": 1000},
    "description": {"type": "HTML", "displayName": "Description"},
    "metaDescription": {"type": "LONG_TEXT", "displayName": "Meta description", "maxLength": 320},
    "priceNote": {"type": "SHORT_TEXT", "displayName": "Price note", "maxLength": 300},
    "warning": {"type": "LONG_TEXT", "displayName": "Buyer warning", "maxLength": 2000},
    # `notice` / `noticeEs` are the freshness call to action; the Spanish one is
    # written on the row by `wix_service.build_listings_fields`, so the notice a
    # buyer reads in /es is already decided there and is not re-worded here.
    "notice": {"type": "LONG_TEXT", "displayName": "Freshness notice", "maxLength": 400},
    # A developer is a company name and does not translate, but Spanish pages
    # carry the locally used spelling where one exists, so the field belongs here
    # rather than being copied English-only.
    "developer": {"type": "SHORT_TEXT", "displayName": "Developer", "maxLength": 200},
}


def listings_schema_id(*, create: bool = True) -> str:
    """The translation schema GUID for the `Listings` collection.

    Wix creates schemas for its own apps only. A custom CMS collection has **no**
    translation schema until one is defined through the API, which is why
    "add the collection under CMS > Manage translations" could never be satisfied
    from the Wix UI for a Headless collection — there is no such control. Confirmed
    2026-12-03: zero `SITE`-scoped schemas existed across 1000 returned, for any
    collection.

    The schema is created once, with the translatable fields only, and cached for
    the process. Re-creating it is safe: Wix rejects a duplicate entityType and the
    lookup path handles it.
    """
    cached = _SCHEMA_CACHE.get("Listings")
    if cached:
        return cached

    found = _find_schema()
    if found:
        _SCHEMA_CACHE["Listings"] = found
        return found

    if not create:
        raise WixTranslationError(
            "The Listings collection has no translation schema yet; "
            "run scripts/setup_wix_translation.py to create it"
        )

    payload = _request(
        requests.post,
        f"{config.WIX_API_BASE}/translation-schema/v1/schemas",
        json={"schema": {
            "key": {"entityType": SCHEMA_ENTITY_TYPE, "scope": "SITE"},
            "displayName": "Listings",
            "fields": TRANSLATABLE_FIELDS,
        }},
    )
    schema_id = str((payload.get("schema") or {}).get("id") or "").strip()
    if not schema_id:
        # A duplicate entityType is the expected race; fall back to a re-read.
        schema_id = _find_schema() or ""
    if not schema_id:
        raise WixTranslationError(
            "Wix accepted the translation schema request but returned no schema id"
        )
    _SCHEMA_CACHE["Listings"] = schema_id
    return schema_id


def _find_schema() -> str | None:
    """Look the schema up across pages — page 1 is all GLOBAL widget schemas."""
    offset = 0
    for _ in range(20):
        payload = _request(
            requests.get,
            f"{config.WIX_API_BASE}/translation-schema/v1/schemas/site",
            params={"entityType": SCHEMA_ENTITY_TYPE, "paging.limit": 100,
                    **({"paging.offset": offset} if offset else {})},
        )
        schemas = payload.get("schemas") or []
        for schema in schemas:
            if (schema.get("key") or {}).get("entityType") == SCHEMA_ENTITY_TYPE:
                schema_id = str(schema.get("id") or "").strip()
                if schema_id:
                    return schema_id
        if len(schemas) < 100:
            return None
        offset += len(schemas)
    return None


def existing_content(item_id: str) -> dict | None:
    """Return the current ``es`` translation content for one CMS item."""
    payload = _request(
        requests.post,
        f"{config.WIX_API_BASE}/translation-content/v1/contents/query",
        json={"query": {
            "filter": {
                "schemaId": listings_schema_id(),
                "entityId": item_id,
                "locale": LOCALE,
            },
            "cursorPaging": {"limit": 1},
        }},
    )
    contents = payload.get("contents") or []
    return contents[0] if contents else None


def write_content(item_id: str, fields: dict, *, publish: bool | None = None) -> dict:
    """Create or update the ``es`` translation content for one CMS item.

    ``publish`` marks each field as ready to publish. Wix serves marked fields on
    the /es pages; unmarked content stays in the Translation Manager only.
    """
    publish = config.WIX_SPANISH_PUBLISH if publish is None else publish
    entries = {
        key: ({"textValue": value, "published": True} if publish
              else {"textValue": value})
        for key, value in fields.items()
        if isinstance(value, str) and value.strip()
    }
    if not entries:
        raise WixTranslationError("no translatable Spanish fields were produced")
    schema_id = listings_schema_id()
    if existing_content(item_id) is None:
        payload = _request(
            requests.post,
            f"{config.WIX_API_BASE}/translation-content/v1/contents",
            json={"content": {
                "schemaId": schema_id,
                "entityId": item_id,
                "locale": LOCALE,
                "fields": entries,
            }},
        )
        return payload.get("content") or {}
    _request(
        requests.post,
        f"{config.WIX_API_BASE}/translation-content/v1/bulk/contents/update-by-key",
        json={"contents": [{"content": {
            "schemaId": schema_id,
            "entityId": item_id,
            "locale": LOCALE,
            "fields": entries,
        }}]},
    )
    return existing_content(item_id) or {}


# ── copy generation ────────────────────────────────────────────────────────

# A Spanish section is a few hundred words of HTML, but the budget must still be
# explicit and large. The host model is a reasoning model: it spends part of the
# cap thinking before it writes. The 600-1400 caps this module used to send made
# `deepseek-v4.1-flash` finish *every* section at `finish_reason='length'` with
# empty content (measured 2026-12-13 on alba, acacia, adhonai, akasha, akua:
# 0-212 chars at 1,400 tokens, complete HTML at 4,000 with reasoning off). Same
# policy as `wix_writer.GeminiRewriter`: room to spare, then one larger retry.
MAX_OUTPUT_TOKENS = 8000
RETRY_OUTPUT_TOKENS = 16000
REQUEST_TIMEOUT = 180


def _providers():
    """The host's ordered text providers, resolved per call.

    Thin wrapper so the writer's rotation can be exercised without keys on the
    box. The order is `llm_chain`'s: a provider out of credit is a reason to ask
    the next account, never a content defect.
    """
    from . import llm_provider

    return llm_provider.providers()


def _writer_payload(budget: int) -> dict:
    """Request body for one Spanish section, with reasoning off and a real cap.

    Reasoning is what consumed the budget: the same model on the same prompt
    with `reasoning.enabled=false` answered `finish_reason='stop'` and the whole
    section, while its reasoning pass alone ran past 1,400 tokens. Both gateways
    with credit accept the flag (verified 2026-12-13: `reasoning_tokens` 0).
    """
    payload: dict = {
        "max_tokens": budget,
        "temperature": 0.0,
        "reasoning": {"enabled": False},
    }
    if config.TEXT_DISABLE_THINKING:
        payload["thinking"] = {"type": "disabled"}
    return payload


def _generate(prompt: str) -> str:
    """One complete Spanish section from the host chain, or an explicit error.

    A truncated answer (`finish_reason='length'`) is retried once with more room
    on the same provider and then never stored: partial HTML is not copy. A
    `content_filter` answer is refused for the same reason — it is known to be
    incomplete — and is not retried, because the prompt, not the budget, caused
    it. Only a non-truncated, non-empty answer is returned.

    An empty return is not a possible outcome: the caller's "the source has no
    copy" check must never be reached because a writer or budget failed, which is
    what made an exhausted account read as a content defect.
    """
    from . import llm_chain

    providers = _providers()
    if not providers:
        raise WixTranslationError(
            "no text provider is configured for Spanish copy; this is a writer "
            "failure, not a missing source"
        )
    budgets = [MAX_OUTPUT_TOKENS]
    if RETRY_OUTPUT_TOKENS > MAX_OUTPUT_TOKENS:
        budgets.append(RETRY_OUTPUT_TOKENS)

    failures: list[str] = []
    truncated = False
    for provider in providers:
        for budget in budgets:
            try:
                response, _answered_by = llm_chain.chat(
                    messages=[{"role": "user", "content": prompt}],
                    payload=_writer_payload(budget),
                    timeout=REQUEST_TIMEOUT,
                    # One provider per call: this loop is the rotation, so a
                    # failure here is attributable to a named account.
                    providers=[provider],
                )
            except Exception as exc:  # noqa: BLE001 - classified below
                if not _is_transport_failure(exc):
                    raise
                failures.append(f"{provider.name}: {str(exc).strip()[:200]}")
                log.warning(
                    "Spanish writer: %s unavailable (%s)", provider.name,
                    str(exc).strip()[:100],
                )
                break
            choice = (response.get("choices") or [{}])[0] or {}
            finish_reason = choice.get("finish_reason")
            if finish_reason == "content_filter":
                failures.append(f"{provider.name}: finish_reason=content_filter")
                break
            if finish_reason == "length":
                truncated = True
                failures.append(f"{provider.name}: stopped at {budget} tokens (length)")
                log.warning(
                    "Spanish writer: %s stopped at finish_reason=length on a "
                    "%s-token budget", provider.name, budget,
                )
                continue
            content = str((choice.get("message") or {}).get("content") or "").strip()
            if content:
                return content
            failures.append(f"{provider.name}: empty content (finish_reason={finish_reason!r})")
            break

    detail = "; ".join(failures) or "the chain returned no answer"
    if truncated:
        raise WixTranslationError(
            "no complete Spanish copy: every provider stopped at "
            "finish_reason=length before finishing the section (output budget "
            "exhausted), so no partial copy was stored — the source has copy, "
            f"the writer has no room: {detail}"
        )
    raise WixTranslationError(
        "no text provider produced Spanish copy (writer/transport failure, not a "
        f"missing source): {detail}"
    )


def _is_transport_failure(exc: BaseException) -> bool:
    """Whether a failed call means "this account could not answer"."""
    from . import llm_chain, llm_provider

    if isinstance(exc, llm_chain.LLMUnavailable):
        return True
    return llm_provider.is_provider_failure(exc)


def _type_context(listing_type: str) -> str:
    if str(listing_type).strip().lower() in {"resale", "reventa"}:
        return ("CONTEXTO: Es una propiedad de REVENTA (lista para habitar). "
                "Enfócate en la habitabilidad inmediata y el valor consolidado.")
    return ("CONTEXTO: Es una PREVENTA / DESARROLLO NUEVO. Enfócate en la "
            "oportunidad de compra sin predecir plusvalía.")


def _num(value) -> str | None:
    """Render a typed numeric fact, tolerating values stored as strings."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return text
    return f"{number:g}"


def _range(low, high, suffix: str = " m²") -> str | None:
    low_text, high_text = _num(low), _num(high)
    if low_text is None and high_text is None:
        return None
    if low_text is None:
        return f"{high_text}{suffix}"
    if high_text is None or high_text == low_text:
        return f"{low_text}{suffix}"
    return f"{low_text}{suffix} - {high_text}{suffix}"


def _english_reference(english_block: str | None) -> str:
    """The approved English block the Spanish writer must keep the same meaning as.

    This is a regeneration aid, not a source of new facts: the English block was
    itself approved against the same source facts and the copy gate rejected the
    Spanish block for disagreeing with it.
    """
    text = str(english_block or "").strip()
    if not text:
        return ""
    if len(text) > 4000:
        text = text[:4000]
    return (
        "\nREFERENCIA APROBADA EN INGLÉS (mantén exactamente el mismo significado, "
        "ubicación, cifras y amenidades; escribe en español, no la copies literalmente):\n"
        + text
    )


def _spanish_intro(name: str, city: str, summary: str, listing_type: str,
                   *, generate=None, reference: str = "") -> str:
    prompt = f"""{STYLE_GUIDE}
{_type_context(listing_type)}

TAREA: Escribe una introducción breve (máximo 80 palabras) para "{name}" en {city}.
REQUISITOS:
- Alineación centrada: envuelve la salida en <div style="text-align: center;">.
- Usa un <h2> específico y factual; evita frases genéricas de estilo de vida.
- Cuerpo en etiquetas <p>, máximo 3 oraciones.
- Usa únicamente datos afirmados en DATOS FUENTE. No inventes amenidades ni
  sugieras retornos de renta, demanda de la zona, plusvalía o aprobación de obras.
DATOS FUENTE: {summary}{_english_reference(reference)}"""
    value = (generate or _generate)(prompt)
    if value and "<div" not in value:
        return f'<div style="text-align: center;">{value}</div>'
    return value


def _approved_figures(source: dict) -> str:
    """The typed figures the Spanish overview may state, as the English call passes them.

    Same keys `wix_content.generate_legacy_content` hands to the English
    `generate_long_description`: they are the approved typed facts of *this*
    subject, so a figure the source states for the property survives the guard and
    a per-unit measurement the source states for one unit does not.
    """
    return " ".join(
        str(value) for value in (
            source.get("size_m2_min"), source.get("size_m2_max"),
            source.get("lot_area_m2_min"), source.get("lot_area_m2_max"),
            source.get("bedrooms_min"), source.get("bedrooms_max"),
            source.get("bathrooms"), source.get("garage_spaces"),
            source.get("unit_types"),
        ) if value not in (None, "")
    )


# The Spanish counterpart of `wix_writer._OVERVIEW_RETRY_NOTE`: a description the
# guard reduced to less than the copy gate's own minimum was mostly inventory and is
# written once more before it is accepted (the gate refuses a fragment).
_ES_OVERVIEW_RETRY_NOTE = """

REESCRITURA: la respuesta anterior describió los documentos de la fuente y sus
tablas en lugar de la propiedad. Escribe de nuevo la descripción solo con hechos de
la propiedad: ubicación, configuración, amenidades verificadas y entrega. Nunca
menciones precios, claves de unidad, condiciones de pago, inventario ni documentos.
"""

# One unit's spec sheet line: "M2 TERRAZA: 35.35 M2", "M2 INTERIORES: 127.40M2",
# "M2 TOTALES: 297.055 M2". A price list or a floor plan states the measurements of
# the unit it belongs to, not the development's, and the extraction keeps them as
# their own lines, away from the unit header they were under.
_UNIT_MEASUREMENT_RE = re.compile(
    r"(?i)^\s*(?:m2|m²|mt2|ft2|ft²|sq\.?\s*f?t)\b[^:\n]{0,40}:\s*\d"
)


def _subject_figures(details: str, supported_facts: str) -> str:
    """The evidence a figure must be stated in to survive the guard below.

    `wix_writer.scrub_property_overview` admits a figure the *source* states, and a
    price list states one unit's measurements as well as the development's. Passing
    the details through unchanged therefore let one unit's 35.35 m² terrace become
    the development's area — the aldea-kalan refusal (2026-12-13). A source sentence
    the guard itself reads as inventory (a unit code, a named unit, a table row, a
    price) states its figures for that unit, so it is not evidence for the property;
    neither is a per-unit spec-sheet line ("M2 TERRAZA: 35.35 M2", "M2 INTERIORES:
    127.40M2"), which is how a floor plan states one unit's schedule. The approved
    typed facts (`_approved_figures`) still are. Only figures are read from this
    string, so filtering it cannot drop text from the description.
    """
    figures = wix_writer._figure_values(details)
    kept: list[str] = []
    for line in str(details or "").splitlines():
        if _UNIT_MEASUREMENT_RE.match(line):
            continue
        for chunk in wix_writer._SENTENCE_SPLIT_RE.split(line):
            chunk = chunk.strip()
            if chunk and not wix_writer._is_inventory_sentence(chunk, figures):
                kept.append(chunk)
    if supported_facts:
        kept.append(supported_facts)
    return "\n".join(kept)


def _spanish_description(name: str, city: str, details: str,
                         listing_type: str, *, supported_facts: str = "",
                         generate=None, reference: str = "",
                         amenities_withheld: bool = False) -> str:
    """The Spanish property overview: what the property is, not its inventory.

    The rules are the English overview's (`wix_writer.GeminiRewriter.
    generate_long_description`) stated in Spanish for the same reason: the writer
    copied the price list into the prose — unit codes, per-unit amounts, reservation
    arithmetic, document names — and the copy gate refused the publication (measured
    2026-12-13 on aldea-kalan, where one unit's terrace became the property's area).
    The mechanical half of those rules is enforced by the same guard the English
    overview uses, not by a second Spanish one.
    """
    amenities_rule = (
        "- Las amenidades están retenidas como no comprobadas para este listado: no "
        "menciones, enumeres ni describas amenidades, instalaciones, servicios ni áreas "
        "comunes; describe solo la ubicación, configuración, entrega y demás hechos "
        "verificados, e ignora cualquier lista de amenidades de los documentos fuente."
        if amenities_withheld else
        "- Menciona de paso las amenidades verificadas; no reproduzcas la lista de "
        "amenidades: se presenta aparte."
    )
    prompt = f"""{STYLE_GUIDE}
{_type_context(listing_type)}

TAREA: Escribe la descripción detallada (máximo 180 palabras) para "{name}" en {city}.
Escríbela para un comprador que está decidiendo si vale la pena visitar esta
propiedad: qué es, dónde está, cómo está configurada, y las amenidades y el estado
de entrega que la fuente declara para ella.
REQUISITOS:
- Encabezado <h2> descriptivo en HTML. Cuerpo en etiquetas <p>: sin <ul>, sin
  <table> y sin filas de tabla.
- La fuente es un conjunto de datos, no un borrador: puede traer listas de precios,
  tablas de unidades, esquemas de pago y material de folleto. Describe la propiedad y
  nunca transcribas el inventario.
- Nunca nombres ni enumeres unidades individuales ni claves de unidad (por ejemplo
  PH1, 19A, A-001, DLX-102), y nunca presentes el precio, la superficie o las
  condiciones de pago de una unidad como los de la propiedad.
- Nunca indiques un precio, un descuento, un apartado o depósito, una mensualidad, un
  porcentaje ni un calendario de pagos: el precio del listado tiene su propio campo y
  las condiciones de pago no pertenecen a esta descripción.
- Una cifra solo puede aparecer cuando la fuente la declara para este sujeto. Prefiere
  el rango que la fuente declara antes que una lista de importes por unidad. Nunca
  conviertas ni recalcules una moneda ni una superficie: conserva las cifras y las
  unidades de la fuente.
- Indica la entrega solo como la declara el dato de entrega; nunca infieras una fecha.
- Menciona una vista, un frente o un acceso a playa solo como la fuente lo declara y
  como característica del desarrollo, nunca de cada unidad: un desarrollo frente a la
  laguna no es un departamento frente a la laguna.
- Sin frases del documento fuente: nunca escribas "la lista de precios", "el
  documento", "la tabla 2", "según el folleto" ni "como se muestra en el archivo", y
  nunca nombres un documento fuente.
- {amenities_rule}
- No calcules precio por metro cuadrado, no compares con otro inventario y no
  describas la zona como de alta demanda o alto crecimiento sin evidencia textual.
- Comienza directamente con HTML.
CIFRAS APROBADAS (usables tal cual): {supported_facts or 'ninguna suministrada'}
DATOS FUENTE: {details}{_english_reference(reference)}"""
    writer = generate or _generate
    # Imported here: `copy_review` reaches back into this module for its section
    # writer, and only its own floor for a description is needed here.
    from . import copy_review

    evidence = _subject_figures(details, supported_facts)
    value = wix_writer.scrub_property_overview(
        writer(prompt), evidence, view_source=details)
    # English retakes below `wix_writer.MIN_OVERVIEW_BODY_WORDS` (40) as a comfort
    # margin. Here the retake exists for one reason: the guard removed so much that the
    # section is no longer a description at all, which is the copy gate's own floor —
    # a legitimately short overview must not cost a second model call.
    if wix_writer._overview_body_words(value) >= copy_review.MIN_DESCRIPTION_WORDS:
        return value
    # Mostly inventory: write the overview once more before accepting a thin one.
    retake = wix_writer.scrub_property_overview(
        writer(prompt + _ES_OVERVIEW_RETRY_NOTE), evidence, view_source=details,
    )
    return (retake if wix_writer._overview_body_words(retake)
            > wix_writer._overview_body_words(value) else value)


def _spanish_amenities(name: str, amenities: list[str], source_facts: str,
                       *, generate=None, reference: str = "") -> str:
    prompt = f"""{STYLE_GUIDE}

TAREA: Escribe la sección de amenidades de "{name}" en español.
REQUISITOS:
- Título <h2> que empiece con "Amenidades" y continúe con un descriptor factual.
- Lista HTML <ul> con <li>; agrupa conceptos relacionados (Bienestar, Social,
  Servicios) y usa como máximo 6-8 viñetas.
- Usa <strong> para el nombre de cada grupo y un emoji estándar por grupo.
- Usa solo amenidades presentes en la fuente; omite las que no tengan detalle
  suficiente y no amplíes una amenidad genérica a una instalación más específica.
- No incluyas superficies, precios ni sección de especificaciones: se agregan aparte.
AMENIDADES: {', '.join(amenities) if amenities else 'ninguna declarada'}
EVIDENCIA TEXTUAL: {source_facts}{_english_reference(reference)}"""
    return (generate or _generate)(prompt)


def _spanish_specs_section(source: dict, payload: dict, price: str | None) -> str:
    """Build the specifications block from typed facts, in Spanish.

    Deterministic on purpose: the English path patches an LLM-written section
    with typed facts, so building it directly avoids a second place where the
    facts could drift from the English listing.

    A fact the evidence cannot establish (missing, omitted by review, or a
    `needs_evidence` dispute) publishes as "N/D" for sale listings instead of
    being silently dropped. Rentals keep their previous omission behaviour.
    """
    source = source or {}
    payload = payload or {}
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = any(
        re.sub(r"[^a-z]+", " ", str(value or "").casefold()).strip()
        in {"rental", "rent", "for rent", "long term rental",
            "short term rental", "renta"}
        for value in (
            source.get("listing_type"), structured.get("listing_type"),
            structured.get("status"), development.get("listing_type"),
            development.get("status"),
        )
    )
    omitted_names = wix_content._withheld_spec_names(
        structured=structured, payload=payload,
        dev_slug=(source.get("dev_slug") or payload.get("dev_slug")),
    )

    def withheld(fields) -> bool:
        return wix_content._spec_field_withheld(omitted_names, fields)

    na = wix_content._SPEC_NA_ES
    facts: list[str] = []
    built = None if withheld(wix_content._SPEC_SIZE_FIELDS) else _range(
        source.get("size_m2_min"), source.get("size_m2_max"))
    if built:
        facts.append(f"<li><strong>Área:</strong> {html.escape(built)}</li>")
    elif not rental:
        facts.append(f"<li><strong>Área:</strong> {na}</li>")
    lot = None if withheld(wix_content._SPEC_LOT_FIELDS) else _range(
        source.get("lot_area_m2_min"), source.get("lot_area_m2_max"))
    property_type = (
        source.get("property_type")
        or development.get("property_type")
        or structured.get("property_type")
        or next(iter(source.get("available_property_types") or []), None)
    )
    show_lot_missing = (not rental) and wix_content._property_type_allows_lot(
        property_type)
    if lot:
        facts.append(f"<li><strong>Área de terreno:</strong> {html.escape(lot)}</li>")
    elif show_lot_missing:
        facts.append(f"<li><strong>Área de terreno:</strong> {na}</li>")
    unit_types = str(source.get("unit_types")
                     or structured.get("unit_types") or "").strip()
    if "unit_types" in omitted_names:
        unit_types = ""
    structured_type = str(
        structured.get("subject_kind") or "development"
    ).strip() or "development"
    studio_word = _spanish_studio_word(unit_types)
    bed_source = dict(source)
    if withheld(wix_content._SPEC_BED_BOUND_FIELDS):
        bed_source.update({"bedrooms": None, "bedrooms_min": None,
                           "bedrooms_max": None})
    if "unit_types" in omitted_names:
        bed_source["unit_types"] = ""
    bedroom_numbers = _spanish_bedroom_numbers(bed_source)
    extra_labels = [
        {"Commercial Unit": "Local comercial", "Office": "Oficina",
         "Storage": "Bodega"}[label]
        for label in wix_content._extra_layout_labels(unit_types)
    ]
    layout_parts = []
    if studio_word:
        layout_parts.append(studio_word)
    if bedroom_numbers:
        layout_parts.append(_spanish_bedroom_phrase(bedroom_numbers))
    layout_parts.extend(extra_labels)
    layout_rendered = False
    if extra_labels and layout_parts:
        facts.append(
            f"<li><strong>Distribución:</strong> "
            f"{html.escape(', '.join(layout_parts))}</li>"
        )
        layout_rendered = True
    elif studio_word and bedroom_numbers:
        # One row for the whole inventory: "Distribución: Estudio" alone reads
        # as if every unit were a studio.
        phrase = _spanish_bedroom_phrase(bedroom_numbers)
        facts.append(
            f"<li><strong>Distribución:</strong> "
            f"{html.escape(studio_word)}, {html.escape(phrase)}</li>"
        )
        layout_rendered = True
    elif studio_word:
        facts.append(
            f"<li><strong>Distribución:</strong> {html.escape(studio_word)}</li>"
        )
        layout_rendered = True
    elif bedroom_numbers:
        phrase = _spanish_bedroom_phrase(bedroom_numbers)
        facts.append(
            f"<li><strong>Recámaras:</strong> {html.escape(phrase)}</li>"
        )
        layout_rendered = True
    elif not rental:
        facts.append(f"<li><strong>Recámaras:</strong> {na}</li>")
    for label, key, singular, plural, group in (
        ("Baños", "bathrooms", "baño", "baños", wix_content._SPEC_BATH_FIELDS),
        ("Estacionamientos", "garage_spaces", "estacionamiento",
         "estacionamientos", wix_content._SPEC_PARKING_FIELDS),
    ):
        rendered_value = None
        if not withheld(group):
            low_bound = structured.get(f"{key}_min")
            high_bound = structured.get(f"{key}_max")
            if (isinstance(low_bound, (int, float))
                    and isinstance(high_bound, (int, float))):
                rendered = (f"{low_bound:g}-{high_bound:g}"
                            if low_bound != high_bound
                            else _spanish_count(low_bound, singular, plural))
                if rendered:
                    rendered_value = (f"{rendered} {plural}"
                                      if low_bound != high_bound else rendered)
            else:
                structured_value = structured.get(key)
                value = structured_value if structured_value not in (None, "", []) \
                    else source.get(key)
                # A count is a unit's fact. For a development, only a range is the
                # development's own statement; one unit's bathroom count is not the
                # property's, and publishing it as such is how "1 baño" contradicted a
                # two-bath lock-off in the same listing.
                if structured_type != "unit":
                    bounds = [float(item) for item in (
                        value if isinstance(value, (list, tuple)) else [value])
                        if isinstance(item, (int, float))]
                    if len(set(bounds)) > 1:
                        rendered_value = (f"{min(bounds):g}-{max(bounds):g} "
                                          f"{plural}")
                else:
                    rendered_value = _spanish_count(value, singular, plural)
        if rendered_value:
            facts.append(f"<li><strong>{label}:</strong> "
                         f"{html.escape(rendered_value)}</li>")
        elif not rental:
            facts.append(f"<li><strong>{label}:</strong> {na}</li>")
    if not rental:
        delivery_value = None if withheld(wix_content._SPEC_DELIVERY_FIELDS) else (
            development.get("delivery")
            or structured.get("delivery")
            or source.get("delivery")
        )
        delivery_text = (str(delivery_value).strip()
                         if delivery_value not in (None, "", []) else None)
        facts.append(f"<li><strong>Entrega:</strong> "
                     f"{html.escape(delivery_text or na)}</li>")
    if unit_types:
        typologies = f"<li><strong>Tipologías:</strong> {html.escape(unit_types)}</li>"
        if price:
            typologies = (f"<li><strong>Tipologías y precios:</strong> "
                          f"{html.escape(unit_types)}. {html.escape(price)}</li>")
        facts.append(typologies)
    elif price:
        facts.append(f"<li><strong>Precio:</strong> {html.escape(price)}</li>")
    if not facts:
        return ""
    facts.append(
        "<li><strong>Siguiente paso:</strong> Contáctanos para conocer el "
        "inventario y los precios actualizados.</li>"
    )
    return ("<h2>Especificaciones del inmueble</h2><ul>"
            + "".join(facts) + "</ul>")


def _spanish_studio_word(unit_types: str) -> str | None:
    text = str(unit_types or "")
    if re.search(r"(?i)\blofts?\b", text):
        return "Loft"
    if re.search(r"(?i)\bstudios?\b|\bestudios?\b", text):
        return "Estudio"
    return None


def _spanish_bedroom_numbers(source: dict) -> str | None:
    label = wix_content._seo_bedroom_label(
        str(source.get("unit_types") or ""),
        source.get("bedrooms_min"), source.get("bedrooms_max"),
    )
    numbers = label.replace(" BR", "").strip()
    return numbers or None


def _spanish_bedroom_phrase(numbers: str) -> str:
    plural = "-" in numbers or numbers not in {"1", "1.0"}
    return f"{numbers} {'recámaras' if plural else 'recámara'}"


def _spanish_bedrooms(source: dict) -> str | None:
    """Spanish bedroom phrase, e.g. ``1 recámara`` / ``2-3 recámaras``.

    When the inventory also has studios, they are named alongside the bedroom
    range rather than dropped.
    """
    numbers = _spanish_bedroom_numbers(source)
    if not numbers:
        return None
    phrase = _spanish_bedroom_phrase(numbers)
    studio = _spanish_studio_word(str(source.get("unit_types") or ""))
    if studio:
        return f"{studio.lower()} y {phrase}"
    return phrase


def _spanish_count(value, singular: str, plural: str) -> str | None:
    rendered = _num(value)
    if rendered is None:
        return None
    return f"{rendered} {singular if rendered in {'1', '1.0'} else plural}"


# The class of property a source names for its inventory. Two classes in
# `unit_types` mean the subject is a mixed development ("3-bedroom houses, 9
# apartments"), which is described as such rather than as one of its classes.
_UNIT_CLASS_WORDS = (
    ("houses", (r"houses?", r"casas?")),
    ("villas", (r"villas?",)),
    ("townhouses", (r"town\s?houses?", r"casas?\s+adosadas?")),
    ("penthouses", (r"penthouses?", r"penthouses?\s+units?")),
    ("apartments", (r"apartments?", r"apartamentos?", r"departamentos?", r"condos?",
                    r"departments?", r"flats?")),
    ("studios", (r"studios?", r"estudios?", r"lofts?")),
    ("lots", (r"\blots?\b", r"terrenos?", r"\bland\b")),
)
# The catalog's own property-type label, as a class. `PROPERTY_TYPE_LABELS` is the
# singular vocabulary of the SEO title and is not reused here: its absence must not
# fall back to "departamento", which is how akasha — a development of houses and
# apartments — was published as an apartment (2026-12-13).
_PROPERTY_TYPE_CLASS = {
    "condo": "apartments", "condos": "apartments", "apartment": "apartments",
    "apartments": "apartments", "departamento": "apartments",
    "departamentos": "apartments", "flat": "apartments",
    "house": "houses", "houses": "houses", "casa": "houses", "casas": "houses",
    "villa": "villas", "villas": "villas",
    "townhouse": "townhouses", "townhouses": "townhouses",
    "casa adosada": "townhouses", "casas adosadas": "townhouses",
    "penthouse": "penthouses", "penthouses": "penthouses",
    "studio": "studios", "studios": "studios", "estudio": "studios",
    "loft": "studios", "lofts": "studios",
    "lot": "lots", "lots": "lots", "land": "lots", "terreno": "lots",
    "terrenos": "lots",
}
# Plural for a development, singular for a unit: the meta states the inventory a
# buyer searches for ("departamentos de 1 a 3 recámaras") but one unit is one unit.
_CLASS_LABELS = {
    "apartments": ("departamentos", "departamento"),
    "houses": ("casas", "casa"),
    "villas": ("villas", "villa"),
    "townhouses": ("casas adosadas", "casa adosada"),
    "penthouses": ("penthouses", "penthouse"),
    "studios": ("estudios", "estudio"),
    "lots": ("terrenos", "terreno"),
}


# A delivery the catalog states as already done. "Entrega inmediata" is a claim about
# the building, not a sales mode, so it is published only when this field says so.
_READY_DELIVERY_RE = re.compile(
    r"(?i)\b(?:inmediat[ao]s?|ready|immediate|entregad[ao]|terminad[ao]|"
    r"concluid[ao]|complet(?:ed|o|a)|list[ao]\s+para\s+(?:entregar|habitar))\b"
)


def _spanish_subject_class(source: dict, dev: dict) -> str | None:
    """The one class of property this subject is, or ``None`` when it is mixed.

    The source's own inventory statement decides first; the catalog label is the
    fallback only when the source names no class at all.
    """
    unit_types = str(source.get("unit_types") or "")
    classes = {
        key for key, patterns in _UNIT_CLASS_WORDS
        if any(re.search(pattern, unit_types, re.I) for pattern in patterns)
    }
    if classes == {"studios"} and wix_content._seo_bedroom_label(
            unit_types, source.get("bedrooms_min"), source.get("bedrooms_max")):
        # Studios sold beside 1- and 2-bedroom units are apartments, not an
        # all-studio development; the meta still names the studio layout.
        classes = set()
    if len(classes) == 1:
        return classes.pop()
    if len(classes) > 1:
        return None
    for value in (source.get("property_type"), dev.get("property_type")):
        key = _PROPERTY_TYPE_CLASS.get(str(value or "").strip().casefold())
        if key:
            return key
    return None


def _spanish_typology(source: dict, dev: dict, *, unit: bool) -> str:
    """The subject word: ``departamentos``, ``casas``, ``desarrollo residencial``."""
    subject_class = _spanish_subject_class(source, dev)
    if subject_class:
        plural, singular = _CLASS_LABELS[subject_class]
        return singular if unit else plural
    # A mixed or unknown inventory is a development; a unit whose class the source
    # never names states no class rather than inheriting one from its neighbours.
    return "" if unit else "desarrollo residencial"


def _spanish_bedrooms_range(source: dict) -> str | None:
    """The typology summary in Spanish: ``1 a 3 recámaras`` / ``2 recámaras``."""
    numbers = _spanish_bedroom_numbers(source)
    if not numbers:
        return None
    low, _, high = numbers.partition("-")
    if high:
        phrase = f"{low} a {high} recámaras"
    else:
        phrase = f"{low} {'recámaras' if low not in {'1', '1.0'} else 'recámara'}"
    studio = _spanish_studio_word(str(source.get("unit_types") or ""))
    if studio:
        return f"{studio.lower()} y {phrase}"
    return phrase


def _spanish_area_fact(source: dict, subject_class: str | None) -> str | None:
    """The area **range** the subject covers, never one unit's measurement."""
    if subject_class == "lots":
        low, high, suffix = (source.get("lot_area_m2_min"),
                             source.get("lot_area_m2_max"), " m² de terreno")
    else:
        low, high, suffix = (source.get("size_m2_min"),
                             source.get("size_m2_max"), " m²")
    low_text, high_text = _num(low), _num(high)
    if low_text and high_text and low_text != high_text:
        return f"{low_text} a {high_text}{suffix}"
    single = low_text or high_text
    return f"{single}{suffix}" if single else None


def _spanish_delivery_phrase(source: dict, dev: dict) -> str:
    """How the property is sold and delivered: ``preventa``, ``reventa``, ``entrega inmediata``.

    "Preventa", "Reventa" and "Renta" name how the property is sold — the site's own
    class of listing, which the English meta states too — so they are published as
    the class states them. "Entrega inmediata" is a claim about the building, and the
    copy gate refuses it unless a source states a delivery or construction status:
    idilik's catalog delivery field dates it to a month the evidence never mentions,
    and the claim was refused (2026-12-13). It is therefore published only when the
    delivery field says the property is delivered, and a presale never states it.
    """
    label = LISTING_TYPE_LABELS.get(
        str(source.get("listing_type") or "").strip().casefold(), "",
    ).lower()
    if label != "entrega inmediata":
        return label
    delivery = str(dev.get("delivery") or source.get("delivery") or "").strip()
    return "entrega inmediata" if _READY_DELIVERY_RE.search(delivery) else ""


def _spanish_seo_title(source: dict, dev: dict) -> str:
    name = str(source.get("development_name") or "").strip()
    city = str(source.get("city") or "").strip()
    beds = _spanish_bedrooms(source)
    named_type = wix_content._named_property_type(
        str(source.get("unit_types") or ""))
    named_spanish = {
        "Villa": "Villa", "House": "Casa", "Townhouse": "Casa adosada",
        "Penthouse": "Penthouse", "Loft": "Loft",
    }.get(named_type)
    kind = named_spanish or PROPERTY_TYPE_LABELS.get(
        str(dev.get("property_type") or "").strip().casefold(), "",
    )
    if kind and beds:
        middle = f"{kind} de {beds}"
    else:
        middle = kind or beds or ""
    place = f"en {city}" if city else ""
    tail = " ".join(part for part in (middle, place) if part)
    candidate = f"{name} | {tail}".strip(" |") if tail else name
    if len(candidate) <= SEO_TITLE_MAX_CHARS:
        return candidate
    tail = " ".join(part for part in (kind, place) if part)
    candidate = f"{name} | {tail}".strip(" |") if tail else name
    if len(candidate) <= SEO_TITLE_MAX_CHARS:
        return candidate
    return candidate[:SEO_TITLE_MAX_CHARS].rstrip(" -|,")


def _spanish_seo_meta(source: dict, dev: dict, price: str | None, *,
                      subject_kind: str | None = None) -> str:
    """The Spanish meta description, scoped to the subject the listing is.

    Same facts as the English meta — who the subject is, where it is, what its
    inventory is, how big it is and how it is delivered — stated for *this*
    subject. A development states the range its typologies cover and the delivery
    it carries; it never borrows one unit's area, bathroom count or price, and it
    is never called an apartment it is not. That substitution is what refused 33
    publications on 2026-12-13 (akasha, idilik-residences, ixuh): a minimum area
    read as the whole development's, and "entrega inmediata" claimed for a
    delivery the source dates to December 2025. A unit *is* its own area and
    price, so its subject states them.
    """
    name = str(source.get("development_name") or "").strip()
    city = str(source.get("city") or source.get("region") or "").strip()
    unit = str(subject_kind or dev.get("subject_kind") or "").strip().casefold() == "unit"
    subject_class = _spanish_subject_class(source, dev)
    typology = _spanish_typology(source, dev, unit=unit)
    bedrooms = None if subject_class == "lots" else _spanish_bedrooms_range(source)
    status = _spanish_delivery_phrase(source, dev)
    area = _spanish_area_fact(source, subject_class)

    def build(*, with_area: bool = True, with_bedrooms: bool = True,
              with_status: bool = True, with_price: bool = True) -> str:
        noun = typology
        if with_bedrooms and bedrooms and typology:
            noun = f"{typology} de {bedrooms}"
        elif with_bedrooms and bedrooms:
            noun = bedrooms
        place = f"{noun} en {city}".strip() if city else noun
        opening = f"{name}, {place}" if place else name
        if with_status and status:
            opening = f"{opening}, {status}" if opening else status
        facts = [area] if with_area and area else []
        value = f"{opening}: {', '.join(facts)}" if facts else opening
        if with_price and price:
            value = f"{value}. {price}" if value else price
        value += "."
        # The column is TEXT: a source value that carries markup is published as
        # the words it contains, not as the markup.
        return " ".join(re.sub(r"<[^>]*>", "", value).split())

    value = build()
    # Lower-priority facts go first; the cap is never met by cutting a figure in
    # half, and the price is the last thing dropped.
    for options in ({"with_area": False},
                    {"with_area": False, "with_bedrooms": False},
                    {"with_area": False, "with_bedrooms": False, "with_status": False},
                    {"with_area": False, "with_bedrooms": False, "with_status": False,
                     "with_price": False}):
        if len(value) <= META_MAX_CHARS:
            break
        value = build(**options)
    return value[:META_MAX_CHARS - 1].rstrip(" ,;:.") + "."


def _currency_mentions(html: str, structured: dict) -> str:
    """Convert MXN prose for a development, keep it for a unit.

    A unit's asking price is stated in the currency the operator or the sheet
    gives; rewriting it to USD would make the copy contradict the delivered
    price field (the whole page must state one currency for one fact).
    """
    if str(structured.get("subject_kind") or "") == "unit":
        return html
    return wix_content._convert_mxn_mentions(html)


def _listing_price(dev: dict, payload: dict) -> str | None:
    """The price sentence the Spanish copy carries, matching the English item."""
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    if wix_content.is_rental_listing(dev, structured):
        price = rental_listing.format_monthly_rent(structured.get("rental_price"))
        return f"Renta mensual: {price}" if price else None
    # Mirror build_fields so the Spanish price matches the English item.
    price = str(
        wix_content.listed_price_display(structured)
        or structured.get("price_range")
        or development.get("price_range")
        or ""
    ).strip() or None
    return re.sub(r"(?i)^from\s+", "Desde ", price) if price else None


def _section_writer(generate):
    """The one-prompt callable a section writer calls, with its answer checked.

    `_generate` already refuses an empty or truncated answer. An injected callable (tests, a
    benchmark) can answer anything, so a non-text answer is the same writer failure instead of an
    `AttributeError` deep inside the HTML cleanup.
    """
    writer = generate or _generate

    def call(prompt: str) -> str:
        value = writer(prompt)
        if not isinstance(value, str) or not value.strip():
            raise WixTranslationError("the Spanish writer returned no text for a section")
        return value

    return call


def generate_block(block: str, dev: dict, payload: dict, *, generate=None,
                   english_block: str | None = None) -> str:
    """One Spanish block, written by the section writer that already owns it.

    A block the bundle does not carry cannot be *repaired*: there is no rejected
    text to correct. It is written once here by the same section writer the
    bundle generator uses, and the copy gate then judges it with the same
    acceptance checks as a repair. `english_block` is the approved English block
    of the same section, passed as a meaning reference when a Spanish repair was
    rejected or still failed its re-check. `generate` is the injectable one-prompt
    model callable; `None` uses this module's writer, so the gate and production
    share one prompt per section.
    """
    key = block[len(LOCALE) + 1:] if block.startswith(LOCALE + ".") else block
    source = wix_content.legacy_source_payload(dev, payload)
    structured = payload.get("structured") or {}
    price = _listing_price(dev, payload)
    if key == "seo_title":
        return _spanish_seo_title(source, dev)
    if key == "meta_description":
        return _spanish_seo_meta(
            source, dev, price,
            subject_kind=structured.get("subject_kind") or dev.get("subject_kind"),
        )
    generate = _section_writer(generate)
    name, city = source["development_name"], source["city"]
    summary = source["summary"] or source["details"]
    details = source["details"] or summary
    listing_type = extract_info.resolve_listing_type(source.get("listing_type"))
    reference = str(english_block or "").strip()
    amenities_withheld = wix_content._amenities_withheld(
        structured=structured, payload=payload,
        dev_slug=(dev.get("slug") or payload.get("dev_slug")
                  or source.get("dev_slug")))
    if key == "intro_html":
        value = wix_content.add_paragraph_spacing(
            wix_content.strip_investment_analysis_html(
                wix_content._clean_html(
                    _spanish_intro(name, city, summary, listing_type,
                                   generate=generate, reference=reference),
                    centered=True,
                )
            )
        )
    elif key == "description_html":
        value = wix_content.add_paragraph_spacing(
            wix_content.strip_investment_analysis_html(
                wix_content._clean_html(
                    _spanish_description(name, city, details, listing_type,
                                         supported_facts=_approved_figures(source),
                                         generate=generate, reference=reference,
                                         amenities_withheld=amenities_withheld),
                )
            )
        )
    elif key == "amenities_html":
        amenity_source = (
            wix_content._amenities_na_block(name, spanish=True)
            if amenities_withheld else
            _spanish_amenities(name, source.get("amenities_list") or [], details,
                               generate=generate, reference=reference)
        )
        value = _currency_mentions(
            wix_content.strip_investment_analysis_html(
                wix_content._clean_html(amenity_source)
            ), structured)
        # The specs section is typed facts, appended after the prose exactly as
        # `generate_spanish_content` builds the full block.
        specs = _spanish_specs_section(source, payload, price)
        return f"{value}{specs}" if specs else value
    else:
        return ""
    return _currency_mentions(value, structured)


def generate_spanish_content(dev: dict, payload: dict) -> dict:
    """Generate the Spanish copy for one listing from MCP source data."""
    source = wix_content.legacy_source_payload(dev, payload)
    name, city = source["development_name"], source["city"]
    summary = source["summary"] or source["details"]
    details = source["details"] or summary
    if not str(details).strip():
        raise WixTranslationError(
            "No shareable source text is available for Spanish copy; "
            "refusing to invent listing content"
        )
    listing_type = extract_info.resolve_listing_type(source.get("listing_type"))
    if listing_type not in {"Resale", "Presale", "ForSale", "Rental"}:
        raise WixTranslationError(
            "Only sale or rental listings can be translated; this listing is "
            f"{listing_type or 'unclassified'}"
        )

    structured = payload.get("structured") or {}
    price = _listing_price(dev, payload)
    amenities_withheld = wix_content._amenities_withheld(
        structured=structured, payload=payload,
        dev_slug=(dev.get("slug") or payload.get("dev_slug")
                  or source.get("dev_slug")))

    intro = _currency_mentions(wix_content.add_paragraph_spacing(
        wix_content.strip_investment_analysis_html(
            wix_content._clean_html(
                _spanish_intro(name, city, summary, listing_type), centered=True,
            )
        )
    ), structured)
    description = _currency_mentions(wix_content.add_paragraph_spacing(
        wix_content.strip_investment_analysis_html(
            wix_content._clean_html(
                _spanish_description(name, city, details, listing_type,
                                     supported_facts=_approved_figures(source),
                                     amenities_withheld=amenities_withheld),
            )
        )
    ), structured)
    amenity_source = (
        wix_content._amenities_na_block(name, spanish=True)
        if amenities_withheld else
        _spanish_amenities(name, source.get("amenities_list") or [], details)
    )
    amenities = _currency_mentions(
        wix_content.strip_investment_analysis_html(
            wix_content._clean_html(amenity_source)
        ), structured
    )
    if not all(str(value or "").strip() for value in (intro, description, amenities)):
        # The writer refuses empty and truncated answers itself, so reaching this
        # means the cleanup stripped a section to nothing (e.g. only disallowed
        # markup came back). Keep it distinct from the writer/budget message so
        # a transport failure is never reported as missing source copy.
        raise WixTranslationError(
            "Spanish copy was empty after HTML cleanup; refusing to store a "
            "listing with a missing section"
        )
    description = wix_content._drop_duplicate_opening_heading(intro, description)
    specs = _spanish_specs_section(source, payload, price)
    if specs:
        amenities = f"{amenities}{specs}"

    return {
        "seo_title": _spanish_seo_title(source, dev),
        "meta_description": _spanish_seo_meta(
            source, dev, price,
            subject_kind=structured.get("subject_kind") or dev.get("subject_kind"),
        ),
        "intro_html": intro,
        "description_html": description,
        "amenities_html": amenities,
        "price_display": price,
        "source_hash": source["source_hash"],
        "writer_version": WRITER_VERSION,
    }


def get_or_generate(dev: dict, payload: dict, *,
                    generated: dict | None = None) -> dict:
    """Return cached Spanish copy, generating it when the source changed."""
    generated = (
        generated if isinstance(generated, dict)
        else wix_content.get_or_generate(dev, payload)
    )
    cached = generated.get("es")
    if isinstance(cached, dict) and cached.get("writer_version") == WRITER_VERSION:
        return cached
    content = generate_spanish_content(dev, payload)
    merged = dict(generated)
    merged["es"] = content
    db.save_wix_content_cache(
        dev["slug"],
        generated.get("source_hash") or wix_content._source_hash(dev, payload),
        merged,
    )
    return content


# ── field mapping ──────────────────────────────────────────────────────────

def _spanish_listing_type(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return LISTING_TYPE_LABELS.get(text.casefold(), text)


def _spanish_category(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return CATEGORY_LABELS.get(text.casefold(), text)


def _spanish_price(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return re.sub(r"(?i)^from\s+", "Desde ", text)


def translation_target(target: str | None = None) -> str:
    """Which collection's field names the Spanish values are keyed by.

    `wix_service.listing_field_map()` picks the same way: the Headless project's
    `Listings` collection when one is configured, the retired Editor `Recipes`
    collection only as the legacy fallback.
    """
    if target in {"headless", "editor"}:
        return target
    return "headless" if config.WIX_HEADLESS_ENABLED else "editor"


def _target_field_types(target: str, schema=None) -> dict[str, str]:
    """The field keys (and types) the target collection can receive.

    ``schema`` narrows this to a live collection read: a mapping of field key to
    Wix type, or any iterable of keys. A field the collection does not have is not
    produced — writing a translation-content value for a key that is not a field
    of the schema stores nothing usable and hides the mismatch.
    """
    declared = LISTINGS_FIELDS if target == "headless" else RECIPES_FIELDS
    if schema is None:
        return dict(declared)
    if isinstance(schema, dict):
        return {
            str(key): str(value.get("type") if isinstance(value, dict) else value)
            for key, value in schema.items()
        }
    return {str(key): declared.get(str(key), "") for key in schema}


def _plain(value: str) -> str:
    """The same words as plain text: Wix stores a TEXT column verbatim."""
    text = re.sub(r"(?i)</(?:p|div|h[1-6]|li|ul|ol)>", " ", str(value or ""))
    text = re.sub(r"(?i)<br\s*/?>", " ", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _typed_value(key: str, value: str, types: dict[str, str]) -> str:
    """The value shaped for the field it lands in: no HTML where the schema says text."""
    text = str(value or "")
    if types.get(key, "").upper() in RICH_TEXT_TYPES:
        return text.strip()
    return _plain(text)


def _listings_values(fields: dict, generated: dict, *, source: dict) -> dict[str, str]:
    """Spanish values keyed by the Headless `Listings` collection's own fields.

    ``description`` holds the whole Spanish body — description and amenities —
    because `Listings` has one rich-text body column and the English item puts the
    same two sections there. ``notice``/``warning`` are not re-worded: the row
    already carries their Spanish form (`noticeEs`, written by the freshness
    module; `warningEs`, read straight off the collection by the site), so English
    copy is never copied into the Spanish locale and no notice is invented.
    """
    english = {key: value for key, value in (fields or {}).items()
               if isinstance(value, str)}
    spanish: dict[str, str] = {}

    name = english.get("title")
    if name:
        spanish["title"] = name
    intro = generated.get("intro_html")
    if intro:
        # The English `summary` is the intro as plain text with the same cap.
        spanish["summary"] = _plain(intro)[:600]
    meta = generated.get("meta_description")
    if meta:
        spanish["metaDescription"] = meta
    body = "".join(
        str(generated.get(key) or "")
        for key in ("description_html", "amenities_html")
    )
    if body.strip():
        spanish["description"] = body
    price_note = generated.get("price_display") or english.get("priceNote")
    if price_note:
        spanish["priceNote"] = _spanish_price(price_note) or ""
    if english.get("noticeEs"):
        spanish["notice"] = english["noticeEs"]
    if english.get("warningEs"):
        spanish["warning"] = english["warningEs"]
    return {key: value for key, value in spanish.items() if str(value).strip()}


def _recipes_values(fields: dict, generated: dict, *, source: dict) -> dict[str, str]:
    """The legacy Editor `Recipes` values, unchanged by the Headless repointing."""
    english = {key: value for key, value in (fields or {}).items()
               if isinstance(value, str)}
    spanish: dict[str, str] = {}

    name = english.get("title")
    if name:
        spanish["title"] = name
        spanish["title1"] = (
            f'<p class="font_8"><strong>{html.escape(name)}</strong></p>'
        )
    location = str(source.get("city") or "").strip()
    if name:
        spanish["title12"] = f"{name} - {location}" if location else name
    if generated.get("seo_title"):
        spanish["title2"] = generated["seo_title"]
    if generated.get("intro_html"):
        spanish["shortDescription"] = generated["intro_html"]
    if generated.get("meta_description"):
        spanish["shortDescription1"] = generated["meta_description"]
        spanish["metaDescription"] = generated["meta_description"]
    if generated.get("description_html"):
        spanish["introduction2"] = generated["description_html"]
    if generated.get("amenities_html"):
        spanish["introduction22"] = generated["amenities_html"]

    listing_type = _spanish_listing_type(english.get("type"))
    if listing_type:
        spanish["type"] = listing_type
    bedrooms = english.get("bed")
    if bedrooms:
        spanish["bed"] = "Estudio" if bedrooms.strip().casefold() == "studio" else bedrooms
    if english.get("bath"):
        spanish["bath"] = english["bath"]
    price = _spanish_price(english.get("price") or generated.get("price_display"))
    if price:
        spanish["price"] = price
        spanish["priceRange"] = price
    category = _spanish_category(english.get("category"))
    if category:
        spanish["category"] = category
    for key in ("availability", "priceDetail"):
        if english.get(key):
            spanish[key] = english[key]
    return {key: value for key, value in spanish.items() if str(value).strip()}


def translation_fields(fields: dict, generated: dict, *,
                       source: dict | None = None,
                       target: str | None = None,
                       schema=None) -> dict[str, str]:
    """Map the English Wix field set to Spanish translation-content values.

    ``fields`` is the English CMS payload keyed by Wix field name, so typed,
    language-neutral values (bedrooms, price, area) are carried across unchanged
    instead of being recomputed and risking a mismatch with the English item.

    The output is keyed by the field names of ``target``'s collection — the
    Headless `Listings` collection by default, selected exactly as
    ``wix_service.listing_field_map()`` selects it. ``schema`` narrows the result
    to the fields a live collection actually declares, and its types decide
    whether a value keeps its HTML.
    """
    generated = generated or {}
    source = source or {}
    target = translation_target(target)
    types = _target_field_types(target, schema)
    builder = _listings_values if target == "headless" else _recipes_values
    values = builder(fields, generated, source=source)
    shaped = ((key, _typed_value(key, value, types)) for key, value in values.items())
    return {key: value for key, value in shaped if key in types and str(value).strip()}


def sync_translation(dev: dict, payload: dict, item_id: str, *,
                     fields: dict | None = None,
                     content: dict | None = None) -> dict:
    """Write the Spanish translation content for one Wix CMS item."""
    if not item_id:
        raise WixTranslationError("a Wix item id is required for translation")
    content = content if isinstance(content, dict) else get_or_generate(dev, payload)
    if fields is None:
        from . import wix_service  # local import: wix_service imports this module
        english = wix_content.get_or_generate(dev, payload)
        fields = wix_service.build_fields(
            dev, payload, generated_content=english,
        )
    source = wix_content.legacy_source_payload(dev, payload)
    values = translation_fields(fields, content, source=source)
    if not values:
        raise WixTranslationError("no Spanish fields were mapped for this listing")
    stored = write_content(item_id, values)
    verified = (stored.get("fields") or {})
    missing = [key for key in values if not (verified.get(key) or {}).get("textValue")]
    if missing:
        raise WixTranslationError(
            "Wix did not store the Spanish copy for: " + ", ".join(sorted(missing))
        )
    return {
        "status": "succeeded",
        "locale": LOCALE,
        "content_id": stored.get("id"),
        "publish_status": stored.get("publishStatus"),
        "fields_written": len(values),
        "fields": sorted(values),
    }
