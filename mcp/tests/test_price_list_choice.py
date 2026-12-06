# -*- coding: utf-8 -*-
"""Which price list a listing is quoted from.

A development often publishes the same sheet twice, once in pesos and once in
dollars. The listing is quoted in USD, so the dollar sheet has to win even when
the peso file is newer — mixing the two produced a peso minimum converted to
dollars next to a dollar maximum (galia: 253,256-451,224 USD against a
275,000-489,964 USD sheet).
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
    def test_the_dollar_sheet_wins_over_a_newer_peso_sheet(self):
        peso = _ext("5,005,000 - 8,917,350 MXN", "MXN")
        dollar = _ext("275,000 - 489,964 USD", "USD")
        chosen = catalog._preferred_price_list([peso, dollar], _modified)
        self.assertEqual(chosen, dollar)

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
