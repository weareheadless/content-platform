# -*- coding: utf-8 -*-
"""
MCP Catalog — currency conversion.

Reads the shared exchange rate cache (data/exchange_rates.json, USD base)
and converts prices between currencies so the MCP can talk to the user in
their preferred currency.

Rates are USD-based: rate[X] = how many X per 1 USD.
  - USD -> X:  amount * rate[X]
  - X  -> USD: amount / rate[X]
  - X  -> Y:   (amount / rate[X]) * rate[Y]
"""
import json
import logging
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

# Currencies we can convert (must exist in the exchange rate file).
SUPPORTED = {"USD", "MXN", "CAD", "EUR"}

# Currency symbols for display.
SYMBOLS = {"USD": "$", "MXN": "MX$", "CAD": "C$", "EUR": "€"}


def _load_rate_file() -> tuple[dict, str | None]:
    """Load the rate cache. Returns ({CUR: rate}, last_updated)."""
    path = Path(config.EXCHANGE_RATES_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        rates = data.get("rates", {}) if data else {}
        return (
            {k.upper(): float(v) for k, v in rates.items() if k.upper() in SUPPORTED},
            data.get("last_updated") if data else None,
        )
    except Exception as e:
        log.warning(f"Failed to load exchange rates from {path}: {e}")
        return {}, None


def _load_rates() -> dict:
    """Load rates from the shared exchange rate cache. Returns {CUR: rate}."""
    return _load_rate_file()[0]


def rate_as_of() -> str | None:
    """The date the rate cache was last refreshed, for display next to a
    converted figure. None when the cache is unreadable."""
    return _load_rate_file()[1]


def get_rate(currency: str) -> float | None:
    """Return the rate for a currency (units per 1 USD). None if unsupported."""
    currency = (currency or "").upper()
    if currency == "USD":
        return 1.0
    return _load_rates().get(currency)


def convert(amount: float, from_currency: str, to_currency: str) -> float | None:
    """Convert amount from one currency to another. None if unsupported."""
    if amount is None:
        return None
    from_cur = (from_currency or "USD").upper()
    to_cur = (to_currency or "USD").upper()
    if from_cur == to_cur:
        return amount
    if from_cur not in SUPPORTED or to_cur not in SUPPORTED:
        return None
    rates = _load_rates()
    if from_cur == "USD":
        rate = rates.get(to_cur)
        return amount * rate if rate else None
    if to_cur == "USD":
        rate = rates.get(from_cur)
        return amount / rate if rate else None
    # X -> Y via USD
    fx = rates.get(from_cur)
    ty = rates.get(to_cur)
    if fx and ty:
        return (amount / fx) * ty
    return None


def format_price(amount: float, currency: str) -> str:
    """Format a price with the currency symbol, e.g. '$200,000' or 'MX$3,500,000'."""
    currency = (currency or "USD").upper()
    sym = SYMBOLS.get(currency, "")
    return f"{sym}{amount:,.0f}"


def convert_and_format(amount: float, from_currency: str, to_currency: str) -> str | None:
    """Convert and format a price into the target currency. None if unsupported."""
    converted = convert(amount, from_currency, to_currency)
    if converted is None:
        return None
    return format_price(converted, to_currency)