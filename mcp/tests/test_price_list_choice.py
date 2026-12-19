# -*- coding: utf-8 -*-
"""Which price list a listing is quoted from.

A development often publishes the same sheet twice, once in pesos and once in
dollars. Plan §3 forbids preferring a list for its currency, so the newest
readable sheet wins even when it is the peso one; what matters is that one
sheet's figures are quoted together, never a peso minimum next to a dollar
maximum (galia: 253,256-451,224 USD against a 275,000-489,964 USD sheet).
"""
from __future__ import annotations

import unittest

from mcp_server import catalog


def _ext(price_range, currency=None):
    return {"doc_type": "price_list", "drive_file_id": price_range,
            "data": {"price_range": price_range, "currency": currency}}


def _modified(ext):
    # Later in the list = newer.
    return str(ext["drive_file_id"])


class PreferredPriceListTest(unittest.TestCase):
    def test_a_newer_peso_sheet_beats_an_older_dollar_sheet(self):
        dollar = _ext("275,000 - 489,964 USD", "USD")
        peso = _ext("5,005,000 - 8,917,350 MXN", "MXN")
        chosen = catalog._preferred_price_list([dollar, peso], _modified)
        self.assertEqual(chosen, peso)

    def test_a_tie_is_broken_by_the_file_not_the_currency(self):
        peso = _ext("5,005,000 MXN", "MXN")
        dollar = _ext("275,000 USD", "USD")
        same_time = lambda _ext: "2026-11-13"
        first = catalog._preferred_price_list([peso, dollar], same_time)
        # The input order and the labels do not decide it; the file id does.
        self.assertEqual(first, catalog._preferred_price_list([dollar, peso], same_time))
        swapped = catalog._preferred_price_list(
            [dict(peso, data={"currency": "USD"}), dict(dollar, data={"currency": "MXN"})],
            same_time)
        self.assertEqual(swapped["drive_file_id"], first["drive_file_id"])

    def test_currency_is_read_from_the_range_when_the_field_is_empty(self):
        peso = _ext("2,800,000 - 6,790,000 MXN")
        dollar = _ext("from 171,000 USD")
        self.assertEqual(catalog._preferred_price_list([peso, dollar], _modified), dollar)

    def test_an_unreadable_currency_does_not_beat_a_readable_peso_sheet(self):
        unknown = _ext("1,900,000 - 2,400,000")
        peso = _ext("2,800,000 - 6,790,000 MXN", "MXN")
        self.assertEqual(catalog._preferred_price_list([unknown, peso], _modified), peso)

    def test_without_a_dollar_sheet_the_newest_priced_sheet_is_used(self):
        old = _ext("a", "MXN")
        new = _ext("b", "MXN")
        self.assertEqual(catalog._preferred_price_list([old, new], _modified), new)

    def test_an_unreadable_small_figure_is_not_a_sale_price(self):
        # "from 1,000" with no currency is a rent, a deposit or a per-m² figure.
        self.assertFalse(catalog._looks_like_a_sale_price(_ext("from 1,000")))
        self.assertTrue(catalog._looks_like_a_sale_price(_ext("1,500,000 - 2,000,000")))
        self.assertFalse(catalog._looks_like_a_sale_price(_ext("from 12,000")))


if __name__ == "__main__":
    unittest.main()
