"""Offline release + real-browser integration tests; isolated temporary data."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_pulse_dashboard import build_release, compose_pulse_shell, render_dashboard_page


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_error(self, request, client_address):
        # Browser reload/close may cancel an in-flight static asset response.
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class PulseReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.db = self.path / "catalog.db"
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
              CREATE TABLE developments(slug TEXT PRIMARY KEY, location TEXT, zone TEXT, lifecycle_state TEXT);
              CREATE TABLE price_sqm_history(id INTEGER PRIMARY KEY, dev_slug TEXT, drive_file_id TEXT,
                currency TEXT, price_1_bed REAL, captured_at TEXT);
            """)
            for i in range(3):
                conn.execute("INSERT INTO developments VALUES (?, 'Tulum', 'Centro', 'active')", (str(i),))
                for at, value in [("2026-09-01", 2000), ("2026-09-10", 2200)]:
                    conn.execute("INSERT INTO price_sqm_history(dev_slug,drive_file_id,currency,price_1_bed,captured_at) VALUES (?,?,'USD',?,?)", (str(i), str(i), value, at))
        self.output = self.path / "release"
        self.data = build_release(self.output, db_path=self.db, as_of="2026-09-15")
        (self.output / "pulse-es.html").write_text(render_dashboard_page("es"), encoding="utf-8")

    def test_release_contract_and_non_overwrite(self):
        self.assertTrue((self.output / "index.html").is_file())
        self.assertEqual(json.loads((self.output / "pulse.json").read_text()), self.data)
        self.assertIn("median_price_sqm", (self.output / "pulse.csv").read_text())
        with self.assertRaises(FileExistsError):
            build_release(self.output, db_path=self.db)
        with self.assertRaises(ValueError):
            build_release(self.path / "invalid", db_path=self.db, public_base="javascript:alert(1)")
        self.assertFalse((self.path / "invalid").exists())
        build_release(self.path / "webflow", db_path=self.db, public_base="https://static.casamigo.net/assets/pulse/release-test")
        embed = (self.path / "webflow" / "webflow-embed.html").read_text()
        self.assertIn('data-source="https://static.casamigo.net/assets/pulse/release-test/pulse.json"', embed)
        self.assertIn('data-news-source="/api/news/feed"', embed)
        self.assertIn('data-casamigo-pulse', embed)
        self.assertIn('data-pulse-reader-empty', embed)
        self.assertTrue((self.path / "webflow" / "listing_news.js").is_file())
        self.assertTrue((self.path / "webflow" / "listing_news.css").is_file())

    def test_pulse_localized_cms_fragments_compose_as_complete_shells(self):
        parts = ("masthead", "controls", "wire", "reader")
        for locale, title, translated_filter in (
            ("en", "Market Pulse", "All activity"),
            ("es", "Pulso del mercado", "Toda la actividad"),
        ):
            shell = compose_pulse_shell(locale)
            self.assertIn(title, shell)
            self.assertIn(translated_filter, shell)
            self.assertIn('data-pulse-feed-template', shell)
            self.assertIn('data-pulse-reader-empty', shell)
            self.assertIn('data-pulse-reader-document-template', shell)
            self.assertIn('class="pulse-terminal-grid"', shell)
            self.assertIn('class="pulse-news-desk"', shell)
            self.assertNotRegex(shell, re.compile(r"<\s*(script|style)\b", re.IGNORECASE))
            for part in parts:
                source = (ROOT / "webflow" / f"pulse_shell_{part}_{locale}.html").read_text(encoding="utf-8")
                self.assertLess(len(source.encode("utf-8")), 3500, f"{part}/{locale}")
                self.assertNotRegex(source, re.compile(r"<\s*(script|style)\b", re.IGNORECASE))

    def test_home_market_desk_cms_fragments_have_no_scripts(self):
        names = (
            "home_market_desk_intro.html",
            "home_market_desk_brief.html",
            "home_market_desk_discovery.html",
            "home_market_desk_updates.html",
        )
        for name in (*names, "home_market_desk_hero.html"):
            source = (ROOT / "webflow" / name).read_text(encoding="utf-8")
            self.assertNotRegex(source, re.compile(r"<\s*script\b", re.IGNORECASE))
            if name in names:
                self.assertLess(len(source.encode("utf-8")), 3500, name)
        discovery = (ROOT / "webflow" / "home_market_desk_discovery.html").read_text(encoding="utf-8")
        self.assertIn('data-hmd-property-img', discovery)
        self.assertIn("The Village", discovery)
        self.assertIn("6983c256791b10ae3a7ee1be_31-1200w_400px_thumb.webp", discovery)

    def test_browser_filters_downloads_mobile_failure_retry_and_injection(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                initial_news_payload = {
                    "count": 2,
                    "development_count": 2,
                    "items": [
                        {
                            "development_name": "Coba Bay",
                            "city": "Tulum",
                            "category": "Construction",
                            "short_title": "Structure reaches the next level",
                            "twitter_summary": "A construction milestone was recorded.",
                            "html_body": "<div><p>Source document detail.</p><script>window.pulseXSS=true</script></div>",
                            "pdf_url": "https://docs.example.test/construction.pdf",
                            "property_url": "https://www.casamigo.net/property/coba-bay",
                            "timestamp": "2026-09-14T12:00:00+00:00",
                        },
                        {
                            "development_name": "Centro Uno",
                            "city": "Playa del Carmen",
                            "category": "Promo",
                            "short_title": "September incentive",
                            "twitter_summary": "A limited-time incentive is now in the catalog.",
                            "timestamp": "2026-09-13T12:00:00+00:00",
                        },
                    ],
                }
                for locale in ("en", "es"):
                    news_payload = json.loads(json.dumps(initial_news_payload))
                    page = browser.new_page(viewport={"width": 1440, "height": 1000})
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.add_init_script("""(() => {
                      const observer = new MutationObserver(() => {
                        const root = document.querySelector('[data-casamigo-pulse]');
                        if (root && !window.__pulseRootBefore) {
                          window.__pulseRootBefore = root;
                          window.__pulseShellBeforeMount = {
                            title: root.querySelector('.pulse-title')?.textContent,
                            feedTemplate: Boolean(root.querySelector('[data-pulse-feed-template]')),
                            readerEmpty: Boolean(root.querySelector('[data-pulse-reader-empty]'))
                          };
                          observer.disconnect();
                        }
                      });
                      observer.observe(document, {childList: true, subtree: true});
                    })();""")
                    page.route("**/api/news/feed**", lambda route: route.fulfill(json=news_payload))
                    page.goto(url + ("/" if locale == "en" else "/pulse-es.html"))
                    page.wait_for_function("window.__pulseRootBefore !== undefined")
                    expected_title = "Market Pulse" if locale == "en" else "Pulso del mercado"
                    expected_eyebrow = "LIVE CATALOG ACTIVITY" if locale == "en" else "ACTIVIDAD DEL CATÁLOGO EN VIVO"
                    static_shell = page.evaluate("window.__pulseShellBeforeMount")
                    self.assertEqual(static_shell["title"], expected_title)
                    self.assertTrue(static_shell["feedTemplate"])
                    self.assertTrue(static_shell["readerEmpty"])
                    self.assertEqual(page.locator(".pulse-title").inner_text(), expected_title)
                    page.locator("[data-pulse-wire-eyebrow]").filter(has_text=expected_eyebrow).wait_for()
                    page.get_by_role("heading", name="Structure reaches the next level").wait_for()
                    self.assertEqual(page.locator(".pulse-wire-row").count(), 2)
                    self.assertTrue(page.evaluate("window.__pulseRootBefore === document.querySelector('[data-casamigo-pulse]')"))
                    self.assertEqual(page.evaluate("window.__casamigoPulseV20Runtime.mountCount"), 1)
                    self.assertEqual(page.locator('script[src*="pulse_dashboard.js"]').count(), 1)
                    self.assertFalse(page.locator("[data-pulse-retry]").is_visible())
                    self.assertIn("Source document detail.", page.locator(".pulse-document-reader").inner_text())
                    self.assertEqual(page.locator(".pulse-source-body script").count(), 0)
                    self.assertFalse(page.evaluate("Boolean(window.pulseXSS)"))
                    self.assertEqual(page.locator(".pulse-document-frame").count(), 1)
                    self.assertEqual(page.locator(".pulse-terminal-grid").evaluate("e => getComputedStyle(e).gridTemplateColumns.split(' ').length"), 2)
                    self.assertEqual(page.locator(".pulse-news-desk").evaluate("e => getComputedStyle(e).gridTemplateColumns.split(' ').length"), 2)
                    self.assertEqual(
                        page.locator(".pulse-masthead").evaluate("e => getComputedStyle(e).backgroundColor"),
                        page.locator(".pulse-left-rail").evaluate("e => getComputedStyle(e).backgroundColor"),
                    )
                    self.assertEqual(page.locator(".pulse-masthead").evaluate("e => getComputedStyle(e).position"), "relative")
                    self.assertEqual(page.locator(".pulse-left-rail").evaluate("e => getComputedStyle(e).position"), "sticky")
                    self.assertEqual(
                        page.locator(".pulse-wire-row").first.evaluate("e => getComputedStyle(e).fontFamily"),
                        page.locator(".pulse-title").evaluate("e => getComputedStyle(e).fontFamily"),
                    )
                    page.locator(".pulse-wire-row").nth(1).click()
                    self.assertEqual(page.locator(".pulse-reader-title").inner_text(), "September incentive")
                    page.locator(".pulse-wire-row").first.click()
                    self.assertGreater(
                        page.locator(".pulse-reader-rail").evaluate("e => getComputedStyle(e).width.replace('px','')*1"),
                        page.locator(".pulse-wire-column").evaluate("e => getComputedStyle(e).width.replace('px','')*1"),
                    )
                    bounds = page.locator("[data-casamigo-pulse]").bounding_box()
                    self.assertAlmostEqual(bounds["x"], 0, delta=2)
                    self.assertGreaterEqual(bounds["width"], 1435)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollHeight"), 1000)
                    self.assertEqual(page.locator(".pulse-wire-column").evaluate("e => getComputedStyle(e).overflowY"), "auto")
                    self.assertEqual(page.locator(".pulse-reader-rail").evaluate("e => getComputedStyle(e).overflowY"), "auto")
                    self.assertEqual(page.locator(".pulse-left-rail").evaluate("e => getComputedStyle(e).overflowY"), "auto")
                    news_payload["count"] = 3
                    news_payload["development_count"] = 3
                    news_payload["items"].insert(0, {
                        "development_name": "Coba Bay", "city": "Tulum", "category": "Promo",
                        "short_title": "Fresh incentive added to Coba Bay", "twitter_summary": "New offer entered the catalog.",
                        "timestamp": "2026-09-24T12:00:00+00:00",
                    })
                    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                    page.locator("[data-pulse-alert]:not([hidden])").wait_for()
                    page.get_by_text("Fresh incentive added to Coba Bay", exact=True).wait_for()
                    if locale == "es":
                        alert_copy = page.locator("[data-pulse-alert]").inner_text()
                        self.assertIn("1 documento nuevo", alert_copy)
                        self.assertIn("llegó al feed", alert_copy)
                    market_select = page.locator("[data-pulse-market-select]")
                    market_select.select_option("Tulum")
                    self.assertEqual(page.locator(".pulse-wire-row").count(), 2)
                    market_select.select_option("")
                    promo = page.locator(".pulse-category-button[data-category='Promo']")
                    if locale == "es":
                        self.assertEqual(promo.locator("span").nth(1).inner_text(), "Promoción")
                        self.assertEqual(market_select.get_attribute("aria-label"), "Filtrar por mercado")
                    promo.click()
                    self.assertEqual(page.locator(".pulse-wire-row").count(), 2)
                    page.locator(".pulse-category-button[data-category='All activity']").click()
                    search = page.locator("[data-pulse-search]")
                    search.fill("Coba")
                    self.assertEqual(page.locator(".pulse-wire-row").count(), 2)
                    search.fill("")
                    page.set_viewport_size({"width": 1024, "height": 900})
                    feed_box = page.locator(".pulse-wire-column").bounding_box()
                    reader_box = page.locator(".pulse-reader-rail").bounding_box()
                    self.assertGreater(reader_box["x"], feed_box["x"] + feed_box["width"] - 5)
                    page.set_viewport_size({"width": 375, "height": 812})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollHeight"), 812)
                    page.locator(".pulse-wire-row").first.click()
                    self.assertTrue(page.locator(".pulse-news-desk").evaluate("e => e.classList.contains('is-reading')"))
                    self.assertEqual(page.locator(".pulse-reader-rail").evaluate("e => getComputedStyle(e).display"), "block")
                    page.locator("[data-pulse-reader-back]").click()
                    self.assertFalse(page.locator(".pulse-news-desk").evaluate("e => e.classList.contains('is-reading')"))
                    self.assertTrue(page.evaluate("window.__pulseRootBefore === document.querySelector('[data-casamigo-pulse]')"))
                    page.route("**/pulse.json**", lambda route: route.fulfill(status=503, body="unavailable"))
                    page.reload()
                    page.locator("[data-pulse-retry]:not([hidden])").wait_for()
                    page.wait_for_function("window.__pulseRootBefore !== undefined")
                    page.unroute("**/pulse.json**")
                    page.locator("[data-pulse-retry]").click()
                    page.locator(".pulse-wire-row").first.wait_for()
                    self.assertTrue(page.evaluate("window.__pulseRootBefore === document.querySelector('[data-casamigo-pulse]')"))
                    self.assertEqual(errors, [])
                    page.close()
            finally:
                browser.close()

    def test_spanish_pulse_copy_keeps_api_categories_canonical(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route("**/api/news/feed**", lambda route: route.fulfill(json={
                    "count": 2,
                    "items": [
                        {"development_name": "Coba Bay", "city": "Tulum", "category": "Construction",
                         "short_title": "Construction update", "timestamp": "2026-09-14T12:00:00Z"},
                        {"development_name": "Centro Uno", "city": "Playa del Carmen", "category": "Promo",
                         "short_title": "September incentive", "timestamp": "2026-09-13T12:00:00Z"},
                    ],
                }))
                page.goto(f"http://127.0.0.1:{server.server_port}/pulse-es.html")
                page.get_by_role("heading", name="Construction update").wait_for()
                self.assertEqual(page.locator(".pulse-title").inner_text(), "Pulso del mercado")
                self.assertEqual(page.locator("[data-pulse-market-select]").get_attribute("aria-label"), "Filtrar por mercado")
                self.assertEqual(page.locator("[data-pulse-search]").get_attribute("aria-label"), "Buscar titulares y desarrollos")
                self.assertEqual(page.locator("[data-pulse-unit-select] option[value='1_bed']").inner_text(), "1 recámara")
                self.assertEqual(page.locator(".pulse-category-button[data-category='Promo'] span").nth(1).inner_text(), "Promoción")
                self.assertIn("USD/m²", page.locator("[data-pulse-price-value]").inner_text())
                self.assertGreater(int(page.locator("[data-pulse-price-total]").inner_text()), 0)
                self.assertEqual(page.locator(".pulse-wire-row").count(), 2)
                page.locator(".pulse-category-button[data-category='Construction']").click()
                self.assertEqual(page.locator(".pulse-wire-row").count(), 1)
                self.assertEqual(page.locator(".pulse-wire-headline").inner_text(), "Construction update")
                page.locator(".pulse-category-button[data-category='Promo']").click()
                self.assertEqual(page.locator(".pulse-wire-row").count(), 1)
                self.assertEqual(page.locator(".pulse-wire-headline").inner_text(), "September incentive")
                self.assertEqual(page.evaluate("window.__casamigoPulseV20Runtime.mountCount"), 1)
            finally:
                browser.close()

    def test_news_processor_construction_galleries_render_and_refresh_in_both_locales(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        first_photos = [
            "https://images.example.test/kokoon-slab-01.jpg",
            "https://images.example.test/kokoon-cabling-02.png",
        ]

        def construction_item(slug, title, urls, timestamp):
            image_markup = "".join(
                f'<img src="{url}" alt="Kokoon construction photo {index + 1}">' for index, url in enumerate(urls)
            )
            return {
                "slug": slug,
                "development_name": "Kokoon Bohemio",
                "city": "Tulum",
                "category": "Construction",
                "short_title": title,
                "twitter_summary": "Construction progress photos from the latest site update.",
                "html_body": f'<div><p>Construction progress report.</p><div class="reai-slider">{image_markup}</div><script>window.pulseGalleryXss=true</script></div>',
                "main_image": urls[0],
                "image_alt": "Kokoon Bohemio construction progress",
                "gallery": [{"url": url, "alt": f"Kokoon construction photo {index + 1}"} for index, url in enumerate(urls)],
                "timestamp": timestamp,
            }

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                for locale, path, photo_label, gallery_label in (
                    ("en", "/", "2 PHOTOS", "Construction photo gallery"),
                    ("es", "/pulse-es.html", "2 FOTOS", "Galería de fotos de construcción"),
                ):
                    payload = {
                        "count": 1,
                        "development_count": 1,
                        "items": [construction_item("kokoon-construction-01", "Kokoon site progress photos", first_photos, "2026-09-24T12:00:00Z")],
                    }
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    def handle_feed(route, _request, news=payload):
                        route.fulfill(json=news)
                    page.route("**/api/news/feed**", handle_feed)
                    page.goto(base + path)
                    page.locator(".pulse-wire-row").first.wait_for()
                    self.assertEqual(page.locator(".pulse-photo-indicator").first.inner_text(), photo_label)
                    page.locator(".pulse-wire-row").first.click()
                    gallery = page.locator(".pulse-photo-gallery")
                    gallery.wait_for()
                    self.assertEqual(gallery.get_attribute("aria-label"), gallery_label)
                    self.assertEqual(page.locator(".pulse-photo-gallery__image").count(), 2)
                    self.assertEqual(page.locator(".pulse-photo-gallery__image").first.get_attribute("src"), first_photos[0])
                    self.assertEqual(page.locator(".pulse-source-body img").count(), 2, "gallery URLs must not be duplicated from html_body")
                    self.assertTrue(page.locator(".pulse-photo-gallery__track").evaluate("e => e.scrollWidth > e.clientWidth"))
                    self.assertFalse(page.evaluate("Boolean(window.pulseGalleryXss)"))
                    page.locator(".pulse-photo-gallery__button--next").click()
                    page.wait_for_function("document.querySelector('.pulse-photo-gallery__track').scrollLeft > 0", timeout=4000)

                    if locale == "en":
                        new_photos = [
                            "https://images.example.test/kokoon-framing-03.jpg",
                            "https://images.example.test/kokoon-concrete-04.png",
                            "https://images.example.test/kokoon-villa-05.jpg",
                        ]
                        payload["count"] = 2
                        payload["items"].insert(0, construction_item(
                            "kokoon-construction-02", "New concrete and framing photos", new_photos, "2026-09-25T12:00:00Z"
                        ))
                        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                        page.get_by_text("New concrete and framing photos", exact=True).wait_for()
                        self.assertEqual(page.locator(".pulse-photo-indicator").first.inner_text(), "3 PHOTOS")
                        page.locator(".pulse-wire-row").first.click()
                        self.assertEqual(page.locator(".pulse-reader-title").inner_text(), "New concrete and framing photos")
                        self.assertEqual(page.locator(".pulse-photo-gallery__image").count(), 3)
                    self.assertEqual(errors, [])
                    page.close()
            finally:
                browser.close()

    def test_pulse_v20_duplicate_script_load_does_not_remount_root(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page()
                page.route("**/api/news/feed**", lambda route: route.fulfill(json={"count": 0, "items": []}))
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                page.locator("[data-pulse-reader-empty]").wait_for()
                page.evaluate("window.__pulseRootBefore = document.querySelector('[data-casamigo-pulse]')")
                page.add_script_tag(url=f"http://127.0.0.1:{server.server_port}/pulse_dashboard.js")
                page.add_script_tag(url=f"http://127.0.0.1:{server.server_port}/pulse_dashboard.js")
                self.assertEqual(page.evaluate("window.__casamigoPulseV20Runtime.mountCount"), 1)
                self.assertTrue(page.evaluate("window.__pulseRootBefore === document.querySelector('[data-casamigo-pulse]')"))
                self.assertEqual(page.locator("[data-casamigo-pulse]").count(), 1)
            finally:
                browser.close()

    def test_listing_news_panel_renders_the_source_document(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page()
                page.route("**/api/news/listing/maia**", lambda route: route.fulfill(json={
                    "listing": "maia",
                    "count": 1,
                    "items": [{
                        "short_title": "Maia publishes construction report",
                        "development_name": "Maia",
                        "category": "Construction",
                        "twitter_summary": "The second-level slab is complete.",
                        "html_body": "<article><h3>Source document</h3><p>Construction report detail.</p><script>window.newsXSS=true</script></article>",
                        "timestamp": "2026-09-24T12:00:00Z",
                    }],
                }))
                page.route("**/api/news/feed**", lambda route: route.fulfill(json={"count": 0, "items": []}))
                page.goto(base + "/")
                page.evaluate("""(base) => {
                  history.replaceState({}, '', '/property/maia');
                  const panel = document.createElement('section');
                  panel.className = 'listing-news';
                  panel.dataset.casamigoListingNews = '';
                  panel.dataset.apiOrigin = base;
                  document.body.append(panel);
                  const script = document.createElement('script');
                  script.src = base + '/listing_news.js';
                  document.body.append(script);
                }""", base)
                page.get_by_text("Maia publishes construction report").wait_for()
                page.get_by_text("Read the update document").click()
                self.assertIn("Construction report detail.", page.locator(".listing-news-document-body").inner_text())
                self.assertEqual(page.locator(".listing-news-document-body script").count(), 0)
                self.assertFalse(page.evaluate("Boolean(window.newsXSS)"))
            finally:
                browser.close()

    def test_home_market_desk_connects_verified_shortlist_to_grounded_city_signal(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                desk_payload = {
                    "schema_version": 1,
                    "generated_at": "2026-09-25T12:00:00Z",
                    "city_briefs_as_of": "2026-09-21T11:30:00Z",
                    "pulse_as_of": "2026-09-24T17:00:00Z",
                    "regional": {"active_developments": 723, "priced_developments": 314, "history_developments": 352},
                    "cities": [
                        {
                            "city": "Playa del Carmen", "slug": "playa-del-carmen", "as_of": "2026-09-21T11:30:00Z",
                            "brief_status": "current", "market_state": "Selective growth",
                            "thesis": "Buyers have more choice in well-located neighborhoods.",
                            "tailwinds": ["Demand remains healthy in established areas."],
                            "headwinds": ["Full unit-level availability is not exposed."],
                            "research_confidence": "High", "grounding_source_count": 32,
                            "known_gaps": ["Utility detail remains uneven."],
                            "pricing_coverage": {"priced": 118, "total": 185, "percent": 64},
                            "pulse_metrics": [{"currency": "USD", "unit_type": "1_bed", "median_price_sqm": 4600,
                                "p25_price_sqm": 4100, "p75_price_sqm": 5200, "development_count": 18,
                                "total_developments": 185, "fresh_development_count": 18,
                                "trend_state": "insufficient_history", "matched_developments": 1}],
                            "listings": [{"id": f"pdc{i + 1}", "name": f"Casa Centro {i + 1}", "url": f"https://www.casamigo.net/property/casa-centro-{i + 1}",
                                "image_url": "https://cdn.casamigo.net/casa.webp", "image_alt": f"Casa Centro {i + 1} exterior",
                                "neighborhood": "Centro", "price_usd_min": 150000 + i * 1000, "price_usd_max": 220000 + i * 1000,
                                "brief_label": "New to this brief", "editorial_category": "Value Opportunity"} for i in range(4)],
                            "browse_url": "https://www.casamigo.net/properties",
                        },
                        {"city": "Puerto Morelos", "slug": "puerto-morelos", "brief_status": "refresh_failed",
                         "pricing_coverage": {"priced": 12, "total": 18, "percent": 67}, "pulse_metrics": [], "listings": []},
                        *[{"city": city, "slug": slug, "brief_status": "missing", "pulse_metrics": [], "listings": []}
                          for city, slug in (("Tulum", "tulum"), ("Cancún", "cancun"), ("Cozumel", "cozumel"), ("Bacalar", "bacalar"))],
                    ],
                }
                news_payload = {"count": 1, "items": [{"city": "Playa del Carmen", "development_name": "Casa Centro",
                    "category": "Price", "short_title": "Casa Centro publishes a new price list",
                    "twitter_summary": "New published asking-price list for this development.",
                    "timestamp": "2026-09-24T12:00:00Z", "pdf_url": "https://cdn.casamigo.net/casa-list.pdf",
                    "property_url": "https://www.casamigo.net/property/casa-centro"}]}
                page.route("**/api/news/home-market-desk", lambda route: route.fulfill(json=desk_payload))
                page.route("**/api/news/feed**", lambda route: route.fulfill(json=news_payload))
                page.goto(base + "/")
                hero_fragment = (ROOT / "webflow" / "home_market_desk_hero.html").read_text(encoding="utf-8")
                desk_fragments = [
                    (ROOT / "webflow" / name).read_text(encoding="utf-8")
                    for name in (
                        "home_market_desk_intro.html",
                        "home_market_desk_brief.html",
                        "home_market_desk_discovery.html",
                        "home_market_desk_updates.html",
                    )
                ]
                desk_fragment = (
                    desk_fragments[0]
                    + '<div class="hmd-workspace">'
                    + desk_fragments[1]
                    + desk_fragments[2]
                    + "</div>"
                    + desk_fragments[3]
                )
                page.evaluate("""({base, heroHtml, deskHtml}) => {
                  window.__pendingHmdFetch = [];
                  window.fetch = url => new Promise(resolve => window.__pendingHmdFetch.push(() => resolve(new Response(JSON.stringify(String(url.url || url).includes('home-market-desk') ? window.__deskReply : window.__newsReply), {status: 200, headers: {'content-type':'application/json'}}))));
                  window.__deskReply = null; window.__newsReply = null;
                  window.fixtureHero = heroHtml; window.fixtureDesk = deskHtml;
                  const hero = document.createElement('section'); hero.className = 'section-home-hero';
                  const banner = document.createElement('div'); banner.className = 'home-banner';
                  const frame = document.createElement('div'); frame.className = 'section-inner home-hero';
                  const content = document.createElement('div'); content.className = 'content-box home-hero';
                  const intro = document.createElement('div'); intro.className = 'text-block-20';
                  intro.textContent = '13,000+ listings analyzed for value, velocity, risk, and true investment potential.';
                  const buttonRow = document.createElement('div'); buttonRow.className = 'button-container';
                  const image = document.createElement('div'); image.className = 'image-box home-hero';
                  content.append(intro, buttonRow); frame.append(content, image); banner.append(frame); hero.append(banner);
                  document.body.append(hero);
                  frame.insertAdjacentHTML('afterend', window.fixtureHero);
                    const old = document.createElement('section'); old.className = 'cri-root home-market-desk'; old.dataset.hmdRoot = ''; old.setAttribute('aria-label', 'Riviera Maya buyer market brief'); old.innerHTML = window.fixtureDesk; document.body.append(old);
                  window.scaffoldBeforeScript = {
                    cityTabs: old.querySelectorAll('.hmd-city-tab').length,
                    heroCities: old.parentElement.querySelectorAll('[data-hmd-hero-city] option').length,
                    currencies: old.querySelectorAll('[data-hmd-currency] option').length,
                    unitOptions: old.querySelectorAll('[data-hmd-unit] option').length,
                    seedProperty: old.querySelector('[data-hmd-property-template]')?.textContent || '',
                    seedImage: old.querySelector('[data-hmd-property-img]')?.getAttribute('src') || '',
                    seedImageAlt: old.querySelector('[data-hmd-property-img]')?.getAttribute('alt') || '',
                    seedUpdate: old.querySelector('[data-hmd-update-template]')?.textContent || '',
                    heroActive: document.querySelector('[data-hmd-active]')?.textContent || '',
                    heroPriced: document.querySelector('[data-hmd-priced]')?.textContent || '',
                    heroCoverage: document.querySelector('[data-hmd-coverage]')?.textContent || '',
                    heroNewsCount: document.querySelector('[data-hmd-news-count]')?.textContent || '',
                    heroPrice: document.querySelector('[data-hmd-hero-price]')?.textContent || '',
                    heroPriceNote: document.querySelector('[data-hmd-hero-price-note]')?.textContent || '',
                    heroAsOf: document.querySelector('[data-hmd-hero-asof]')?.textContent || '',
                    intro: intro.textContent,
                    wrapperHasDesk: old.matches('[data-hmd-root].cri-root.home-market-desk')
                  };
                  const script = document.createElement('script'); script.src = base + '/home_market_desk.js';
                  document.body.append(script);
                }""", {"base": base, "heroHtml": hero_fragment, "deskHtml": desk_fragment})
                scaffold = page.evaluate("window.scaffoldBeforeScript")
                self.assertEqual(scaffold["cityTabs"], 6)
                self.assertEqual(scaffold["heroCities"], 6)
                self.assertEqual(scaffold["currencies"], 2)
                self.assertEqual(scaffold["unitOptions"], 7)
                self.assertIn("The Village", scaffold["seedProperty"])
                self.assertIn("$407,663–$658,450 USD", scaffold["seedProperty"])
                self.assertIn("6983c256791b10ae3a7ee1be_31-1200w_400px_thumb.webp", scaffold["seedImage"])
                self.assertIn("bedroom interior at the village", scaffold["seedImageAlt"].lower())
                self.assertIn("Latest development update", scaffold["seedUpdate"])
                self.assertTrue(scaffold["wrapperHasDesk"])
                self.assertEqual(scaffold["intro"], "13,000+ listings analyzed for value, velocity, risk, and true investment potential.")
                page.wait_for_function("window.__pendingHmdFetch && window.__pendingHmdFetch.length === 2")
                self.assertEqual(page.locator(".hmd-city-tab").count(), 6)
                self.assertFalse(page.locator("[data-hmd-property-template]").is_visible())
                self.assertFalse(page.locator("[data-hmd-update-template]").is_visible())
                self.assertEqual(page.locator("[data-hmd-active]").inner_text(), scaffold["heroActive"])
                self.assertEqual(page.locator("[data-hmd-priced]").inner_text(), scaffold["heroPriced"])
                self.assertEqual(page.locator("[data-hmd-coverage]").inner_text(), scaffold["heroCoverage"])
                self.assertEqual(page.locator("[data-hmd-news-count]").inner_text(), scaffold["heroNewsCount"])
                self.assertEqual(page.locator("[data-hmd-hero-price]").inner_text(), scaffold["heroPrice"])
                self.assertEqual(page.locator("[data-hmd-hero-asof]").inner_text(), scaffold["heroAsOf"])
                page.evaluate("news => { window.__newsReply = news; window.__pendingHmdFetch.splice(1, 1).forEach(resolve => resolve()); }", news_payload)
                page.wait_for_function("document.querySelector('[data-hmd-news-count]')?.textContent === '1'")
                self.assertEqual(page.locator("[data-hmd-news-count]").inner_text(), "1")
                self.assertEqual(page.locator("[data-hmd-hero-price]").inner_text(), scaffold["heroPrice"])
                self.assertEqual(page.locator("[data-hmd-hero-asof]").inner_text(), scaffold["heroAsOf"])
                page.evaluate("desk => { window.__deskReply = desk; window.__pendingHmdFetch.splice(0).forEach(resolve => resolve()); }", desk_payload)
                page.get_by_role("heading", name="Find the market. Then the right home.").wait_for()
                self.assertEqual(page.locator(".cri-root").count(), 1)
                self.assertEqual(page.locator(".cri-root.home-market-desk[data-hmd-root]").count(), 1)
                self.assertEqual(page.locator(".hmd-hero-band").count(), 1)
                page.evaluate("""([desk, news]) => {
                  window.fetch = url => Promise.resolve(new Response(
                    JSON.stringify(String(url.url || url).includes('home-market-desk') ? desk : news),
                    {status: 200, headers: {'content-type': 'application/json'}}
                  ));
                  document.dispatchEvent(new Event('visibilitychange'));
                }""", [desk_payload, news_payload])
                page.wait_for_timeout(50)
                self.assertEqual(page.locator(".cri-root.home-market-desk[data-hmd-root]").count(), 1)
                self.assertEqual(page.locator(".hmd-hero-band").count(), 1)
                self.assertEqual(page.locator(".section-home-hero .text-block-20").inner_text(), scaffold["intro"])
                self.assertIn("723", page.locator(".chr-rail").inner_text())
                self.assertIn("314", page.locator(".chr-rail").inner_text())
                self.assertEqual(page.locator(".chr-rail .chr-item:nth-child(3) .chr-value").inner_text(), "1")
                self.assertIn("4,600 USD/m²", page.locator(".hmd-hero-price-value").inner_text())
                self.assertIn("Casa Centro publishes a new price list", page.locator(".hmd-hero-source-title").inner_text())
                self.assertEqual(page.locator("[data-hmd-active]").inner_text(), "723")
                self.assertEqual(page.locator("[data-hmd-priced]").inner_text(), "314")
                self.assertNotEqual(page.locator("[data-hmd-hero-price]").inner_text(), scaffold["heroPrice"])
                self.assertIn("SEP 24", page.locator("[data-hmd-hero-asof]").inner_text().upper())
                self.assertEqual(page.locator(".chr-rail").evaluate("el => el.parentElement.className"), "hmd-hero-band-inner")
                self.assertEqual(page.locator(".hmd-hero-live").evaluate("el => el.parentElement.className"), "hmd-hero-band-inner")
                self.assertGreaterEqual(page.locator(".hmd-hero-band").bounding_box()["width"], 1390)
                self.assertEqual(page.locator(".section-inner.home-hero > .image-box.home-hero").count(), 1)
                self.assertEqual(page.locator(".section-inner.home-hero").evaluate("el => el.nextElementSibling.classList.contains('hmd-hero-band')"), True)
                self.assertIn("$150,000–$220,000 USD", page.locator(".hmd-discovery").inner_text())
                self.assertIn("WEEKLY CITY BRIEF", page.locator(".hmd-brief").inner_text())
                self.assertIn("Casa Centro publishes a new price list", page.locator(".hmd-updates").inner_text())
                self.assertIn("not a confirmation of unit-level availability", page.locator(".hmd-discovery").inner_text())
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template])").count(), 4)
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template]) img").count(), 4)
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template]) img").first.get_attribute("src"), "https://cdn.casamigo.net/casa.webp")
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template]) [data-hmd-property-name]").all_text_contents(), [f"Casa Centro {i}" for i in range(1, 5)])
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template]) [data-hmd-property-image]").first.get_attribute("href"), "https://www.casamigo.net/property/casa-centro-1")
                self.assertEqual(page.locator(".hmd-city-tab").count(), 6)
                self.assertGreaterEqual(float(page.locator(".hmd-city-name").first.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")), 14)
                self.assertEqual(page.locator(".home-market-desk > .hmd-heading .hmd-title").evaluate("el => getComputedStyle(el).fontFamily"), page.locator("body").evaluate("el => getComputedStyle(el).fontFamily"))
                self.assertEqual(page.locator(".hmd-brief").evaluate("el => getComputedStyle(el).backgroundColor"), "rgb(0, 0, 0)")
                brief_height = page.locator(".hmd-brief").bounding_box()["height"]
                discovery_height = page.locator(".hmd-discovery").bounding_box()["height"]
                self.assertLessEqual(abs(brief_height - discovery_height), 1)
                page.locator(".hmd-hero-city-select").select_option("tulum")
                self.assertEqual(page.locator(".hmd-city-tab.is-active").get_attribute("data-city"), "tulum")
                page.locator(".hmd-city-tab[data-city='puerto-morelos']").click()
                self.assertIn("refresh failed", page.locator(".hmd-brief").inner_text().lower())
                self.assertEqual(page.locator(".hmd-property:not([data-hmd-property-template])").count(), 0)
                self.assertIn("Browse properties", page.locator(".hmd-discovery").inner_text())
                page.set_viewport_size({"width": 768, "height": 900})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                tablet_columns = page.locator(".hmd-workspace").evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length")
                self.assertEqual(tablet_columns, 1)
                page.set_viewport_size({"width": 375, "height": 812})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                mobile_columns = page.locator(".hmd-city-nav").evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length")
                self.assertEqual(mobile_columns, 2)
                self.assertGreaterEqual(page.locator(".hmd-city-tab").first.bounding_box()["height"], 68)
                self.assertGreaterEqual(float(page.locator(".hmd-city-name").first.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")), 14)
                self.assertEqual(errors, [])

                cached_page = browser.new_page(viewport={"width": 1280, "height": 900})
                cached_page.goto(base + "/")
                cached_page.evaluate("payload => localStorage.setItem('casamigo-home-market-desk-v1', JSON.stringify({saved_at: Date.now(), desk: payload}))", desk_payload)
                cached_page.route("**/api/news/home-market-desk**", lambda route: route.abort())
                cached_page.route("**/api/news/feed**", lambda route: route.abort())
                cached_page.evaluate("""({base, html}) => {
                  const old = document.createElement('section'); old.className = 'cri-root home-market-desk'; old.dataset.hmdRoot = ''; old.setAttribute('aria-label', 'Riviera Maya buyer market brief'); old.innerHTML = html; document.body.append(old);
                  const script = document.createElement('script'); script.src = base + '/home_market_desk.js'; document.body.append(script);
                }""", {"base": base, "html": desk_fragment})
                cached_page.get_by_role("heading", name="Find the market. Then the right home.").wait_for()
                self.assertIn("LAST LOADED BRIEF · RECONNECTING", cached_page.locator(".hmd-updated").inner_text())
                self.assertNotIn("temporarily unavailable", cached_page.locator(".home-market-desk").inner_text().lower())

                offline_page = browser.new_page(viewport={"width": 1280, "height": 900})
                offline_page.goto(base + "/")
                offline_page.route("**/api/news/home-market-desk**", lambda route: route.abort())
                offline_page.route("**/api/news/feed**", lambda route: route.abort())
                offline_page.evaluate("""({base, html}) => {
                  const old = document.createElement('section'); old.className = 'cri-root home-market-desk'; old.dataset.hmdRoot = ''; old.setAttribute('aria-label', 'Riviera Maya buyer market brief'); old.innerHTML = html; document.body.append(old);
                  const script = document.createElement('script'); script.src = base + '/home_market_desk.js'; document.body.append(script);
                }""", {"base": base, "html": desk_fragment})
                offline_page.locator(".home-market-desk").wait_for()
                self.assertEqual(offline_page.locator(".cri-root.home-market-desk[data-hmd-root]").count(), 1)
                offline_page.get_by_role("button", name="Try again").wait_for()
                self.assertFalse(offline_page.locator("[data-hmd-property-template]").is_visible())
                self.assertFalse(offline_page.locator("[data-hmd-update-template]").is_visible())

                late_page = browser.new_page(viewport={"width": 1280, "height": 900})
                late_page.goto(base + "/")
                late_page.evaluate("""(base) => {
                  window.__lateFetches = [];
                  window.fetch = url => new Promise(resolve => window.__lateFetches.push(() => resolve(new Response(
                    JSON.stringify(String(url.url || url).includes('home-market-desk') ? window.__lateDesk : window.__lateNews),
                    {status: 200, headers: {'content-type': 'application/json'}}
                  ))));
                  const script = document.createElement('script');
                  script.src = base + '/home_market_desk.js';
                  document.body.append(script);
                }""", base)
                late_page.wait_for_function("window.__lateFetches && window.__lateFetches.length === 2")
                late_page.evaluate("([desk, news]) => { window.__lateDesk = desk; window.__lateNews = news; window.__lateFetches.splice(0).forEach(resolve => resolve()); }", [desk_payload, news_payload])
                late_page.wait_for_function("localStorage.getItem('casamigo-home-market-desk-v1') !== null")
                late_page.evaluate("""({base, heroHtml, deskHtml}) => {
                  const section = document.createElement('section'); section.className = 'section-home-hero';
                  const banner = document.createElement('div'); banner.className = 'home-banner';
                  const frame = document.createElement('div'); frame.className = 'section-inner home-hero';
                  const content = document.createElement('div'); content.className = 'content-box home-hero';
                  const intro = document.createElement('div'); intro.className = 'text-block-20'; intro.textContent = 'Native localized hero copy';
                  content.append(intro); frame.append(content); banner.append(frame); section.append(banner); document.body.append(section);
                  frame.insertAdjacentHTML('afterend', heroHtml);
                  const root = document.createElement('section'); root.className = 'cri-root home-market-desk'; root.dataset.hmdRoot = '';
                  root.setAttribute('aria-label', 'Riviera Maya buyer market brief'); root.innerHTML = deskHtml;
                  window.__lateRoot = root; document.body.append(root);
                }""", {"base": base, "heroHtml": hero_fragment, "deskHtml": desk_fragment})
                late_page.locator(".hmd-property:not([data-hmd-property-template])").first.wait_for()
                self.assertEqual(late_page.locator(".hmd-property:not([data-hmd-property-template])").count(), 4)
                self.assertEqual(late_page.locator("[data-hmd-active]").inner_text(), "723")
                self.assertEqual(late_page.locator("[data-hmd-hero-price]").inner_text(), "4,600 USD/m²")
                self.assertTrue(late_page.evaluate("window.__lateRoot === document.querySelector('[data-hmd-root]')"))
                self.assertEqual(late_page.locator(".cri-root.home-market-desk[data-hmd-root]").count(), 1)
            finally:
                browser.close()

    def test_properties_widgets_use_collection_html_with_localized_inline_script(self):
        source = (ROOT / "webflow" / "properties_widgets.html").read_text(encoding="utf-8")
        self.assertIn("<style>", source)
        self.assertIn("<script>", source)
        self.assertNotIn("<script src=", source)
        self.assertIn("PULSO DEL MERCADO", source)
        self.assertIn("PULSE SNAPSHOT", source)
        self.assertIn("recámara", source)
        self.assertIn("prefers-reduced-motion", source)
        self.assertIn("data-pulse-widget-title", source)
        self.assertNotIn("VELOCITY PEAK", source)
        self.assertNotIn("70% SOLD", source)

    def test_properties_cms_embedded_pulse_widgets_and_sticky_sidebar(self):
        from playwright.sync_api import sync_playwright
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(self.output)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        desk_payload = {
            "schema_version": 1,
                  "pulse_as_of": "2026-09-26T14:11:24Z",
            "regional": {"active_developments": 723, "priced_developments": 314, "history_developments": 352},
            "cities": [
                {"city": "Playa del Carmen", "slug": "playa-del-carmen", "brief_status": "current",
                 "pricing_coverage": {"priced": 118, "total": 185, "percent": 64},
                 "pulse_metrics": [{"currency": "USD", "unit_type": "1_bed", "median_price_sqm": 4769.5, "development_count": 16}]},
                {"city": "Tulum", "slug": "tulum", "brief_status": "current",
                 "pricing_coverage": {"priced": 189, "total": 360, "percent": 52},
                 "pulse_metrics": [{"currency": "USD", "unit_type": "1_bed", "median_price_sqm": 2964, "development_count": 31}]},
                {"city": "Cancún", "slug": "cancun", "brief_status": "current", "pricing_coverage": {"priced": 10, "total": 21, "percent": 48},
                 "pulse_metrics": [{"currency": "MXN", "unit_type": "3_bed", "median_price_sqm": 60800, "development_count": 7}]},
                {"city": "Puerto Morelos", "slug": "puerto-morelos", "brief_status": "refresh_failed",
                 "pricing_coverage": {"priced": 12, "total": 18, "percent": 67},
                 "pulse_metrics": [{"currency": "USD", "unit_type": "1_bed", "median_price_sqm": 6147.65, "development_count": 3}]},
                {"city": "Cozumel", "slug": "cozumel", "brief_status": "current", "pricing_coverage": {"priced": 4, "total": 6, "percent": 67}, "pulse_metrics": []},
                {"city": "Bacalar", "slug": "bacalar", "brief_status": "current", "pricing_coverage": {"priced": 4, "total": 7, "percent": 57},
                 "pulse_metrics": [{"currency": "MXN", "unit_type": "general", "median_price_sqm": 56000, "development_count": 3}]},
            ],
        }
        widget_source = (ROOT / "webflow" / "properties_widgets.html").read_text(encoding="utf-8")
        embedded_script = re.search(r"<script>(.*?)</script>", widget_source, re.DOTALL).group(1)
        embedded_styles = "\n".join(re.findall(r"<style>(.*?)</style>", widget_source, re.DOTALL))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.route("**/api/news/home-market-desk**", lambda route: route.fulfill(json=desk_payload))
                page.goto(base + "/")
                page.evaluate("""(base) => {
                  const style = document.createElement('style');
                  style.textContent = `*{box-sizing:border-box}body{margin:0;font:16px Arial}#fixture-scroll{height:700px;overflow:auto}.main-wrapper{max-width:1280px;margin:0 auto;padding:24px}.div-block-71{position:static;min-height:0;display:grid;grid-template-columns:320px minmax(0,1fr);gap:32px;align-items:start}.sidebar-properties{position:sticky;top:104px;max-height:calc(100vh - 124px);overflow-y:auto}.property-grid{min-height:1600px}.intel-related-location{display:flex;gap:8px;align-items:center;margin-bottom:12px}.intel-related-meta{padding:6px 10px;border-radius:999px}@media(max-width:991px){.div-block-71{grid-template-columns:minmax(0,1fr)}.sidebar-properties{position:static;top:auto;max-height:none;overflow:visible}}`;
                  document.head.append(style);
                  const hero = document.createElement('header'); hero.className = 'section-properties-hero';
                  const band = document.createElement('section'); band.className = 'properties-pulse-ticker';
                  const label = document.createElement('div'); label.className = 'properties-pulse-ticker__label';
                  const asof = document.createElement('span'); asof.setAttribute('data-properties-pulse-asof',''); asof.textContent = 'PULSE SNAPSHOT · LOADING'; label.append(asof);
                  const viewport = document.createElement('div'); viewport.className = 'properties-pulse-ticker__viewport';
                  const track = document.createElement('div'); track.className = 'properties-pulse-ticker__track';
                  const group = document.createElement('div'); group.className = 'properties-pulse-ticker__group';
                  const clone = document.createElement('div'); clone.className = 'properties-pulse-ticker__group'; clone.setAttribute('aria-hidden','true');
                  for (const [slug, label] of [['playa-del-carmen','Playa del Carmen'],['tulum','Tulum'],['cancun','Cancún'],['puerto-morelos','Puerto Morelos'],['cozumel','Cozumel'],['bacalar','Bacalar']]) {
                    const chip = document.createElement('a'); chip.className = 'properties-pulse-ticker__chip'; chip.href = '/cities/' + slug; chip.setAttribute('data-pulse-city',slug);
                    const name = document.createElement('span'); name.textContent = label;
                    const value = document.createElement('span'); value.setAttribute('data-pulse-city-value',''); value.textContent = 'Loading';
                    const sample = document.createElement('small'); sample.setAttribute('data-pulse-city-sample',''); sample.textContent = 'Loading';
                    chip.append(name,value,sample); group.append(chip);
                    const copy = document.createElement('div'); copy.className = 'properties-pulse-ticker__chip'; copy.setAttribute('data-pulse-city',slug);
                    const copyName = document.createElement('span'); copyName.textContent = label;
                    const copyValue = document.createElement('span'); copyValue.setAttribute('data-pulse-city-value',''); copyValue.textContent = 'Loading';
                    copy.append(copyName,copyValue); clone.append(copy);
                  }
                  track.append(group,clone);
                  viewport.append(track); band.append(label,viewport); hero.append(band);
                  const main = document.createElement('main'); main.id = 'results-anchor'; main.className = 'main-wrapper';
                  const column = document.createElement('div'); column.className = 'div-block-71';
                  const sidebar = document.createElement('aside'); sidebar.className = 'sidebar-properties';
                  const widget = document.createElement('section'); widget.className = 'market-depth-widget properties-pulse-sidebar'; widget.setAttribute('data-pulse-widget','');
                  const asofWidget = document.createElement('small'); asofWidget.setAttribute('data-pulse-widget-asof','');
                  const titleWidget = document.createElement('h3'); titleWidget.setAttribute('data-pulse-widget-title','');
                  const mainWidget = document.createElement('strong'); mainWidget.setAttribute('data-pulse-widget-main','');
                  const detailWidget = document.createElement('p'); detailWidget.setAttribute('data-pulse-widget-detail','');
                  const noteWidget = document.createElement('p'); noteWidget.setAttribute('data-pulse-widget-note','');
                  const linkWidget = document.createElement('a'); linkWidget.setAttribute('data-pulse-widget-link','');
                  widget.append(asofWidget,titleWidget,mainWidget,detailWidget,noteWidget,linkWidget);
                  const form = document.createElement('form'); form.id = 'wf-form-Fitler-Form';
                  const select = document.createElement('select'); select.id = 'field-Location';
                  for (const [value,label] of [['','All locations'],['Tulum','Tulum']]) { const option=document.createElement('option'); option.value=value; option.textContent=label; select.append(option); }
                  form.append(select); sidebar.append(widget,form); column.append(sidebar);
                  const cards = document.createElement('div'); cards.className = 'property-grid';
                  const card = document.createElement('article'); card.className = 'property-card';
                  const body = document.createElement('div'); body.className = 'property-card-body'; body.style.display = 'flex'; body.style.flexDirection = 'column';
                  const location = document.createElement('div'); location.className = 'intel-related-location';
                  const city = document.createElement('div'); city.className = 'intel-related-meta'; city.textContent = 'Playa del Carmen';
                  const neighborhood = document.createElement('div'); neighborhood.className = 'intel-related-meta'; neighborhood.textContent = 'Centro'; location.append(city,neighborhood);
                  const title = document.createElement('div'); title.className = 'property-card-body-top-row';
                  const name = document.createElement('h2'); name.textContent = 'Constituyentes 80'; title.append(name);
                  body.append(location,title); card.append(body); cards.append(card); column.append(cards); main.append(column);
                  const scroller = document.createElement('div'); scroller.id = 'fixture-scroll'; scroller.append(main);
                  document.body.append(hero,scroller);
                }""", base)
                page.add_style_tag(content=embedded_styles)
                page.add_script_tag(content=embedded_script)
                page.locator("[data-properties-pulse-asof]").filter(has_text="PULSE SNAPSHOT").wait_for()
                self.assertIn("sep 26", page.locator("[data-properties-pulse-asof]").inner_text().lower())
                self.assertEqual(page.locator(".properties-pulse-ticker__track").evaluate("el => getComputedStyle(el).animationName"), "casamigo-market-pulse-marquee")
                self.assertEqual(page.locator(".properties-pulse-ticker__track").evaluate("el => getComputedStyle(el).animationDuration"), "48s")
                self.assertEqual(page.locator("[data-pulse-city]").count(), 12)
                self.assertEqual(page.locator("[aria-hidden='true'] [data-pulse-city]").count(), 6)
                self.assertEqual(page.locator(".properties-pulse-ticker__track").evaluate("el => el.children.length"), 2)
                self.assertIn("4,770 USD/m²", page.locator('[data-pulse-city="playa-del-carmen"]').first.inner_text())
                self.assertIn("60,800 MXN/m²", page.locator('[data-pulse-city="cancun"]').first.inner_text())
                self.assertIn("Price coverage 4/6", page.locator('[data-pulse-city="cozumel"]').first.inner_text())
                self.assertEqual(page.locator("[data-pulse-widget]").count(), 1)
                widget = page.locator("[data-pulse-widget]")
                self.assertEqual(widget.evaluate("el => Math.round(el.getBoundingClientRect().height)"), 180)
                self.assertIn("723 active developments", widget.inner_text())
                self.assertNotIn("70% SOLD", page.locator("body").inner_text())
                # The location block is the first card child, before the title.
                self.assertEqual(page.locator(".property-card-body").evaluate("el => el.firstElementChild.classList.contains('intel-related-location')"), True)
                self.assertEqual(page.locator(".sidebar-properties").evaluate("el => getComputedStyle(el).position"), "sticky")
                self.assertEqual(page.locator(".div-block-71").evaluate("el => getComputedStyle(el).position"), "static")
                page.locator("#field-Location").select_option("Tulum")
                self.assertIn("2,964 USD/m²", widget.inner_text())
                self.assertIn("city outlook", widget.inner_text())
                page.locator("#fixture-scroll").evaluate("el => el.scrollTop = 900")
                self.assertEqual(page.locator(".sidebar-properties").evaluate("el => Math.round(el.getBoundingClientRect().top - document.querySelector('#fixture-scroll').getBoundingClientRect().top)"), 104)
                page.set_viewport_size({"width": 390, "height": 844})
                self.assertEqual(page.locator(".sidebar-properties").evaluate("el => getComputedStyle(el).position"), "static")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.emulate_media(reduced_motion="reduce")
                self.assertEqual(page.locator(".properties-pulse-ticker__track").evaluate("el => getComputedStyle(el).animationName"), "none")
            finally:
                browser.close()

    def test_properties_page_scoped_overflow_fix_restores_sticky_and_prevents_gutter(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 768, "height": 1024})
                page.set_content("""
                  <!doctype html><html><head><style>
                    *{box-sizing:border-box}html,body{margin:0;width:100%}
                    .page-wrapper{display:flex;flex-direction:column;width:100%;overflow:hidden}
                    .page-wrapper.properties-page-overflow{overflow-x:clip;overflow-y:visible}
                    #results-anchor{display:grid;width:100%;grid-template-columns:minmax(0,1.65fr) minmax(250px,.95fr);gap:16px;align-items:stretch}
                    .listing{min-height:2600px}.side-column{align-self:stretch}
                    .sidebar-properties{position:sticky;top:104px;max-height:calc(100vh - 124px);overflow:auto}
                    .sidebar-properties>div{height:600px}
                    @media(min-width:992px){#results-anchor{width:calc(100% - 70px);margin:0 20px 40px 50px;grid-template-columns:minmax(0,2.25fr) minmax(320px,.5fr)}}
                    @media(max-width:991px){#results-anchor{width:100%;margin:0}}
                  </style></head><body><div class="page-wrapper"><main id="results-anchor"><div class="listing"></div><aside class="side-column"><div class="sidebar-properties"><div>Filters</div></div></aside></main></div></body></html>
                """)
                page.evaluate("window.scrollTo(0, 700)")
                without_fix = page.locator(".sidebar-properties").evaluate("el => Math.round(el.getBoundingClientRect().top)")
                page.locator(".page-wrapper").evaluate("el => el.classList.add('properties-page-overflow')")
                page.evaluate("window.scrollTo(0, 701)")
                with_fix = page.locator(".sidebar-properties").evaluate("el => Math.round(el.getBoundingClientRect().top)")
                self.assertLess(without_fix, 104)
                self.assertEqual(with_fix, 104)
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.set_viewport_size({"width": 1440, "height": 900})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
