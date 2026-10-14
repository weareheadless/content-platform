# -*- coding: utf-8 -*-
"""Rental-only source helpers shared by the Drive-to-Wix import script."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

from . import catalog, drive, extract_info

_DRIVE_FOLDER_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


_RENT_MARKER = re.compile(
    r"(?i)\b(?:rent(?:al|ing)?|renta(?:r|s)?|alquiler|arrendamiento)\b"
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
        if token in upper:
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
        for line, context in _lines_with_context(public_text):
            if not _RENT_MARKER.search(context):
                continue
            month_in_context = bool(_MONTH_MARKER.search(context))
            other_period_on_line = bool(_OTHER_PERIOD.search(line))
            other_period_in_context_only = bool(_OTHER_PERIOD.search(context)) and not month_in_context
            if other_period_on_line or other_period_in_context_only:
                continue
            if _SALE_MARKER.search(line):
                continue
            money_matches = list(_MONEY.finditer(line))
            if not money_matches:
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

    unique = {}
    for observation in observations:
        key = (observation["amount"], observation["currency"])
        unique.setdefault(key, observation)
    if not unique:
        return {"status": "unavailable", "observations": []}
    if len(unique) > 1:
        return {
            "status": "conflicting",
            "observations": [
                {**row, "amount": float(row["amount"])} for row in unique.values()
            ],
        }
    result = next(iter(unique.values()))
    result["amount"] = float(result["amount"])
    result["status"] = "found"
    return result


def format_monthly_rent(rental_price: dict | None) -> str | None:
    if not isinstance(rental_price, dict) or rental_price.get("status") not in (None, "found"):
        return None
    try:
        amount = Decimal(str(rental_price["amount"]))
    except (KeyError, InvalidOperation, TypeError):
        return None
    currency = str(rental_price.get("currency") or "").upper()
    if amount <= 0 or currency not in {"USD", "MXN", "CAD", "EUR", "GBP"}:
        return None
    rendered = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"{currency} {rendered} / month"
