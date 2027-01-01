import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, ingestion_projection, site_text
from test_ingestion_projection import _make_dev


def copy(summary_words=55, brief_words=20):
    en = {"summary": " ".join(["Property"] * summary_words),
          "brief": " ".join(["Configuration"] * brief_words)}
    es = {"summary": " ".join(["Proyecto"] * summary_words),
          "brief": " ".join(["Configuración"] * brief_words)}
    return {"en": en, "es": es}


class SiteTextTests(unittest.TestCase):
    def setUp(self):
        file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        file.close()
        self.path = Path(file.name)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        db.init_db()
        self.facts = {"developer": "D", "propertyTypes": ["Condo"], "townSlug": "playa-del-carmen",
                      "neighbourhoodSlug": None, "bedroomsMin": 1, "bedroomsMax": 2,
                      "price": {"from": 123}, "priceHistory": [1], "deliveryDate": "2027-01-01",
                      "availability": "available", "financingPlan": "x", "updatedFromSourceAt": "x",
                      "lat": 2, "lng": 3, "bathrooms": 2, "totalUnits": 40}

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def test_text_facts_allowlist_and_town(self):
        out = site_text.text_facts(self.facts)
        self.assertEqual(out["town"], "Playa del Carmen")
        self.assertNotIn("price", out)
        self.assertNotIn("deliveryDate", out)
        self.assertNotIn("availability", out)
        self.assertNotIn("financingPlan", out)
        self.assertNotIn("lat", out)
        self.assertEqual(out["totalUnits"], 40)

    def test_detail_coverage_required_in_both_languages(self):
        self.facts["propertyDetails"] = [
            {"kind": "private", "en": "9.8 m² balcony", "es": "balcón de 9.8 m²"}]
        value = copy()
        for loc in ("en", "es"):
            value[loc]["summary"] += " " + self.facts["propertyDetails"][0][loc]
        value["en"]["coverage"] = ["9.8 m² balcony"]
        def write():
            return site_text.write_site_text("x", "Name", self.facts, "susimacdonald",
                                             conn=self.conn, chat=lambda _: json.dumps(value))
        self.assertIsNone(write()["copy"])
        value["es"]["coverage"] = ["balcón de 9.8 m²"]
        self.assertIsNotNone(write()["copy"])

    def test_check_text(self):
        facts = site_text.text_facts(self.facts)
        self.assertEqual(site_text.check_text(copy(), facts), [])
        for bad in ("contains 999", "in 2024", "MXN", "30%", "preventa"):
            value = copy()
            value["en"]["summary"] = " ".join(["Property"] * 50) + " " + bad
            self.assertTrue(site_text.check_text(value, facts), bad)
        self.assertTrue(any("word count" in x for x in site_text.check_text(copy(brief_words=2), facts)))

    def test_paired_paragraphs_cover_required_ids_once_in_both_languages(self):
        details = [dict(en="balcony", es="balcón"), dict(en="garden", es="jardín")]
        facts = dict(propertyDetails=details)
        raw = copy()
        raw["paragraphs"] = [dict(covers=[i], **{loc: (d[loc] + " ") * 15 for loc in ("en", "es")})
                             for i, d in enumerate(details)]
        calls = []
        def chat(messages):
            calls.append(messages[0]["content"])
            return json.dumps(raw)
        draft = site_text.write_site_text("x", "Name", facts, "susimacdonald", conn=self.conn, chat=chat)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("never restates", calls[0])
        self.assertIn('"id": 1', calls[0])
        self.assertNotIn("id", details[0])
        for loc in ("en", "es"):
            self.assertEqual(draft["copy"][loc]["summary"], "\n\n".join(
                p[loc].strip() for p in raw["paragraphs"]))
        for bad in ([], [0], [True], [1, 1], ["1"], [2], None):
            raw["paragraphs"][1]["covers"] = bad
            self.assertTrue(site_text.validate_answer(raw, facts, "Name")[1])
        raw["paragraphs"][1]["covers"] = [7]
        self.assertFalse(site_text.validate_answer(raw, facts, "Name", detail_ids=[0, 7])[1])
        raw["paragraphs"][1]["es"] = " "
        self.assertTrue(site_text.validate_answer(raw, facts, "Name", detail_ids=[0, 7])[1])

    def test_a_year_in_the_listing_name_is_not_a_date(self):
        facts = site_text.text_facts(self.facts)
        value = copy()
        value["en"]["summary"] = " ".join(["Property"] * 50) + " Spirit 1978"
        self.assertEqual(site_text.check_text(value, facts, "Spirit 1978"), [])
        value["en"]["summary"] += " since 1978"
        self.assertIn("en.summary: year", site_text.check_text(value, facts, "Spirit 1978"))

    def test_write_reuse_retry_fail_and_changed_facts(self):
        calls = []
        good = copy()
        def chat(messages):
            calls.append(messages)
            return json.dumps(good)
        first = site_text.write_site_text("x", "Name", self.facts, "costa-atlas-824e", conn=self.conn, chat=chat)
        self.assertFalse(first["reused"])
        self.assertEqual(len(calls), 1)
        second = site_text.write_site_text("x", "Name", self.facts, "costa-atlas-824e", conn=self.conn, chat=chat)
        self.assertTrue(second["reused"])
        self.assertEqual(len(calls), 1)

        bad = copy()
        bad["en"]["summary"] += " 999"
        responses = iter([json.dumps(bad), json.dumps(good)])
        retried = site_text.write_site_text("y", "Name", self.facts, "costa-atlas-824e", conn=self.conn,
                                            chat=lambda _: next(responses))
        self.assertIsNotNone(retried["copy"])
        changed = {**self.facts, "totalUnits": 41}
        self.assertFalse(site_text.write_site_text("x", "Name", changed, "costa-atlas-824e",
                                                   conn=self.conn, chat=chat)["reused"])
        responses = iter([json.dumps(bad), json.dumps(bad)])
        failed = site_text.write_site_text("z", "Name", self.facts, "costa-atlas-824e", conn=self.conn,
                                           chat=lambda _: next(responses))
        self.assertIsNone(failed["copy"])
        self.assertIsNone(site_text.frozen_site_text("z", "Name", self.facts, "costa-atlas-824e", conn=self.conn))

    def test_malformed_answer_never_restarts_generation(self):
        chat = mock.Mock(return_value='{"en":')
        result = site_text.write_site_text("bad", "Name", self.facts, "susimacdonald",
                                           conn=self.conn, chat=chat)
        self.assertIsNone(result["copy"])
        chat.assert_called_once()

    def test_projection_uses_site_copy_and_missing_reason(self):
        _make_dev("site-copy", "Jade")
        with mock.patch("mcp_server.ingestion_projection._current_frozen_bundle",
                        return_value=(None, None, "fp", False)):
            missing = ingestion_projection.project_listing("site-copy", 1, site_id="costa-atlas-824e")
            self.assertIsNone(missing["item"]["copy"]["en"]["summary"])
            self.assertTrue(any(item["reason"] == "site_text_missing"
                                for item in missing["missing_reasons"]))
            facts = missing["item"]["facts"]
            text = copy()
            site_text.write_site_text("site-copy", "Jade", facts, "costa-atlas-824e",
                                      conn=self.conn, chat=lambda _: json.dumps(text))
            present = ingestion_projection.project_listing("site-copy", 2, site_id="costa-atlas-824e")
            self.assertEqual(present["item"]["copy"]["en"]["summary"], text["en"]["summary"])
            self.assertEqual(present["item"]["copy"]["en"]["title"], "Jade")


if __name__ == "__main__":
    unittest.main()
