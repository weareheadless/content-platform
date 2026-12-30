"""`susi_validate`: a Susi row is checked against its record before it is shown."""
import unittest
from unittest import mock

from mcp_server import susi_validate, wix_service

HERO = {"url": "https://static.wixstatic.com/media/c85a8a_abc~mv2.webp", "uri": "wix:image://v1/x"}


def _row(**extra):
    row = {
        "slug": "kolmena---playa-del-carmen", "city": "playa-del-carmen",
        "title": "Kolmena", "titleEs": "Kolmena",
        "summary": "Kolmena is a condominium development in Zona Diamante.",
        "summaryEs": "Kolmena es un desarrollo de departamentos en Zona Diamante.",
        "description": "<p>Kolmena is a condominium development.</p>",
        "descriptionEs": "<p>Kolmena es un desarrollo de departamentos.</p>",
        "metaDescription": "Condominium development in Playa del Carmen.",
        "metaDescriptionEs": "Desarrollo de departamentos en Playa del Carmen.",
        "priceOnRequest": False, "priceFrom": 153812.0, "priceTo": 531821.0,
        "priceShape": "range", "currency": "USD",
        "heroImage": HERO, "gallery": [HERO, HERO], "confidence": "medium",
        "notice": "", "noticeEs": "",
    }
    row.update(extra)
    return row


EXPECTED = {"city": "playa-del-carmen", "title": "Kolmena", "priceOnRequest": False,
            "priceFrom": 153000.0, "priceTo": 530000.0, "priceShape": "range",
            "currency": "USD", "notice": "", "noticeEs": "", "confidence": "medium"}


class CheckRowTest(unittest.TestCase):
    def check(self, row, expected=EXPECTED):
        return susi_validate.check_row({"slug": "kolmena"}, row, expected=expected)

    def test_a_correct_row_has_no_findings(self):
        self.assertEqual(self.check(_row()), [])

    def test_a_price_the_record_withdrew_is_a_finding(self):
        expected = {**EXPECTED, "priceOnRequest": True, "priceFrom": None, "priceTo": None,
                    "priceShape": "on_request"}
        findings = self.check(_row(), expected)
        self.assertEqual(findings, ["priceOnRequest: row says False, record says True"])

    def test_an_amount_beyond_exchange_drift_is_a_finding(self):
        findings = self.check(_row(priceFrom=319000.0))
        self.assertTrue(any(f.startswith("priceFrom: row 319,000 USD") for f in findings))

    def test_a_row_in_another_currency_is_a_finding(self):
        # The row is written whole from the record: its currency is the record's.
        expected = {**EXPECTED, "currency": "MXN", "priceFrom": 3000000.0, "priceTo": None}
        with mock.patch.object(susi_validate.currency, "convert",
                               side_effect=lambda amount, a, b: amount / 20 if a != b else amount):
            findings = self.check(_row(priceFrom=150000.0, priceTo=None), expected)
        self.assertEqual(findings, ["currency: row 'USD', record 'MXN'"])

    def test_a_field_the_record_no_longer_states_is_a_finding(self):
        findings = self.check(_row(availability="Sold out", bedsFrom=2))
        self.assertIn("availability: row states 'Sold out', the record states nothing",
                      findings)
        self.assertIn("bedsFrom: row states 2, the record states nothing", findings)

    def test_a_withdrawn_row_keeps_its_clean_prose_and_photos(self):
        expected = {**EXPECTED, "_withdrawn": True, "_photos": 0}
        self.assertEqual(self.check(_row(priceFrom=None, priceTo=None), expected), [])

    def test_a_withdrawn_row_with_priced_prose_is_a_finding(self):
        expected = {**EXPECTED, "_withdrawn": True, "_photos": 0}
        findings = self.check(_row(description="<p>From $250,000 USD.</p>",
                                   priceFrom=None, priceTo=None), expected)
        self.assertIn("description: states a price or currency", " | ".join(findings))

    def test_a_record_without_photos_wants_none_on_the_row(self):
        expected = {**EXPECTED, "_photos": 0}
        self.assertIn("gallery: row shows photos the record does not have",
                      self.check(_row(), expected))
        self.assertEqual(self.check(_row(heroImage=None, gallery=[]), expected), [])

    def test_prose_that_states_a_price_year_or_yield_is_a_finding(self):
        findings = self.check(_row(
            description="<p>From $250,000 USD, delivery in 2026, strong appreciation.</p>",
            summaryEs="Kolmena tiene rendimientos atractivos."))
        text = " | ".join(findings)
        self.assertIn("description: states a price or currency", text)
        self.assertIn("description: states a year ('2026')", text)
        self.assertIn("'appreciation'", text)
        self.assertIn("summaryEs: states 'rendimientos'", text)

    def test_a_year_in_the_listing_name_is_not_a_date(self):
        findings = self.check(_row(title="Spirit 1978", titleEs="Spirit 1978",
                                   summary="Spirit 1978 is a condominium development."),
                              {**EXPECTED, "title": "Spirit 1978"})
        self.assertEqual(findings, [])

    def test_missing_spanish_and_copied_spanish_are_findings(self):
        findings = self.check(_row(descriptionEs="", summaryEs=_row()["summary"]))
        self.assertIn("descriptionEs: empty", findings)
        self.assertIn("summaryEs: same as the English text", findings)

    def test_bare_media_and_wrong_city_are_findings(self):
        findings = self.check(_row(heroImage="wix:image://v1/x", gallery=["x"], city="tulum"))
        self.assertIn("heroImage: not a media object with an https url", findings)
        self.assertIn("gallery: 1 entries are not media objects", findings)
        self.assertIn("city: row 'tulum', record 'playa-del-carmen'", findings)

    def test_an_old_source_needs_the_notice_in_both_languages(self):
        expected = {**EXPECTED, "notice": "No recent information.",
                    "noticeEs": "Sin información reciente."}
        findings = self.check(_row(), expected)
        self.assertIn("notice: empty, the record states 'No recent information.'", findings)
        self.assertIn("noticeEs: empty, the record states 'Sin información reciente.'",
                      findings)


class _Response:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


class CheckLiveTest(unittest.TestCase):
    def test_both_pages_must_show_title_price_and_hero(self):
        page = "<h1>Kolmena</h1> $153,812 - $531,821 USD <img src='c85a8a_abc~mv2.webp'>"
        calls = []

        def get(url, **kwargs):
            calls.append((url, kwargs["allow_redirects"]))
            return _Response(200, page)

        self.assertEqual(susi_validate.check_live(dict(_row(), summary="", summaryEs="",
                                                      description="", descriptionEs=""), get=get), [])
        self.assertEqual([c[0] for c in calls], [
            "https://www.susimacdonald.com/real-estate-listings/kolmena---playa-del-carmen",
            "https://www.susimacdonald.com/es/real-estate-listings/kolmena---playa-del-carmen",
        ])
        self.assertTrue(all(redirects is False for _, redirects in calls))

    def test_an_accented_title_matches_a_utf8_page_without_a_charset(self):
        page = "<h1>TAO Náutico</h1> $153,812 c85a8a_abc~mv2.webp".encode("utf-8")

        class Raw(_Response):
            def __init__(self):
                super().__init__(200, page.decode("latin-1"))
                self.content = page

        row = _row(title="TAO Náutico", titleEs="TAO Náutico", summary="", summaryEs="",
                   description="", descriptionEs="")
        self.assertEqual(susi_validate.check_live(row, get=lambda url, **k: Raw()), [])

    def test_a_redirect_or_missing_price_is_a_finding(self):
        def get(url, **kwargs):
            return _Response(301) if "/es/" in url else _Response(200, "<h1>Kolmena</h1>")

        findings = susi_validate.check_live(_row(heroImage={}, summary="", description=""), get=get)
        self.assertEqual(findings, [
            "/real-estate-listings/kolmena---playa-del-carmen: price 153,812 not on the page",
            "/es/real-estate-listings/kolmena---playa-del-carmen: HTTP 301",
        ])


class SetListingPublishedTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(wix_service, "_headers", return_value={}),
            mock.patch.object(wix_service.db, "get_wix_link",
                              return_value={"item_id": "item-1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_the_flag_changes(self):
        reads = [{"id": "item-1", "data": {"_id": "item-1", "title": "K", "published": False}},
                 {"id": "item-1", "data": {"_id": "item-1", "title": "K", "published": True}}]
        with mock.patch.object(wix_service, "_read_linked_item", side_effect=reads), \
                mock.patch.object(wix_service, "_request", return_value={}) as request:
            result = wix_service.set_listing_published(
                "kolmena", "item-1", True, confirmation="sync-wix:kolmena")
        self.assertEqual(result["status"], "succeeded")
        body = request.call_args.kwargs["json"]
        self.assertEqual(body["dataItem"], {"id": "item-1",
                                            "data": {"title": "K", "published": True}})

    def test_an_item_the_link_does_not_pin_is_refused(self):
        with self.assertRaises(wix_service.WixSyncError):
            wix_service.set_listing_published(
                "kolmena", "item-2", True, confirmation="sync-wix:kolmena")

    def test_a_readback_without_the_flag_fails(self):
        reads = [{"id": "item-1", "data": {"published": False}},
                 {"id": "item-1", "data": {"published": False}}]
        with mock.patch.object(wix_service, "_read_linked_item", side_effect=reads), \
                mock.patch.object(wix_service, "_request", return_value={}), \
                self.assertRaises(wix_service.WixSyncError):
            wix_service.set_listing_published(
                "kolmena", "item-1", True, confirmation="sync-wix:kolmena")


if __name__ == "__main__":
    unittest.main()
