"""The weekly lane's caller: compose a manifest, pin it, ask for a generation.

The 2026-11-30 week is the reason these tests exist. One key reached zero and the
article was recorded as a writer failure, because nothing in the lane could tell
"the evidence was not read" from "the writer refused". The new caller has two
cheap, checkable paths:

* `--preflight` composes the manifest, writes the brief it would send and stops
  before `POST /v1/generations` — no paid generation, nothing published;
* a provider or service failure is written as an envelope the health monitor can
  read, with the code, instead of a bare exit status.

No network: the HTTP call is replaced by a routing fake.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from reaiupdate.scripts import run_editorial_generation as lane
from reaiupdate.scripts import weekly_article_report as report

HASH = "sha256:" + "a" * 64
TENANT = "cust_disposable_intake"
PROJECT = "cmxfcvujg000moyz1sajxfhlx"

BRIEF = {
    "tenant": "susimacdonald",
    "destination": {
        "adapter": "wix_blog",
        "site_id": "site_cms",
        "domain": "www.susimacdonald.com",
    },
    "mode": "brief",
    "format": "article",
    "locales": ["en", "es"],
    "topic": {
        "question": "What does the Tulum price correction mean for buyers?",
        "angle": "The correction is real; the rental case is not better.",
        "primary_keyword": "Riviera Maya real estate market",
        "cluster": "Tulum market",
    },
    "evidence": {
        "source_urls": [f"https://example.org/story-{index}" for index in range(12)],
        "min_sources": 3,
        "context": "The research reads a corrective market.",
    },
    "voice": "susi",
    "target": {"mode": "auto"},
    "policy": {
        "approval": "none",
        "publish": True,
        "min_words": 700,
        "max_words": 1600,
        "fact_check_rounds": 2,
        "on_unverified": "hold",
        "deadline_seconds": 1200,
    },
    "idempotency_key": "susi-2026-W49-editorial",
    "metadata": {"lead_city": "Tulum", "lead_title": "Prices fall"},
}


def manifest_document(**overrides) -> dict:
    document = {
        "schemaVersion": "manifest/1",
        "id": "m_disposable_0001",
        "hash": HASH,
        "tenantId": TENANT,
        "siteId": None,
        "purpose": "article",
        "pins": {
            "context": {"profileRevision": 3},
            "knowledge": {"documentId": "k_1", "revision": 2, "acceptedRevision": 2},
            "crawl": [],
            "research": [],
        },
        "business": {},
        "withdrawn": [],
        "passages": [
            {
                "passageId": "p1",
                "runId": None,
                "sourceId": "src_1",
                "kind": "crawl",
                "url": "https://example.org/tulum",
                "title": "Tulum prices",
                "publisher": "example.org",
                "publishedAt": None,
                "fetchedAt": "2026-12-05T04:10:00Z",
                "contentHash": "sha256:" + "b" * 64,
                "language": "en",
                "quote": "Average condo prices in Tulum fell 48 percent from their 2023 peak.",
                "internalUseOnly": False,
            }
        ],
        "conflicts": [],
        "gaps": [
            {
                "field": "crawl_unavailable",
                "why": "no crawl records were supplied, so no page of the tenant's own site could be quoted",
            },
            {
                "field": "research_unavailable",
                "why": 'a "article" needs a finished research run, and none was supplied',
            },
        ],
        "createdAt": "2026-12-08T10:00:00.000Z",
        "expiresAt": "2027-01-07T10:00:00.000Z",
    }
    document.update(overrides)
    return document


class FakeProvider:
    """A provider whose answers are a dictionary, and which records every call."""

    def __init__(self, *, document=None, compose_error=None):
        self.document = document if document is not None else manifest_document()
        self.compose_error = compose_error
        self.calls: list[tuple[str, str, dict | None]] = []
        self.params: list[dict | None] = []

    def __call__(self, method, url, *, token, body=None, params=None, timeout=60.0,
                 code_prefix, what):
        self.calls.append((method, url, body))
        self.params.append(params)
        if method == "POST" and url.endswith("/v1/manifests"):
            if self.compose_error:
                raise self.compose_error
            return {"id": self.document["id"], "hash": self.document["hash"]}
        if method == "GET" and "/v1/manifests/" in url:
            return dict(self.document)
        raise AssertionError(f"unexpected call: {method} {url}")

    def paths(self) -> list[str]:
        return [url for _method, url, _body in self.calls]


class FakeEditorial:
    """The generation endpoint: queued, then running, then finished."""

    def __init__(self, states=("running", "published")):
        self.states = list(states)
        self.posted: list[dict] = []
        self.polls = 0

    def __call__(self, method, url, *, token, body=None, params=None, timeout=60.0,
                 code_prefix, what):
        if method == "POST" and url.endswith("/v1/generations"):
            self.posted.append(body)
            return {"schemaVersion": "generation/1", "requestId": "post_1",
                    "state": "queued", "outcome": None, "delivery": {"state": "pending"}}
        if method == "GET" and "/v1/generations/" in url:
            self.polls += 1
            state = self.states[min(self.polls - 1, len(self.states) - 1)]
            published = state == "published"
            return {
                "schemaVersion": "generation/1",
                "requestId": "post_1",
                "tenant": TENANT,
                "state": state,
                "outcome": "completed" if published else None,
                "artifactsAvailable": published,
                "artifacts": [],
                "evidence": {"status": "supported"} if published else {},
                "evidenceSource": {"kind": "manifest", "hash": HASH,
                                   "id": "m_disposable_0001",
                                   "pins": {"context": {"profileRevision": 3}},
                                   "gaps": []},
                "delivery": {
                    "state": "delivered" if published else "pending",
                    "receipts": [
                        {"locale": locale, "content_hash": "sha256:" + "c" * 64,
                         "url": f"https://www.susimacdonald.com/post/{locale}",
                         "external_id": f"wix_{locale}", "verified": True}
                        for locale in ("en", "es")
                    ] if published else [],
                },
                "error": "",
                "nextActions": ["read_artifact"] if published else ["wait"],
            }
        raise AssertionError(f"unexpected call: {method} {url}")


class LaneTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.brief = self.root / "weekly_brief.json"
        self.output = self.root / "weekly_run.json"
        self.brief.write_text(json.dumps(BRIEF, ensure_ascii=False), encoding="utf-8")
        self.env = patch.dict(
            "os.environ",
            {"EVIDENCE_PROVIDER_TOKEN": "provider-token", "EDITORIAL_TOKEN": "editorial-token"},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def run_lane(self, *arguments: str, provider=None, editorial=None) -> tuple[int, str]:
        argv = [
            "--brief", str(self.brief),
            "--output", str(self.output),
            "--project", PROJECT,
            "--provider-url", "https://evidence.example.test",
            "--editorial-url", "http://editorial.example.test",
            *arguments,
        ]
        manifests = provider or FakeProvider()
        service = editorial or FakeEditorial()

        def routing(method, url, **kwargs):
            if "/v1/manifests" in url:
                return manifests(method, url, **kwargs)
            return service(method, url, **kwargs)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            with patch.object(lane, "_call", routing):
                status = lane.main(argv)
        return status, stdout.getvalue()

    def written_brief(self) -> dict:
        return json.loads(self.brief.read_text(encoding="utf-8"))


class ManifestRequestTest(unittest.TestCase):
    def test_the_request_names_the_topic_the_languages_and_the_window(self):
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        request = lane.manifest_request(BRIEF, tenant=TENANT, project=PROJECT, now=now)

        self.assertEqual(request["schemaVersion"], "manifest/1")
        self.assertEqual(request["kind"], "manifest_request")
        self.assertEqual(request["tenantId"], TENANT)
        self.assertEqual(request["projectId"], PROJECT)
        self.assertIsNone(request["siteId"])
        self.assertEqual(request["purpose"], "article")
        self.assertEqual(request["scope"]["city"], "Tulum")
        self.assertEqual(
            request["scope"]["topics"],
            ["Riviera Maya real estate market", "Tulum market"],
        )
        self.assertEqual(request["scope"]["languages"], ["en", "es"])
        # The assignment instant travels as the window's end: the route takes
        # createdAt from its own clock.
        self.assertEqual(request["scope"]["window"]["to"], "2026-12-08T12:00:00Z")
        self.assertEqual(request["scope"]["window"]["from"], "2026-12-01T12:00:00Z")

    def test_pinning_drops_the_urls_the_manifest_now_supplies(self):
        brief = json.loads(json.dumps(BRIEF))
        dropped = lane.pin(brief, HASH)

        self.assertEqual(dropped, 12)
        self.assertNotIn("source_urls", brief["evidence"])
        self.assertNotIn("bundle_path", brief["evidence"])
        self.assertEqual(brief["evidence"]["manifest_hash"], HASH)
        self.assertEqual(brief["evidence"]["min_sources"], 3)
        self.assertEqual(brief["evidence"]["context"], BRIEF["evidence"]["context"])


class PreflightTest(LaneTestCase):
    def test_preflight_composes_writes_the_brief_and_stops_before_generating(self):
        provider = FakeProvider()
        status, printed = self.run_lane("--preflight", "--tenant", TENANT, provider=provider)

        self.assertEqual(status, 0, printed)
        summary = json.loads(printed)
        # The tenant travels in the request and in the brief, never in a token.
        self.assertEqual(provider.params[-1], {"tenantId": TENANT})
        self.assertEqual(summary["tenant"], TENANT)
        self.assertEqual(summary["mode"], "preflight")
        self.assertEqual(summary["manifest"]["hash"], HASH)
        self.assertEqual(summary["pins"]["context"], {"profileRevision": 3})
        self.assertEqual(
            [gap["field"] for gap in summary["gaps"]],
            ["crawl_unavailable", "research_unavailable"],
        )
        self.assertEqual(summary["sources"], 1)
        self.assertEqual(summary["dropped_source_urls"], 12)
        self.assertTrue(summary["would_post_to"].endswith("/v1/generations"))

        # The brief it would send is on disk, pinned, and no longer claims URLs.
        brief = self.written_brief()
        self.assertEqual(brief["tenant"], TENANT)
        self.assertEqual(brief["evidence"]["manifest_hash"], HASH)
        self.assertNotIn("source_urls", brief["evidence"])
        self.assertEqual(brief["idempotency_key"], BRIEF["idempotency_key"])

        # Nothing was generated and nothing was published.
        self.assertNotIn("http://editorial.example.test/v1/generations", provider.paths())
        self.assertFalse(self.output.exists())

    def test_a_brief_that_already_pins_a_manifest_is_reused_not_recomposed(self):
        pinned = json.loads(json.dumps(BRIEF))
        lane.pin(pinned, HASH)
        self.brief.write_text(json.dumps(pinned), encoding="utf-8")

        provider = FakeProvider()
        status, printed = self.run_lane("--preflight", "--tenant", TENANT, provider=provider)

        self.assertEqual(status, 0, printed)
        self.assertFalse(any(method == "POST" for method, _url, _body in provider.calls))
        self.assertEqual(
            json.loads(printed)["composed"],
            {"id": "m_disposable_0001", "hash": HASH, "reused": True},
        )

    def test_recompose_asks_the_provider_again(self):
        pinned = json.loads(json.dumps(BRIEF))
        lane.pin(pinned, HASH)
        self.brief.write_text(json.dumps(pinned), encoding="utf-8")

        provider = FakeProvider()
        status, _printed = self.run_lane(
            "--preflight", "--recompose", "--tenant", TENANT, provider=provider
        )
        self.assertEqual(status, 0)
        self.assertTrue(any(method == "POST" for method, _url, _body in provider.calls))

    def test_a_compose_failure_is_a_code_not_a_brief(self):
        provider = FakeProvider(
            compose_error=lane.LaneError("provider_timeout", "no answer within 120s")
        )
        status, printed = self.run_lane("--preflight", "--tenant", TENANT, provider=provider)

        self.assertEqual(status, 2)
        self.assertIn("provider_timeout", printed)
        # The brief was not pinned with a manifest nobody composed, and no
        # envelope was left behind for the monitor to read as a run.
        self.assertNotIn("manifest_hash", self.written_brief()["evidence"])
        self.assertFalse(self.output.exists())

    def test_preflight_needs_no_editorial_credential(self):
        with patch.dict("os.environ", {"EDITORIAL_TOKEN": ""}):
            status, printed = self.run_lane(
                "--preflight", "--tenant", TENANT, provider=FakeProvider()
            )
        self.assertEqual(status, 0, printed)


class GenerationTest(LaneTestCase):
    def test_the_generation_is_posted_polled_and_written(self):
        editorial = FakeEditorial(("running", "published"))
        status, printed = self.run_lane(
            "--poll-seconds", "0.01", "--tenant", TENANT, editorial=editorial
        )

        self.assertEqual(status, 0, printed)
        self.assertEqual(len(editorial.posted), 1)
        posted = editorial.posted[0]
        self.assertEqual(posted["evidence"]["manifest_hash"], HASH)
        self.assertNotIn("source_urls", posted["evidence"])
        self.assertGreaterEqual(editorial.polls, 2)
        envelope = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(envelope["state"], "published")
        self.assertEqual(envelope["evidenceSource"]["hash"], HASH)
        self.assertEqual(json.loads(printed)["state"], "published")

    def test_a_held_generation_exits_non_zero_and_keeps_the_envelope(self):
        editorial = FakeEditorial(("held",))
        status, printed = self.run_lane(
            "--poll-seconds", "0.01", "--tenant", TENANT, editorial=editorial
        )

        self.assertEqual(status, 1)
        self.assertEqual(json.loads(printed)["state"], "held")
        self.assertEqual(json.loads(self.output.read_text())["state"], "held")

    def test_a_generation_that_never_finishes_times_out_with_a_report(self):
        class Endless(FakeEditorial):
            def __call__(self, method, url, **kwargs):
                if method == "POST":
                    return super().__call__(method, url, **kwargs)
                self.polls += 1
                return {"schemaVersion": "generation/1", "requestId": "post_1",
                        "state": "drafting", "delivery": {}, "evidence": {}, "error": ""}

        status, printed = self.run_lane(
            "--poll-seconds", "0.01", "--timeout-seconds", "0.05",
            "--tenant", TENANT, editorial=Endless(),
        )
        self.assertEqual(status, 2)
        self.assertIn("editorial_timeout", printed)
        envelope = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(envelope["state"], "failed")
        self.assertIn("editorial_timeout", envelope["error"])

    def test_a_missing_project_fails_before_any_provider_call(self):
        provider = FakeProvider()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(lane, "_call", provider):
            status = lane.main(["--brief", str(self.brief), "--preflight",
                                "--project", "", "--output", str(self.output)])
        self.assertEqual(status, 2)
        self.assertIn("lane_project_missing", stdout.getvalue())
        self.assertEqual(provider.calls, [])


class ReportTest(unittest.TestCase):
    def envelope(self, **overrides) -> dict:
        payload = {
            "schemaVersion": "generation/1",
            "requestId": "post_1",
            "state": "published",
            "outcome": "completed",
            "evidence": {"status": "supported"},
            "evidenceSource": {"hash": HASH, "id": "m_1",
                               "pins": {"context": {"profileRevision": 3}},
                               "gaps": []},
            "delivery": {"state": "delivered",
                         "receipts": [{"locale": "en", "content_hash": "sha256:" + "c" * 64,
                                       "url": "https://www.susimacdonald.com/en",
                                       "external_id": "wix_en", "verified": True}]},
            "error": "",
        }
        payload.update(overrides)
        return payload

    def test_a_published_envelope_keeps_the_monitor_contract(self):
        payload, status = report.from_envelope(self.envelope())

        self.assertEqual(status, 0)
        # The keys the health monitor already reads.
        self.assertEqual(payload["completion_status"], "success")
        self.assertEqual(payload["editorial_outcome"], "published")
        self.assertEqual(payload["post_id"], "post_1")
        self.assertEqual(payload["mode"], "publish")
        self.assertIsNotNone(payload["completed_at"])
        self.assertEqual(len(payload["receipts"]), 1)
        # And the composition the URL can be re-checked against.
        self.assertEqual(payload["manifest_hash"], HASH)

    def test_a_published_state_without_a_receipt_is_not_a_success(self):
        envelope = self.envelope(delivery={"state": "pending", "receipts": []})
        payload, status = report.from_envelope(envelope)

        self.assertEqual(payload["completion_status"], "failed")
        self.assertEqual(status, 1)

    def test_a_held_envelope_is_held_not_failed(self):
        payload, status = report.from_envelope(self.envelope(state="held", outcome="held",
                                                             delivery={"state": "pending"},
                                                             error=""))
        self.assertEqual(payload["completion_status"], "held")
        self.assertEqual(payload["editorial_outcome"], "held")
        self.assertTrue(payload["error"])
        self.assertEqual(status, 1)

    def test_a_failed_lane_writes_the_code_where_the_monitor_can_read_it(self):
        payload, status = report.from_envelope(
            {"state": "failed", "error": "provider_timeout: no answer within 120s"}
        )
        self.assertEqual(payload["completion_status"], "failed")
        self.assertIn("provider_timeout", payload["error"])
        self.assertEqual(status, 1)

    def test_the_legacy_cli_report_is_unchanged(self):
        run = {
            "id": "post_legacy",
            "state": "published",
            "receipts": [{"locale": "en", "url": "file:///x", "verified": True}],
            "error": "",
        }
        payload, status = report.from_cli_run(run, status=0)

        self.assertEqual(status, 0)
        self.assertEqual(payload["completion_status"], "success")
        self.assertEqual(payload["editorial_outcome"], "published")
        self.assertEqual(payload["post_id"], "post_legacy")
        self.assertEqual(payload["receipts"], run["receipts"])
        self.assertNotIn("manifest_hash", payload)

    def test_a_held_cli_run_says_so(self):
        payload, status = report.from_cli_run({"state": "held", "error": ""}, status=0)
        self.assertEqual(payload["completion_status"], "held")
        self.assertIn("held the post", payload["error"])
        self.assertEqual(status, 1)

    def test_the_legacy_failure_event_is_still_found(self):
        run = {
            "id": "post_legacy",
            "state": "failed",
            "error": "",
            "events": [{"type": "failed",
                        "data": {"error": "writer: the chain is empty"}}],
        }
        payload, _status = report.from_cli_run(run, status=1)
        self.assertEqual(payload["error"], "writer: the chain is empty")


if __name__ == "__main__":
    unittest.main()


class CredentialOrderTest(LaneTestCase):
    def test_a_run_without_an_editorial_token_never_composes(self):
        provider = FakeProvider()
        with patch.dict("os.environ", {"EDITORIAL_TOKEN": ""}):
            status, printed = self.run_lane("--tenant", TENANT, provider=provider)

        self.assertEqual(status, 2)
        self.assertIn("lane_editorial_missing", printed)
        # Nothing was composed, so no manifest row was written for a run that
        # could never have been requested.
        self.assertEqual(provider.calls, [])
