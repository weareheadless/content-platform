"""P4: an editorial-service guide is rendered and delivered, not authored here.

The city-guide writer used to be the author: one model call per city, a factual
review, a repair and a Spanish translation with its own parity review, all
inside the Wix writer. The editorial service now writes the guide, and this
suite pins the two halves of that move:

* the adapter resolves every citation to the URL the manifest actually quoted,
  renders from sections it was handed, and never calls a prose generator;
* the caller composes one request-shaped manifest per city, asks for a guide
  and (with Spanish) its translation, and reports a held or unreachable
  service as that city's outcome instead of falling back to the old writer.

The service is a loopback stub in this process (127.0.0.1, no external
network); the Wix session is a fake that records writes and can never reach
Wix. Nothing here publishes, deploys or calls a model.
"""
from __future__ import annotations

from datetime import datetime, timezone
import contextlib
import copy
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlparse

from reaiupdate.scripts import editorial_city_guide_lane as lane
from reaiupdate.scripts import run_editorial_generation as caller
from reaiupdate.scripts import sync_wix_city_guide as cli
from reaiupdate.webflow import wix_city_guides as guides

TENANT = "susimacdonald"
PROJECT = "cmxfcvujg000moyz1sajxfhlx"
MANIFEST_HASH = "sha256:" + "a" * 64
GUIDE_HASH = "sha256:" + "b" * 64
ES_HASH = "sha256:" + "c" * 64
SKIP = {"skip": True}

SOURCES = [
    {"id": "src_1", "url": "https://example.org/tulum-prices", "title": "Tulum prices",
     "publisher": "example.org", "passage_ids": ["p1"],
     "passages": ["Condo prices in Tulum fell 48 percent from their 2023 peak."]},
    {"id": "src_2", "url": "https://reporte.example.mx/beach-fee", "title": "Beach fee",
     "publisher": "reporte.example.mx", "passage_ids": ["p2"],
     "passages": ["Hoteliers say the beach-use fee will double in 2027."]},
]


def sections(locale: str = "en") -> list[dict]:
    """Four sections, two paragraphs each, every paragraph naming a passage."""
    text = {
        "en": [
            "Prices in Tulum have corrected sharply since 2023.",
            "The correction is visible in asking prices rather than closings.",
            "The beach-use fee is the rule buyers ask about first.",
            "Its 2027 change is reported, not yet in force.",
            "Supply is concentrated in a handful of developments.",
            "Completion dates there are estimates, not commitments.",
            "The rental case is weaker than the price story suggests.",
            "A buyer should verify a unit's delivery status in writing.",
        ],
        "es": [
            "Los precios en Tulum se han corregido con fuerza desde 2023.",
            "La corrección se ve en precios de lista, no en cierres.",
            "La tasa de uso de playa es la norma que más preguntan los compradores.",
            "Su cambio para 2027 está reportado, no vigente.",
            "La oferta se concentra en unos pocos desarrollos.",
            "Las fechas de entrega ahí son estimaciones, no compromisos.",
            "El caso de renta es más débil de lo que sugiere el precio.",
            "El comprador debe verificar por escrito la entrega de su unidad.",
        ],
    }[locale]
    references = ["p1", "p2", "p1", "p2", "p1", "p2", "p1", "p2"]
    headings = {
        "en": ["Prices", "Rules", "Supply", "What to verify"],
        "es": ["Precios", "Normas", "Oferta", "Qué verificar"],
    }[locale]
    result = []
    for index, heading in enumerate(headings):
        result.append({"heading": heading, "paragraphs": [
            {"text": text[index * 2], "source_ids": [references[index * 2]]},
            {"text": text[index * 2 + 1], "source_ids": [references[index * 2 + 1]]},
        ]})
    return result


GUIDE_DOCUMENT = {
    "schemaVersion": "deliverable/1", "kind": "guide", "locale": "en",
    "title": "Tulum — Homes for Sale", "sections": sections("en"),
}
TRANSLATION_DOCUMENT = {
    "schemaVersion": "deliverable/1", "kind": "translation", "locale": "es",
    "parent": {"artifact_hash": GUIDE_HASH, "locale": "en"},
    "targetKind": "guide",
    "document": {
        "schemaVersion": "deliverable/1", "kind": "guide", "locale": "es",
        "title": "Tulum — Casas en Venta", "sections": sections("es"),
    },
}
MANIFEST = {
    "schemaVersion": "manifest/1", "id": "m_guide_1", "hash": MANIFEST_HASH,
    "tenantId": TENANT, "siteId": None, "purpose": "guide",
    "pins": {"context": {"profileRevision": 4}, "knowledge": None,
             "crawl": [], "research": []},
    "business": {}, "withdrawn": [], "conflicts": [], "gaps": [],
    "passages": [
        {"passageId": "p1", "sourceId": "src_1", "kind": "crawl",
         "url": "https://example.org/tulum-prices", "title": "Tulum prices",
         "publisher": "example.org", "quote": "Condo prices in Tulum fell 48 percent.",
         "internalUseOnly": False},
        {"passageId": "p2", "sourceId": "src_2", "kind": "crawl",
         "url": "https://reporte.example.mx/beach-fee", "title": "Beach fee",
         "publisher": "reporte.example.mx", "quote": "The fee will double in 2027.",
         "internalUseOnly": False},
    ],
    "createdAt": "2026-12-08T10:00:00.000Z", "expiresAt": "2027-01-07T10:00:00.000Z",
}


# -- fakes -------------------------------------------------------------------


class FakeWixResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.content = json.dumps(payload).encode()

    def json(self) -> dict:
        return self._payload


class FakeWixSession:
    """A City Guides API that records writes and never leaves the process."""

    def __init__(self, *, item=True, fields=("title", "slug", "cityGuideContent", "translation")):
        self.fields = list(fields)
        self.items = {}
        if item:
            item_id = "item_tulum"
            self.items[item_id] = {
                "id": item_id,
                "data": {
                    "slug": "homes-for-sale-in-tulum",
                    "title": "Tulum — Homes for Sale",
                    "cityGuideContent": "old english",
                    **({"translation": "old spanish"} if "translation" in fields else {}),
                    "_publishStatus": "Published",
                },
            }
        self.writes: list[tuple[str, str, dict]] = []
        self.requests: list[tuple[str, str]] = []
        self._next_id = "item_created"

    def _find(self, item_id):
        return self.items[item_id]

    def request(self, method, url, headers=None, timeout=None, json=None, params=None):
        path = urlparse(url).path
        self.requests.append((method, path))
        body = json or {}
        if method == "GET" and path.endswith("/wix-data/v2/collections/CityGuides"):
            return FakeWixResponse(200, {"collection": {
                "id": "CityGuides",
                "fields": [{"key": key, "type": "Text" if key == "title" else "Rich_Text"}
                           for key in self.fields],
            }})
        if method == "POST" and path.endswith("/wix-data/v2/items/query"):
            return FakeWixResponse(200, {
                "dataItems": [copy.deepcopy(item) for item in self.items.values()]})
        if method == "GET" and "/wix-data/v2/items/" in path:
            item_id = path.rsplit("/", 1)[-1]
            item = self._find(quote(item_id, safe=""))
            return FakeWixResponse(200, {"dataItem": copy.deepcopy(item)})
        if method == "POST" and path.endswith("/wix-data/v2/items"):
            data = copy.deepcopy(body["dataItem"]["data"])
            item_id = self._next_id
            self.items[item_id] = {"id": item_id, "data": data}
            self.writes.append((method, item_id, data))
            return FakeWixResponse(200, {"dataItem": {"id": item_id, "data": data}})
        if method == "PUT" and "/wix-data/v2/items/" in path:
            item_id = path.rsplit("/", 1)[-1]
            item = self._find(item_id)
            item["data"].update(copy.deepcopy(body["dataItem"]["data"]))
            self.writes.append((method, item_id, copy.deepcopy(item["data"])))
            return FakeWixResponse(200, {"dataItem": copy.deepcopy(item)})
        raise AssertionError(f"unexpected Wix call: {method} {path}")

    # -- assertions ------------------------------------------------------
    def assert_single_item_write(self):
        writes = [row for row in self.writes if str(row[1]).startswith("item")]
        if len(writes) != 1:
            raise AssertionError(f"expected one item write, got {writes}")

    def only_item_data(self) -> dict:
        self.assert_single_item_write()
        return self.writes[-1][2]


def run_cli(arguments: list[str], *, wix: FakeWixSession,
            env: dict | None = None) -> tuple[int, dict]:
    """Run the CLI with a fake Wix session and no real API credentials."""
    stdout = io.StringIO()
    environment = {"EVIDENCE_PROVIDER_TOKEN": "provider-token",
                   "EDITORIAL_TOKEN": "editorial-token", **(env or {})}
    with patch.dict("os.environ", environment), \
            patch.object(guides.Config, "WIX_API_KEY", "test-key"), \
            patch.object(guides.Config, "WIX_SITE_ID", "site-editor"), \
            patch.object(guides.Config, "WIX_CMS_SITE_ID", "site-cms"), \
            patch.object(guides.requests, "Session", side_effect=lambda: wix), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
        status = cli.main(arguments)
    return status, json.loads(stdout.getvalue())


# -- the loopback editorial stub --------------------------------------------


class StubState:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.held = False
        self.fail = False
        self.evidence_source = {
            "kind": "manifest", "hash": MANIFEST_HASH, "id": "m_guide_1",
            "pins": MANIFEST["pins"], "gaps": [], "sources": 2, "passages": 2,
            "expired": False,
        }
        self.envelopes: dict[str, dict] = {}

    def envelope(self, *, kind: str) -> dict:
        if self.fail:
            return {
                "schemaVersion": "generation/1", "requestId": "post_failed", "tenant": TENANT,
                "state": "failed", "outcome": "failed", "artifactsAvailable": False,
                "artifacts": [], "evidence": {}, "evidenceSource": self.evidence_source,
                "delivery": {}, "error": "writer_timeout: the writer did not answer",
                "nextActions": ["retry", "read_artifact"],
            }
        if self.held:
            return {
                "schemaVersion": "generation/1", "requestId": "post_held", "tenant": TENANT,
                "state": "held", "outcome": "needs_input", "artifactsAvailable": False,
                "artifacts": [], "evidence": {"status": "insufficient"},
                "evidenceSource": self.evidence_source,
                "delivery": {"state": "not_requested"},
                "error": "the manifest carries no passage that supports a section",
                "nextActions": ["retry", "read_artifact"],
            }
        if kind == "translation":
            return {
                "schemaVersion": "generation/1", "requestId": "post_es", "tenant": TENANT,
                "state": "ready", "outcome": "completed", "artifactsAvailable": True,
                "artifacts": [{"locale": "es", "deliverable": "translation",
                               "role": "localisation", "parentRevision": GUIDE_HASH,
                               "hash": ES_HASH, "status": "verified", "revision": 1,
                               "document": TRANSLATION_DOCUMENT}],
                "evidence": {"status": "supported"}, "evidenceSource": self.evidence_source,
                "delivery": {"state": "not_requested"}, "error": "",
                "nextActions": ["read_artifact"],
            }
        return {
            "schemaVersion": "generation/1", "requestId": "post_en", "tenant": TENANT,
            "state": "ready", "outcome": "completed", "artifactsAvailable": True,
            "artifacts": [{"locale": "en", "deliverable": "guide", "role": "original",
                           "parentRevision": "", "hash": GUIDE_HASH, "status": "verified",
                           "revision": 1, "document": GUIDE_DOCUMENT}],
            "evidence": {"status": "supported"}, "evidenceSource": self.evidence_source,
            "delivery": {"state": "not_requested"}, "error": "",
            "nextActions": ["read_artifact"],
        }

    def post_view(self, post_id: str) -> dict:
        if post_id == "post_es":
            return {"id": post_id, "artifacts": {"es": {
                "locale": "es", "status": "verified", "content_hash": ES_HASH,
                "document": TRANSLATION_DOCUMENT, "sources": copy.deepcopy(SOURCES)}}}
        return {"id": post_id, "artifacts": {"en": {
            "locale": "en", "status": "verified", "content_hash": GUIDE_HASH,
            "document": GUIDE_DOCUMENT, "sources": copy.deepcopy(SOURCES)}}}


class StubHandler(BaseHTTPRequestHandler):
    state: StubState

    def _send(self, payload: dict, status: int = 200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("content-length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self):
        body = self._body()
        self.state.calls.append(("POST", self.path, body))
        if self.path == "/v1/manifests":
            self._send({"id": MANIFEST["id"], "hash": MANIFEST_HASH})
            return
        if self.path == "/v1/generations":
            kind = body.get("deliverable")
            if kind == "translation":
                assert body.get("parent_artifact_hash") == GUIDE_HASH, body
            envelope = self.state.envelope(kind=kind)
            self.state.envelopes[envelope["requestId"]] = envelope
            self._send(envelope, status=202)
            return
        self._send({"error": {"code": "not_found", "message": self.path}}, status=404)

    def do_GET(self):
        self.state.calls.append(("GET", self.path, {}))
        if self.path.startswith("/v1/manifests/"):
            self._send(copy.deepcopy(MANIFEST))
            return
        if self.path.startswith("/v1/generations/"):
            post_id = self.path.rsplit("/", 1)[-1]
            self._send(copy.deepcopy(self.state.envelopes.get(post_id) or {"state": "failed"}))
            return
        if self.path.startswith("/v1/posts/"):
            post_id = self.path.rsplit("/", 1)[-1]
            self._send(self.state.post_view(post_id))
            return
        self._send({"error": {"code": "not_found", "message": self.path}}, status=404)

    def log_message(self, *args):  # keep the test output clean
        pass


class StubService:
    """A real HTTP server on 127.0.0.1, and the URL that reaches it."""

    def __init__(self, state: StubState | None = None):
        handler = type("BoundStubHandler", (StubHandler,), {"state": state or StubState()})
        self.state = handler.state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# -- citation mapping --------------------------------------------------------


class CitationMappingTest(unittest.TestCase):
    def test_a_passage_resolves_to_the_url_the_manifest_quoted(self):
        index, unusable = guides._citation_index(SOURCES)

        self.assertEqual(index["p1"]["url"], "https://example.org/tulum-prices")
        self.assertEqual(index["p2"]["url"], "https://reporte.example.mx/beach-fee")
        self.assertEqual(unusable, {})

    def test_a_source_id_is_not_a_passage_and_is_not_accepted(self):
        index, _ = guides._citation_index(SOURCES)

        self.assertNotIn("src_1", index)

    def test_a_passage_with_no_absolute_https_url_is_unusable_not_dropped(self):
        index, unusable = guides._citation_index([
            {"id": "src_1", "url": "http://example.org/a", "passage_ids": ["p1"]},
            {"id": "src_2", "url": "", "passage_ids": ["p2"]},
        ])

        self.assertEqual(index, {})
        self.assertEqual(sorted(unusable), ["p1", "p2"])

    def test_every_rendered_citation_links_to_an_artifact_source(self):
        html = guides.render_editorial_guide(GUIDE_DOCUMENT, sources=SOURCES)

        hrefs = re.findall(r'href="([^"]+)"', html)
        allowed = {source["url"] for source in SOURCES}
        self.assertTrue(hrefs)
        self.assertTrue(set(hrefs) <= allowed, hrefs)
        # The label is the URL's hostname, as the in-repo renderer already did.
        self.assertIn("Source: example.org", html)
        self.assertIn("Source: reporte.example.mx", html)

    def test_a_paragraph_naming_a_passage_the_sources_do_not_carry_is_refused(self):
        document = copy.deepcopy(GUIDE_DOCUMENT)
        document["sections"][0]["paragraphs"][0]["source_ids"] = ["p9"]

        with self.assertRaises(guides.WixCityGuideError) as caught:
            guides.render_editorial_guide(document, sources=SOURCES)
        self.assertIn("p9", str(caught.exception))

    def test_a_carried_passage_without_a_linkable_url_is_refused(self):
        document = copy.deepcopy(GUIDE_DOCUMENT)
        for section in document["sections"]:
            for paragraph in section["paragraphs"]:
                paragraph["source_ids"] = ["p1"]
        with self.assertRaises(guides.WixCityGuideError) as caught:
            guides.render_editorial_guide(document, sources=[
                {"id": "src_1", "url": "http://example.org/a", "passage_ids": ["p1"]},
            ])
        self.assertIn("no absolute HTTPS URL", str(caught.exception))

    def test_the_destination_floor_still_applies_to_a_handed_in_document(self):
        document = copy.deepcopy(GUIDE_DOCUMENT)
        document["sections"] = document["sections"][:3]

        with self.assertRaises(guides.WixCityGuideError) as caught:
            guides.render_editorial_guide(document, sources=SOURCES)
        self.assertIn("at least 4", str(caught.exception))


# -- the adapter -------------------------------------------------------------


class EditorialAdapterTest(unittest.TestCase):
    def test_both_locales_are_staged_in_one_item(self):
        wix = FakeWixSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=wix)

        result = sync.sync_editorial(
            "Tulum", GUIDE_DOCUMENT, sources=SOURCES,
            translation=TRANSLATION_DOCUMENT, dry_run=False,
            effective_date="2026-12-08T10:00:00.000Z",
        )

        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["verified"])
        self.assertEqual(result["generation_mode"], "editorial_service")
        self.assertEqual(result["editorial_citations"]["namespace"], "manifest_passage")
        data = wix.only_item_data()
        self.assertIn("Prices", data["cityGuideContent"])
        self.assertIn("Precios", data["translation"])
        # One item was written, not two.
        self.assertEqual(len(wix.writes), 1)
        self.assertEqual(wix.writes[0][0], "PUT")
        self.assertEqual(result["spanish"]["status"], "updated")
        # The update date came from the composition instant the caller passed.
        self.assertIn("<h3>8 December 2026</h3>", data["cityGuideContent"])

    def test_a_dry_run_writes_nothing_and_stages_both_locales(self):
        wix = FakeWixSession()

        result = guides.WixCityGuideSync(
            api_key="test", site_id="test", session=wix
        ).sync_editorial("Tulum", GUIDE_DOCUMENT, sources=SOURCES,
                          translation=TRANSLATION_DOCUMENT, dry_run=True)

        self.assertEqual(result["status"], "planned_update")
        self.assertEqual(result["spanish"]["status"], "planned")
        self.assertEqual(wix.writes, [])
        self.assertIn("href=", result["preview_html"] or "")

    def test_a_reference_the_artifact_does_not_carry_writes_nothing(self):
        wix = FakeWixSession()
        document = copy.deepcopy(GUIDE_DOCUMENT)
        document["sections"][1]["paragraphs"][0]["source_ids"] = ["p9"]

        with self.assertRaises(guides.WixCityGuideError):
            guides.WixCityGuideSync(
                api_key="test", site_id="test", session=wix
            ).sync_editorial("Tulum", document, sources=SOURCES, dry_run=False)
        self.assertEqual(wix.writes, [])

    def test_no_prose_generator_is_called_on_this_path(self):
        wix = FakeWixSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=wix)

        def forbidden(*args, **kwargs):
            raise AssertionError("a prose-generating function was called on the editorial path")

        with patch.object(guides, "build_city_guide_content", forbidden), \
                patch.object(guides, "build_city_guide_content_with_retry", forbidden), \
                patch.object(guides, "_writer", forbidden), \
                patch.object(guides, "_reviewer", forbidden), \
                patch.object(guides, "_review_and_repair", forbidden), \
                patch.object(guides, "_factual_review", forbidden), \
                patch.object(guides, "localize_and_validate", forbidden), \
                patch.object(guides.WixCityGuideSync, "_sync_headless_bilingual", forbidden), \
                patch.object(guides.WixCityGuideSync, "_sync_spanish", forbidden), \
                patch.object(guides.WixCityGuideSync, "_translate_spanish", forbidden):
            result = sync.sync_editorial(
                "Tulum", GUIDE_DOCUMENT, sources=SOURCES,
                translation=TRANSLATION_DOCUMENT, dry_run=False)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(len(wix.writes), 1)

    def test_a_second_delivery_is_unchanged_and_writes_nothing(self):
        wix = FakeWixSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=wix)
        first = sync.sync_editorial("Tulum", GUIDE_DOCUMENT, sources=SOURCES,
                                    translation=TRANSLATION_DOCUMENT, dry_run=False)
        writes = len(wix.writes)
        again = sync.sync_editorial("Tulum", GUIDE_DOCUMENT, sources=SOURCES,
                                    translation=TRANSLATION_DOCUMENT, dry_run=False)

        self.assertEqual(first["status"], "updated")
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["spanish"]["status"], "unchanged")
        self.assertEqual(len(wix.writes), writes)

    def test_the_editor_collection_shape_keeps_one_item_write(self):
        # An Editor-shaped collection has no `translation` field: English is the
        # item, Spanish is Wix Multilingual content. The editorial document is
        # still rendered here, never translated.
        wix = FakeWixSession(fields=("title", "pageSlug", "cityGuideContent"))
        wix.items["item_tulum"]["data"] = {
            "pageSlug": "homes-for-sale-in-tulum",
            "title": "Tulum — Homes for Sale",
            "cityGuideContent": "old english",
        }
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=wix)
        written = {}

        def write_spanish(item_id, fields):
            written.update(fields)
            return {"status": "updated", "locale": "es", "field": "translation-content"}

        with patch.object(sync, "_write_spanish_content", side_effect=write_spanish):
            result = sync.sync_editorial(
                "Tulum", GUIDE_DOCUMENT, sources=SOURCES,
                translation=TRANSLATION_DOCUMENT, dry_run=False)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["spanish"]["status"], "updated")
        self.assertIn("Precios", written["cityGuideContent"])
        self.assertEqual(written["title"], "Tulum — Casas en Venta")


# -- the caller and the loopback service ------------------------------------


class EditorialLaneTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def cli_arguments(self, url: str, *extra: str) -> list[str]:
        return [
            "--city", "Tulum",
            "--editorial",
            "--tenant", TENANT,
            "--project", PROJECT,
            "--provider-url", url,
            "--editorial-url", url,
            "--report", str(self.root / "report.json"),
            *extra,
        ]

    def test_a_dry_run_stages_both_locales_and_every_citation_comes_from_the_sources(self):
        with StubService() as service:
            wix = FakeWixSession()
            status, report = run_cli(self.cli_arguments(service.url, "--spanish"), wix=wix)

        self.assertEqual(status, 0, report)
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["completion_status"], "success")
        self.assertEqual(report["city_count"], 1)
        row = report["results"][0]
        self.assertEqual(row["status"], "planned_update")
        self.assertEqual(row["spanish"]["status"], "planned")
        self.assertEqual(row["editorial"]["manifest"]["hash"], MANIFEST_HASH)
        self.assertEqual(row["editorial"]["guide_hash"], GUIDE_HASH)
        self.assertEqual(row["editorial"]["translation_hash"], ES_HASH)
        # A dry run writes nothing at all.
        self.assertEqual(wix.writes, [])

        # One manifest composition, with the guide purpose and the city scope.
        manifest_posts = [body for method, path, body in service.state.calls
                          if method == "POST" and path == "/v1/manifests"]
        self.assertEqual(len(manifest_posts), 1)
        self.assertEqual(manifest_posts[0]["purpose"], "guide")
        self.assertEqual(manifest_posts[0]["scope"]["city"], "Tulum")
        self.assertEqual(manifest_posts[0]["scope"]["languages"], ["en", "es"])

        # The guide and then its localisation, which names the guide's hash.
        generations = [body for method, path, body in service.state.calls
                       if method == "POST" and path == "/v1/generations"]
        self.assertEqual([body["deliverable"] for body in generations], ["guide", "translation"])
        self.assertEqual(generations[1]["parent_artifact_hash"], GUIDE_HASH)
        self.assertEqual(generations[1]["locales"], ["es"])

        # Every citation link points at a URL from the artifact's own sources.
        rendered = row["preview_html"] if "preview_html" in row else ""
        if not rendered:  # --show-content was not asked for; render again here
            rendered = guides.render_editorial_guide(GUIDE_DOCUMENT, sources=SOURCES)
        hrefs = set(re.findall(r'href="([^"]+)"', rendered))
        self.assertTrue(hrefs)
        self.assertTrue(hrefs <= {source["url"] for source in SOURCES}, hrefs)
        links = row["editorial_citations"]["links"]
        self.assertEqual({link["passage_id"] for link in links}, {"p1", "p2"})
        self.assertTrue({link["url"] for link in links} <= {s["url"] for s in SOURCES})

        # The report still has the shape the monitor reads.
        for key in ("completed_at", "completion_status", "mode", "required_cities",
                    "results", "spanish_enabled", "updated", "unchanged", "failed"):
            self.assertIn(key, report)
        self.assertEqual([result["city"] for result in report["results"]], ["Tulum"])

    def test_a_preview_reads_a_stored_post_and_generates_nothing(self):
        with StubService() as service:
            wix = FakeWixSession()
            status, report = run_cli(
                self.cli_arguments(
                    service.url,
                    "--preview-post", "post_en",
                    "--preview-translation-post", "post_es",
                ),
                wix=wix,
            )

        self.assertEqual(status, 0, report)
        row = report["results"][0]
        self.assertEqual(row["status"], "planned_update")
        self.assertEqual(row["editorial"]["post_id"], "post_en")
        self.assertEqual(row["editorial"]["translation_post_id"], "post_es")
        self.assertEqual(row["editorial"]["guide_hash"], GUIDE_HASH)
        self.assertEqual(row["editorial"]["translation_hash"], ES_HASH)
        self.assertEqual(wix.writes, [])

        calls = [(method, path) for method, path, _body in service.state.calls]
        self.assertFalse(any(method == "POST" and path == "/v1/manifests" for method, path in calls))
        self.assertFalse(any(method == "POST" and path == "/v1/generations" for method, path in calls))
        self.assertEqual(
            [path for method, path in calls if method == "GET" and path.startswith("/v1/posts/")],
            ["/v1/posts/post_en", "/v1/posts/post_es"],
        )

    def test_a_preview_needs_a_city_and_the_editorial_flag(self):
        status, report = run_cli(
            ["--city", "Tulum", "--preview-post", "post_en"],
            wix=FakeWixSession(),
        )
        self.assertEqual(status, 2)
        self.assertIn("--editorial", report["error"])

        status, report = run_cli(
            ["--all-cities", "--editorial", "--preview-post", "post_en"],
            wix=FakeWixSession(),
        )
        self.assertEqual(status, 2)
        self.assertIn("pass --city", report["error"])

    def test_an_apply_stages_both_locales_in_one_item(self):
        with StubService() as service:
            wix = FakeWixSession()
            status, report = run_cli(
                self.cli_arguments(service.url, "--spanish", "--apply", "--show-content"),
                wix=wix)

        self.assertEqual(status, 0, report)
        self.assertEqual(report["mode"], "apply")
        row = report["results"][0]
        self.assertEqual(row["status"], "updated")
        self.assertEqual(row["spanish"]["status"], "updated")
        data = wix.only_item_data()
        self.assertIn("<h2>Prices</h2>", data["cityGuideContent"])
        self.assertIn("<h2>Precios</h2>", data["translation"])
        self.assertEqual(len(wix.writes), 1)
        # And the rendered Spanish carries the same manifest URLs.
        hrefs = set(re.findall(r'href="([^"]+)"', data["translation"]))
        self.assertTrue(hrefs <= {source["url"] for source in SOURCES}, hrefs)

    def test_a_held_artifact_is_held_for_the_city_and_nothing_is_written(self):
        with StubService() as service:
            service.state.held = True
            wix = FakeWixSession()
            status, report = run_cli(self.cli_arguments(service.url, "--spanish"), wix=wix)

        self.assertEqual(status, 2)
        self.assertEqual(report["completion_status"], "failed")
        row = report["results"][0]
        self.assertEqual(row["status"], "held")
        self.assertEqual(row["editorial"]["outcome"], "needs_input")
        self.assertEqual(wix.writes, [])

    def test_a_failed_generation_is_failed_with_its_code_not_reported_as_held(self):
        with StubService() as service:
            service.state.fail = True
            wix = FakeWixSession()
            status, report = run_cli(self.cli_arguments(service.url, "--spanish"), wix=wix)

        self.assertEqual(status, 2)
        self.assertEqual(report["completion_status"], "failed")
        row = report["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["code"], "writer_timeout")
        self.assertIn("writer_timeout", row["error"])
        self.assertEqual(wix.writes, [])

    def test_an_unreachable_service_is_a_per_city_failure_with_its_code(self):
        url = f"http://127.0.0.1:{closed_port()}"
        wix = FakeWixSession()
        with patch.object(guides, "build_city_guide_content_with_retry",
                          side_effect=AssertionError("fallback to the in-repo writer")):
            status, report = run_cli(self.cli_arguments(url, "--spanish"), wix=wix)

        self.assertEqual(status, 2)
        self.assertEqual(report["completion_status"], "failed")
        row = report["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("provider_unreachable", row["error"])
        self.assertEqual(row["code"], "provider_unreachable")
        self.assertEqual(wix.writes, [])

    def test_a_missing_editorial_token_fails_before_any_call(self):
        with StubService() as service:
            status, report = run_cli(self.cli_arguments(service.url), wix=FakeWixSession(),
                                     env={"EDITORIAL_TOKEN": ""})

        self.assertEqual(status, 2)
        self.assertIn("lane_editorial_missing", report["results"][0]["error"])
        self.assertEqual(service.state.calls, [])

    def test_the_lane_refuses_a_manifest_with_no_passage_without_generating(self):
        with StubService() as service:
            service.state.envelopes = {}
            empty = copy.deepcopy(MANIFEST)
            empty["passages"] = []
            with patch.object(caller, "read_manifest", return_value=empty):
                staged = lane.editorial_city_guide(
                    "Tulum", tenant=TENANT, project=PROJECT,
                    provider_url=service.url, provider_token="provider-token",
                    editorial_url=service.url, editorial_token="editorial-token",
                    now=datetime(2026, 12, 8, 10, tzinfo=timezone.utc))
        self.assertEqual(staged["status"], "held")
        self.assertIn("no passage", staged["error"])
        self.assertFalse(any(path == "/v1/generations" and method == "POST"
                             for method, path, _body in service.state.calls))

    def test_the_plain_path_still_uses_the_in_repo_writer(self):
        # The same script without --editorial must keep the local writer: this
        # is what the cron runs until the host is ready for the cutover.
        sentinel = {"city": "Tulum", "status": "planned_update"}
        with StubService() as service, \
                patch.object(cli, "sync_existing_city_guide", return_value=dict(sentinel)) as old, \
                patch.object(guides, "build_city_guide_content_with_retry",
                             side_effect=AssertionError("editorial path used")):
            status, report = run_cli(["--city", "Tulum", "--dry-run"], wix=FakeWixSession())

        self.assertEqual(status, 0, report)
        self.assertEqual(report["editorial"], False)
        self.assertEqual(old.call_count, 1)
        self.assertEqual(service.state.calls, [])
        self.assertEqual(report["results"][0]["status"], "planned_update")

    def test_the_in_repo_path_still_writes_the_same_item(self):
        # Exercise the real in-repo sync (not a stub of it): one item, both
        # fields, the same result keys, and the writer's own version stamp.
        research = {
            "city_name": "Tulum", "research_status": "grounded",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "sources": [], "news": [],
        }
        research_path = self.root / "tulum_city_research.json"
        research_path.write_text(json.dumps(research), encoding="utf-8")
        wix = FakeWixSession()

        def translate(title, content, **kwargs):
            return {"fields": {"title": "Tulum — Casas en Venta",
                               "cityGuideContent": "<div>spanish</div>"},
                    "review": {"version": "test", "approved": True}, "rewritten": False}

        with patch.object(guides, "build_city_guide_content_with_retry",
                          return_value="<div>english</div>"), \
                patch.object(guides, "localize_and_validate", side_effect=translate):
            status, report = run_cli(
                ["--city", "Tulum", "--research", str(research_path),
                 "--apply", "--spanish"], wix=wix)

        self.assertEqual(status, 0, report)
        row = report["results"][0]
        self.assertEqual(row["status"], "updated")
        self.assertTrue(row["verified"])
        self.assertEqual(row["generation_mode"], "llm_authored_grounded")
        self.assertEqual(row["generator_version"], guides.GENERATOR_VERSION)
        self.assertEqual(row["spanish"]["status"], "updated")
        data = wix.only_item_data()
        self.assertEqual(data["cityGuideContent"], "<div>english</div>")
        self.assertEqual(data["translation"], "<div>spanish</div>")


if __name__ == "__main__":
    unittest.main()
