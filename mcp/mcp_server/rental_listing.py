# -*- coding: utf-8 -*-
"""Rental-only source helpers shared by the Drive-to-Wix import script."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from . import catalog, drive, extract_info

_DRIVE_FOLDER_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


_RENT_MARKER = re.compile(
    r"(?i)\b(?:rent(?:al|ing)?|renta(?:r|s)?|alquiler|arrendamiento)\b"
)
_RENT_PRICE_LABEL = re.compile(
    r"(?i)\b(?:price|price\s+range|monthly\s+rate|rental\s+rate|rental\s+price|"
    r"precio|rango\s+de\s+precios|tarifa)\b"
)
_RENT_COST_LABEL = re.compile(
    r"(?i)\b(?:hoa|maintenance|property\s+tax|predial|water|utilities|deposit|"
    r"security\s+deposit|cleaning\s+fee|fee|cuota|mantenimiento|impuesto|agua)\b"
)
_NON_RENT_AMOUNT_CONTEXT = re.compile(
    r"(?i)\b(?:parking|estacionamiento|unassigned\s+spaces?|"
    r"spaces?|lugares|bedrooms?|rec[aá]maras?|bathrooms?|baths?|"
    r"lavadoras?|secadoras?|washers?|dryers?)\b"
)
_MONTH_MARKER = re.compile(
    r"(?i)\b(?:monthly|per\s+month|month(?:ly)?|mensual(?:es)?|por\s+mes|al\s+mes|mes)\b|"
    r"/(?:mo|month|mes)\b"
)
_OTHER_PERIOD = re.compile(
    r"(?i)\b(?:nightly|per\s+night|night|daily|per\s+day|weekly|per\s+week|"
    r"annual(?:ly)?|per\s+year|yearly|por\s+noche|por\s+dia|por\s+semana|"
    r"anual(?:es)?|por\s+ano)\b|/(?:night|day|week|year|ano)\b"
)
_SALE_MARKER = re.compile(
    r"(?i)\b(?:for\s+sale|sale\s+price|purchase\s+price|asking\s+price|"
    r"precio\s+de\s+venta|en\s+venta|precio\s+de\s+compra)\b"
)
_RENTAL_TERM_NUMBER = re.compile(
    r"(?i)\b(?:lease|rental|contract)\s+term\b|"
    r"\b\d+[- ]month\s+(?:lease|rental|contract)\b|"
    r"\b(?:plazo|contrato)\s+(?:de\s+)?\d+\s+mes(?:es)?\b"
)
_MONEY = re.compile(
    r"(?i)(?:(?P<prefix>US\s*DOLLARS?|USD|MXN|MX\$|CAD|EUR|GBP|M\.?N\.?|[$€£])\s*(?:[$€£]\s*)?)?"
    r"(?P<amount>\d{1,3}(?:[,.\s]\d{3})+(?:[,.]\d{1,2})?|\d+(?:[,.]\d{1,2})?)"
    r"(?:\s*(?P<suffix>USD|MXN|CAD|EUR|GBP|PESOS?|DOLLARS?|DOLARES?))?"
)
_CURRENCY_ALIASES = {
    "USD": "USD", "US DOLLAR": "USD", "US DOLLARS": "USD", "DOLLAR": "USD",
    "DOLLARS": "USD", "DOLARES": "USD", "MXN": "MXN", "MX$": "MXN",
    "M.N.": "MXN", "MN": "MXN", "PESO": "MXN", "PESOS": "MXN",
    "CAD": "CAD", "EUR": "EUR", "GBP": "GBP",
}
_TEXT_DOC_TYPES = {
    "brochure", "price_list", "availability_map", "financing_plan",
    "technical_specs", "finishes_list", "master_plan", "promo", "other",
}
_KNOWN_CITIES = (
    "Playa del Carmen", "Puerto Aventuras", "Puerto Morelos", "Isla Mujeres",
    "Cancun", "Tulum", "Cozumel", "Bacalar", "Akumal", "Mahahual",
    "Holbox", "Chemuyil", "Xpu-Ha",
)
_GOOGLE_MAP_HOSTS = {
    "maps.app.goo.gl", "goo.gl", "google.com", "www.google.com", "maps.google.com",
}
_GOOGLE_SHORT_HOSTS = {"maps.app.goo.gl", "goo.gl"}
_COORDINATE_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_GOOGLE_DATA_COORDS = re.compile(
    rf"!3d({_COORDINATE_NUMBER})!4d({_COORDINATE_NUMBER})", re.I,
)
_COORD_PAIR = re.compile(
    rf"(?<![\d.])({_COORDINATE_NUMBER})\s*[,;]\s*({_COORDINATE_NUMBER})(?![\d.])",
)


def normalize_drive_folder_url(value: str) -> tuple[str, str]:
    """Expose the same strict Drive-folder-only URL contract used by intake."""
    value = (value or "").strip()
    if not value:
        raise ValueError("a Google Drive folder URL or ID is required")
    if "://" in value:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in {"drive.google.com", "docs.google.com"}:
            raise ValueError("use an HTTPS Google Drive folder URL")
        folder_id = drive.extract_folder_id(parsed.path)
        if not folder_id:
            raise ValueError("the Google Drive URL must point to a folder, not a file")
    else:
        folder_id = value
    if not _DRIVE_FOLDER_ID.fullmatch(folder_id):
        raise ValueError("the Drive folder ID is malformed; paste its folder URL")
    return folder_id, f"https://drive.google.com/drive/folders/{folder_id}"


def resolve_google_maps_url(value: str) -> dict:
    """Resolve a trusted Google Maps URL to its pinned coordinates.

    Short links are expanded using a redirect-only HEAD request; arbitrary
    hosts are rejected so this helper cannot be used to fetch internal URLs.
    """
    value = str(value or "").strip()
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _GOOGLE_MAP_HOSTS:
        raise ValueError("use an HTTPS Google Maps place or short URL")

    candidate = value
    decoded = unquote(unquote(candidate))
    match = _GOOGLE_DATA_COORDS.search(decoded) or _COORD_PAIR.search(decoded)
    if not match and host in _GOOGLE_SHORT_HOSTS:
        try:
            response = requests.head(value, allow_redirects=True, timeout=10)
            candidate = str(response.url or value)
        except requests.RequestException as exc:
            raise ValueError("could not resolve the Google Maps short URL") from exc
        final = urlparse(candidate)
        if final.scheme != "https" or (final.hostname or "").lower() not in _GOOGLE_MAP_HOSTS:
            raise ValueError("Google Maps short URL redirected outside Google Maps")
        decoded = unquote(unquote(candidate))
        match = _GOOGLE_DATA_COORDS.search(decoded) or _COORD_PAIR.search(decoded)
    if not match:
        raise ValueError("the Google Maps URL does not contain a pinned latitude/longitude")
    try:
        latitude, longitude = float(match.group(1)), float(match.group(2))
    except (TypeError, ValueError) as exc:
        raise ValueError("Google Maps URL contains invalid coordinates") from exc
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("Google Maps URL contains coordinates outside valid bounds")
    return {"url": value, "resolved_url": candidate,
            "latitude": latitude, "longitude": longitude}


def parse_amount(value: str) -> Decimal | None:
    """Parse common US/Mexican thousands and decimal separators."""
    raw = re.sub(r"\s+", "", value or "")
    if not raw:
        return None
    if "," in raw and "." in raw:
        # The last separator is decimal only when it has one or two trailing
        # digits; otherwise separators are grouping marks.
        last = max(raw.rfind(","), raw.rfind("."))
        tail = raw[last + 1:]
        if len(tail) in (1, 2):
            normalized = re.sub(r"[,.]", "", raw[:last]) + "." + tail
        else:
            normalized = re.sub(r"[,.]", "", raw)
    elif "," in raw or "." in raw:
        sep = "," if "," in raw else "."
        left, right = raw.rsplit(sep, 1)
        if len(right) == 3:
            normalized = left + right
        elif len(right) in (1, 2):
            normalized = left.replace(sep, "") + "." + right
        else:
            normalized = raw.replace(sep, "")
    else:
        normalized = raw
    try:
        amount = Decimal(normalized)
    except InvalidOperation:
        return None
    return amount if amount > 0 else None


def _currency_for_match(match: re.Match, context: str) -> str | None:
    prefix = re.sub(r"\s+", " ", (match.group("prefix") or "").upper()).strip()
    suffix = re.sub(r"\s+", " ", (match.group("suffix") or "").upper()).strip()
    code = _CURRENCY_ALIASES.get(suffix) or _CURRENCY_ALIASES.get(prefix)
    if code:
        return code
    # A naked dollar symbol is ambiguous in a Mexican rental market. Only use
    # it when the same source sentence explicitly identifies the currency.
    upper = re.sub(r"\s+", " ", context.upper())
    for token, currency in (("USD", "USD"), ("US DOLLAR", "USD"),
                            ("MXN", "MXN"), ("PESO", "MXN"),
                            ("CAD", "CAD"), ("EUR", "EUR"), ("GBP", "GBP")):
        if re.search(rf"(?<![A-Z0-9]){re.escape(token)}(?![A-Z0-9])", upper):
            return currency
    return None


def _lines_with_context(text: str):
    lines = [" ".join(line.split()) for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        lines = [" ".join((text or "").split())]
    for index, line in enumerate(lines):
        context_lines = lines[max(0, index - 1):min(len(lines), index + 2)]
        yield line, "\n".join(context_lines)


def extract_monthly_rent(documents: list[dict]) -> dict:
    """Find a source-quoted rent amount for one rental, refusing sale/nightly data.

    The rental importer presents rent monthly, per the user's contract. Sources
    that explicitly state a different interval (night/week/year) are excluded;
    a rent line without an interval is treated as monthly because this is the
    rental-listing workflow. Currency is never inferred from a bare ``$``.
    Conflicting monthly amounts are a stop condition rather than a guess.
    """
    observations = []
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        if catalog.effective_document_type(doc.get("dev_slug") or "", doc) not in _TEXT_DOC_TYPES:
            # Callers generally pass rows whose types were already reviewed.
            # No unsupported or developer-profile file can set rental price.
            continue
        text_path = doc.get("text_path")
        if not text_path:
            continue
        try:
            raw_text = Path(text_path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        public_text = extract_info.public_document_text(raw_text)
        rental_document = bool(
            _RENT_MARKER.search(doc.get("drive_name") or "")
            or _RENT_MARKER.search(public_text)
        )
        for line, context in _lines_with_context(public_text):
            money_matches = list(_MONEY.finditer(line))
            if (_NON_RENT_AMOUNT_CONTEXT.search(line)
                    and not _RENT_PRICE_LABEL.search(line)):
                continue
            # A month count on a rental/lease-term line is a duration, not a
            # rent amount (e.g. "6-month rental term"). It must not inherit
            # MXN from the adjacent monthly-rate line.
            if _RENTAL_TERM_NUMBER.search(line) and not _RENT_PRICE_LABEL.search(line):
                continue
            direct_rent_context = bool(_RENT_MARKER.search(context))
            monthly_price_context = bool(
                rental_document and _MONTH_MARKER.search(line)
                and (_RENT_PRICE_LABEL.search(line)
                     or any(match.group("prefix") or match.group("suffix")
                            for match in money_matches))
            )
            if not direct_rent_context and not monthly_price_context:
                continue
            if _RENT_COST_LABEL.match(line):
                continue
            month_in_context = bool(_MONTH_MARKER.search(context))
            other_period_on_line = bool(_OTHER_PERIOD.search(line))
            other_period_in_context_only = bool(_OTHER_PERIOD.search(context)) and not month_in_context
            if other_period_on_line or other_period_in_context_only:
                continue
            if _SALE_MARKER.search(line):
                continue
            if not money_matches:
                continue
            is_explicit_range = (
                len(money_matches) == 2
                and bool(re.search(r"(?i)\b(?:to|through|a|hasta)\b|[-–—]",
                                   line[money_matches[0].end():money_matches[1].start()]))
            )
            if is_explicit_range:
                first, second = money_matches
                first_amount, second_amount = (
                    parse_amount(first.group("amount")),
                    parse_amount(second.group("amount")),
                )
                first_currency = _currency_for_match(first, context)
                second_currency = _currency_for_match(second, context)
                if (first_amount and second_amount and first_currency
                        and first_currency == second_currency):
                    observations.append({
                        "amount": min(first_amount, second_amount),
                        "amount_max": max(first_amount, second_amount),
                        "currency": first_currency,
                        "period": "month",
                        "period_basis": "source" if month_in_context
                        else "rental_workflow_monthly_convention",
                        "source_quote": (line if _RENT_MARKER.search(line)
                                         or _MONTH_MARKER.search(line) else context)[:500],
                        "source_document": doc.get("drive_name") or "source document",
                        "source_id": doc.get("drive_file_id"),
                    })
                continue
            # On a source line such as "2 bedrooms — Monthly rent: MXN 25,000",
            # do not mistake the bedroom count for the rent. Prefer currency-
            # marked amounts; when currency is on a neighboring line, use the
            # largest numeric amount on the explicitly rent-marked line.
            marked = [match for match in money_matches
                      if match.group("prefix") or match.group("suffix")]
            if marked:
                money_matches = marked
            elif len(money_matches) > 1:
                if not _RENT_MARKER.search(line):
                    continue
                money_matches = [max(
                    money_matches,
                    key=lambda match: parse_amount(match.group("amount")) or Decimal(0),
                )]
            for match in money_matches:
                amount = parse_amount(match.group("amount"))
                currency = _currency_for_match(match, context)
                if amount is None or currency is None:
                    continue
                observations.append({
                    "amount": amount,
                    "currency": currency,
                    "period": "month",
                    "period_basis": "source" if month_in_context
                    else "rental_workflow_monthly_convention",
                    "source_quote": (line if _RENT_MARKER.search(line) or _MONTH_MARKER.search(line)
                                     else context)[:500],
                    "source_document": doc.get("drive_name") or "source document",
                    "source_id": doc.get("drive_file_id"),
                })

    # A repeated advertised starting amount and a more informative source range
    # are one fact when the single value is one endpoint of that range.
    ranges = [row for row in observations if row.get("amount_max") is not None]
    if ranges:
        range_keys = {(row["amount"], row["amount_max"], row["currency"]) for row in ranges}
        if len(range_keys) > 1:
            return {
                "status": "conflicting",
                "observations": [
                    {**row, "amount": float(row["amount"]),
                     "amount_max": float(row["amount_max"])} for row in ranges
                ],
            }
        lower, upper, range_currency = next(iter(range_keys))
        observations = [
            row for row in observations
            if row.get("amount_max") is not None
            or row["currency"] != range_currency
            or row["amount"] not in {lower, upper}
        ]

    unique = {}
    for observation in observations:
        key = (observation["amount"], observation.get("amount_max"), observation["currency"])
        unique.setdefault(key, observation)
    if not unique:
        return {"status": "unavailable", "observations": []}
    if len(unique) > 1:
        return {
            "status": "conflicting",
            "observations": [
                {**row, "amount": float(row["amount"]),
                 **({"amount_max": float(row["amount_max"])}
                    if row.get("amount_max") is not None else {})}
                for row in unique.values()
            ],
        }
    result = next(iter(unique.values()))
    result["amount"] = float(result["amount"])
    if result.get("amount_max") is not None:
        result["amount_max"] = float(result["amount_max"])
    result["status"] = "found"
    return result


def extract_rental_terms(documents: list[dict]) -> list[dict]:
    """Extract explicitly labeled rental terms with their source quotes."""
    patterns = (
        ("Lease term", re.compile(r"(?i)^\s*(?:lease\s+term|term|contrato)\s*[:\-]\s*(.+?)\s*$")),
        ("Pet policy", re.compile(
            r"(?i)^\s*(?:policies|policy|pets|mascotas)\s*[:\-]\s*(.+?)\s*$"
        )),
        ("Included costs/utilities", re.compile(
            r"(?i)^\s*(?:included|incluido|incluye)\s*[:\-]\s*(.+?)\s*$"
        )),
        ("Excluded costs/utilities", re.compile(
            r"(?i)^\s*(?:not\s+included|excluded|no\s+incluye|no\s+incluido)\s*[:\-]\s*(.+?)\s*$"
        )),
        ("Security deposit", re.compile(
            r"(?i)^\s*(?:security\s+)?deposit(?:o)?\s*[:\-]\s*(.+?)\s*$"
        )),
    )
    results = []
    seen = set()
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        if catalog.effective_document_type(doc.get("dev_slug") or "", doc) not in _TEXT_DOC_TYPES:
            continue
        text_path = doc.get("text_path")
        if not text_path:
            continue
        try:
            raw = Path(text_path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        public_text = extract_info.public_document_text(raw)
        lines = [" ".join(part.split()) for part in public_text.splitlines()]
        for index, line in enumerate(lines):
            if not line:
                continue
            for label, pattern in patterns:
                match = pattern.match(line)
                if not match:
                    continue
                source_key = doc.get("drive_file_id") or doc.get("drive_name")
                key = (source_key, label)
                # The public source may repeat the same term in a translated
                # section. Keep its first (usually English) copy per document,
                # but still retain conflicting observations from other files.
                if key in seen:
                    break
                continuation = ""
                if index + 1 < len(lines):
                    next_line = lines[index + 1]
                    if next_line and not re.match(
                        r"(?i)^\s*(?:[-•]|lease\s+term|term\s*:|contract\s*:|"
                        r"contrato\s*:|policies\s*:|price\s+range\s*:|rango\s+de\s+precios\s*:|"
                        r"included\s*:|not\s+included\s*:|included|not\s+included|incluido\s*:|no\s+incluido\s*:)",
                        next_line,
                    ):
                        continuation = next_line
                quote = (line + (" " + continuation if continuation else ""))[:500]
                value = " ".join((match.group(1) + (" " + continuation if continuation else "")).split())
                value = value.strip(" .;-")
                if not value or key in seen:
                    break
                seen.add(key)
                results.append({
                    "label": label, "value": value, "source_quote": quote,
                    "source_document": doc.get("drive_name") or "source document",
                    "source_id": doc.get("drive_file_id"),
                })
                break
    # Short social-style rental sheets often express terms as plain bullets
    # rather than field labels ("6-month rental term", "pet friendly", or
    # "tenant pays utilities"). Recover those explicit terms without treating
    # their numbers as rent or inventing a term the source omits.
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        if catalog.effective_document_type(doc.get("dev_slug") or "", doc) not in _TEXT_DOC_TYPES:
            continue
        text_path = doc.get("text_path")
        if not text_path:
            continue
        try:
            public_text = extract_info.public_document_text(
                Path(text_path).read_text(encoding="utf-8", errors="ignore"),
            )
        except OSError:
            continue
        source_key = doc.get("drive_file_id") or doc.get("drive_name")
        for line in (" ".join(part.split()) for part in public_text.splitlines()):
            if not line:
                continue
            normalized = re.sub(r"^[^A-Za-z0-9]+", "", line).strip()
            label = value = None
            duration = re.search(r"(?i)\b(\d+)\s*[- ]?(months?|mes(?:es)?)\b", normalized)
            if duration and re.search(
                r"(?i)\b(?:lease\s+term|rental\s+term|contrato|plazo)\b", normalized,
            ):
                count = int(duration.group(1))
                label, value = "Lease term", f"{count} month" + ("s" if count != 1 else "")
            elif re.match(r"(?i)^pet[- ]friendly\b", normalized):
                label, value = "Pet policy", "Pet friendly"
            elif re.search(
                r"(?i)\b(?:tenant\s+(?:pays|covers?)\s+(?:utilities|services)|"
                r"el\s+inquilino\s+cubre\s+(?:sus\s+)?servicios)\b", normalized,
            ):
                label, value = "Excluded costs/utilities", normalized
                tenant_costs = re.search(
                    r"(?i)(?:tenant\s+(?:pays|covers?)\s+(?:utilities|services)"
                    r"[^).]*|el\s+inquilino\s+cubre\s+(?:sus\s+)?servicios[^).]*)",
                    normalized,
                )
                if tenant_costs:
                    value = tenant_costs.group(0).strip(" -–—,.")
            else:
                included = re.search(r"(?i)\b(?:includes?|incluye)\b\s*(.+)$", normalized)
                if included and re.search(
                    r"(?i)\b(?:water|agua|maintenance|mantenimiento|utilities|servicios)\b",
                    included.group(1),
                ):
                    source_value = included.group(1)
                    value_parts = []
                    if re.search(r"(?i)\b(?:water|agua)\b", source_value):
                        value_parts.append("water")
                    if re.search(r"(?i)\b(?:maintenance|mantenimiento)\b", source_value):
                        value_parts.append("building maintenance")
                    if not value_parts and re.search(r"(?i)\b(?:utilities|servicios)\b", source_value):
                        value_parts.append("utilities")
                    label = "Included costs/utilities"
                    value = " and ".join(value_parts) + " included"
            if label and value and (source_key, label) not in seen:
                seen.add((source_key, label))
                results.append({
                    "label": label, "value": value.strip(" .;-"),
                    "source_quote": line[:500],
                    "source_document": doc.get("drive_name") or "source document",
                    "source_id": doc.get("drive_file_id"),
                })
    return results


def format_monthly_rent(rental_price: dict | None) -> str | None:
    if not isinstance(rental_price, dict) or rental_price.get("status") not in (None, "found"):
        return None
    try:
        amount = Decimal(str(rental_price["amount"]))
        amount_max = (Decimal(str(rental_price["amount_max"]))
                      if rental_price.get("amount_max") is not None else None)
    except (KeyError, InvalidOperation, TypeError):
        return None
    currency = str(rental_price.get("currency") or "").upper()
    if amount <= 0 or currency not in {"USD", "MXN", "CAD", "EUR", "GBP"}:
        return None
    rendered = f"{amount:,.2f}".rstrip("0").rstrip(".")
    if amount_max is not None:
        rendered_max = f"{amount_max:,.2f}".rstrip("0").rstrip(".")
        return f"{rendered}–{rendered_max} {currency}"
    return f"{rendered} {currency}"


def extract_listing_city(dev: dict, documents: list[dict]) -> str | None:
    """Return a known city explicitly present in the Drive folder or source text."""
    folder_name = str(dev.get("name") or "")
    for city in _KNOWN_CITIES:
        if re.search(rf"(?i)\b{re.escape(city)}\b", folder_name):
            return city

    labeled_locations = []
    source_headings = []
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        identifier_text = " ".join((
            str(doc.get("drive_name") or ""), str(doc.get("drive_path") or ""),
        ))
        for city in _KNOWN_CITIES:
            if re.search(rf"(?i)\b{re.escape(city)}\b", identifier_text):
                return city
        if not doc.get("text_path"):
            continue
        try:
            text = extract_info.public_document_text(
                Path(doc["text_path"]).read_text(encoding="utf-8", errors="ignore"),
            )
        except OSError:
            continue
        labeled_locations.extend(
            match.group(1)
            for match in re.finditer(
                r"(?im)^\s*(?:location|ubicaci[oó]n)\s*:\s*(.{1,160})$", text,
            )
        )
        source_headings.extend(text.splitlines()[:30])
    for location in labeled_locations:
        for city in _KNOWN_CITIES:
            if re.search(rf"(?i)\b{re.escape(city)}\b", location):
                return city
    for line in source_headings:
        for city in _KNOWN_CITIES:
            if re.search(rf"(?i)\b{re.escape(city)}\b", line):
                return city
    return None


def extract_rental_property_type(dev: dict, documents: list[dict]) -> str | None:
    """Infer a Wix housing type only from explicit words in the folder/source."""
    if dev.get("property_type"):
        return str(dev["property_type"])
    chunks = [str(dev.get("name") or "")]
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        if doc.get("drive_name"):
            chunks.append(str(doc["drive_name"]))
        if doc.get("caption"):
            chunks.append(str(doc["caption"]))
        text_path = doc.get("text_path")
        if text_path:
            try:
                chunks.append(extract_info.public_document_text(
                    Path(text_path).read_text(encoding="utf-8", errors="ignore"),
                ))
            except OSError:
                pass
    source = " ".join(chunks)
    for pattern, value in (
        (r"\b(?:condominiums?|condominios?|condos?)\b", "Condo"),
        (r"\b(?:apartments?|departamentos?)\b", "Apartment"),
        (r"\b(?:villas?)\b", "Villa"),
        (r"\b(?:houses?|casas?)\b", "House"),
        (r"\b(?:townhouses?|town\s+homes?)\b", "Townhouse"),
    ):
        if re.search(pattern, source, re.I):
            return value
    return None


def extract_rental_property_name(dev: dict, documents: list[dict]) -> str:
    """Get a display name without a duplicated city suffix, title-cased."""
    city = str(dev.get("location") or "").strip()
    original = str(dev.get("name") or dev.get("slug") or "Rental property").strip()
    fallback = original
    if city:
        fallback = re.sub(rf"(?i)\s*[-–—,]?\s*{re.escape(city)}\s*$", "", fallback).strip(" -–—,")

    # Prefer the property's own name from an explicit public brochure heading.
    source_name = None
    for doc in documents or []:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        text_path = doc.get("text_path")
        if not text_path:
            continue
        try:
            text = extract_info.public_document_text(
                Path(text_path).read_text(encoding="utf-8", errors="ignore"),
            )
        except OSError:
            continue
        for line in text.splitlines()[:30]:
            match = re.search(
                r"(?i)\b(?:rentals?|studios?|apartments?)\s+(?:at|in|en)\s+"
                r"(.+?)(?:\s*[–—]\s*|\s+-\s+|,\s*(?:Playa|Tulum|Canc[uú]n)\b|$)",
                line.strip(),
            )
            if match:
                name = " ".join(match.group(1).split()).strip(" .,:;-–—")
                if name and len(name) <= 80:
                    source_name = name
                    break
        if source_name:
            break
    # The output is a customer-facing display label, not a canonical identifier.
    return (source_name or fallback).title()


def extract_rental_source_facts(dev_slug: str, rental_price: dict | None) -> dict:
    """Return typed dimensions/layout from the same public source as the rent."""
    file_id = (rental_price or {}).get("source_id")
    if not file_id:
        return {}
    try:
        extraction = extract_info.get_extraction(dev_slug, str(file_id))
    except Exception:
        return {}
    data = (extraction or {}).get("data") or {}
    fields = (
        "unit_types", "bedrooms_min", "bedrooms_max", "bathrooms",
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "garage_spaces", "description", "amenities", "region",
    )
    return {field: data[field] for field in fields if data.get(field) not in (None, "", [])}
