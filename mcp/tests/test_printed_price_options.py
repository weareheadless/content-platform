from datetime import date

from mcp_server import price_sqm as prices
from test_current_prices import _WithDb


class PrintedOptionsTest(_WithDb):
    def test_price_token_cannot_be_split_into_cheaper_offer(self):
        for source in ("$2´599,000", "$2,599,000", "$2 599 000"):
            for quote in (source, source[3:]):
                option = dict(kind="promotion", amount=599000, quote=quote)
                self.assertFalse(prices._checked_options(
                    dict(price_options=[option]), source)["price_options"])

    def test_repeated_batch_rows_retain_distinct_plans_once(self):
        a = dict(unit="A", type="1_bed", price=None, currency="MXN",
                 price_options=[dict(kind="financing", amount=2400000)])
        b = {**a, "price_options": [dict(kind="cash", amount=2100000)]}
        merged = prices._merge_vision_price_batches([{"units": [u]} for u in (a, b, a)])
        self.assertEqual(len(merged["units"]), 1)
        self.assertEqual(len(merged["units"][0]["price_options"]), 2)
        conflict = prices._merge_vision_price_batches(
            [{"units": [a]}, {"units": [{**b, "status": "sold"}]}])
        self.assertTrue(conflict["status_needs_image"])

    def test_separate_plan_and_offer_conditions_are_all_verified(self):
        source = "PREVENTA $2´599,000 30/70 Solo una venta."
        option = dict(kind="financing", amount=2599000, quote="$2´599,000",
                      condition_quote="30/70", condition_quotes=["Solo una venta."])
        row = dict(price=None, price_options=[option])
        checked = prices._checked_options(row, source)["price_options"]
        self.assertEqual(checked[0]["condition_quotes"], ["Solo una venta."])
        self.assertFalse(prices._checked_options(row, source.split(" Solo")[0])["price_options"])

    def test_plans_convert_without_relabelling_printed_amounts(self):
        row = dict(unit="A", type="1_bed", currency="USD", price=None,
                   price_options=[dict(kind="cash", amount=120000),
                                  dict(kind="financing", amount=150000)])
        units = prices.unify_unit_currencies({"currency": "MXN"}, [row])
        span = prices.type_ranges_from_units(units)["1_bed"]
        self.assertEqual((span["min_price"], span["max_price"]), (2400000, 3000000))
        self.assertEqual(units[0]["price_options"][0]["amount"], 120000)
        self.assertTrue(prices._has_priced_unit_rows({"units": units}))
        for status in ("sold", "reserved"):
            self.assertFalse(prices.type_ranges_from_units([{**units[0], "status": status}]))
        held = prices.unify_unit_currencies({"currency": "MXN"}, [{**row, "currency": "unknown"}])
        self.assertFalse(prices.type_ranges_from_units(held))

    def test_expiry_must_match_day_not_just_year(self):
        data = self.read(2400000, [
            dict(kind="promotion", amount=2400000, quote="$2,400,000",
                 condition_quote="Until 2030-01-01", valid_until="2030-12-31"),
        ])
        self.assertFalse(data["type_ranges"])

    def read(self, price, options):
        result = prices._apply_transcribed_units({
            "currency": "MXN", "currency_quote": "MXN",
            "units": [dict(unit="A", type="1_bed", area_m2=50, price=price,
                           currency="MXN", price_options=options)],
        }, source_text="MXN A 50 $3,000,000 $2,400,000 $2,100,000\n"
                       "20% down, 80% delivery. Cash only. Until 2030-01-01", vision=False)
        self._doc("sheet")
        result["reader"] = "text@" + prices.PRICE_READER_VERSION
        prices.store_price_sqm("dev", "sheet", result, source_md5="md5-sheet")
        return result

    def test_only_plans_are_a_span_not_two_units_or_a_preferred_plan(self):
        row = self.read(None, [
            dict(kind="financing", amount=2400000, quote="$2,400,000",
                 condition_quote="20% down, 80% delivery."),
            dict(kind="cash", amount=2100000, quote="$2,100,000", condition_quote="Cash only."),
        ])
        self.assertIsNone(row["units"][0]["price"])
        group = self._served()["groups"][0]
        self.assertEqual(group["source"]["document_hash"], "md5-sheet")
        self.assertEqual(group["price_options"][0]["condition_quote"], "20% down, 80% delivery.")
        entry = group["types"]["1_bed"]
        self.assertEqual((entry["min_price"], entry["max_price"], entry["units_priced"]),
                         (2100000, 2400000, 1))

    def test_promotion_replaces_struck_amount_and_expires_without_reverting(self):
        data = self.read(2400000, [
            dict(kind="struck", amount=3000000, quote="$3,000,000"),
            dict(kind="promotion", amount=2400000, quote="$2,400,000",
                 condition_quote="Until 2030-01-01", valid_until="2030-01-01"),
        ])
        self.assertEqual(len(data["units"][0]["price_options"]), 2)
        current = self._served(today=date(2030, 1, 1))
        self.assertEqual(current["price"]["min_price"], 2400000)
        self.assertEqual(len(current["groups"][0]["price_options"]), 1)
        self.assertFalse(self._served(today=date(2030, 1, 2))["groups"])

    def test_quote_and_terms_must_match_even_when_amount_is_elsewhere(self):
        data = self.read(2400000, [
            dict(kind="promotion", amount=2400000, quote="$2,100,000"),
            dict(kind="financing", amount=2400000, quote="$2,400,000",
                 condition_quote="No interest"),
        ])
        self.assertFalse(data["type_ranges"])
        self.assertFalse(self._served()["groups"])
