# -*- coding: utf-8 -*-
"""Focused tests for the neutral investment-analysis inputs and stage."""
import unittest
from unittest import mock

from mcp_server import investment_analysis_inputs, investment_analysis_service


_PINNED_INPUT = {
    "name": "Zonna",
    "city": "Playa del Carmen",
    "zone": "Playa Mamitas",
    "property_type": "Condo",
    "listing_type": "UNKNOWN",
    "price_range": "11,014,764 - 36,365,093",
    "currency": "MXN",
    "price_usd_min": 593839.0373293653,
    "price_usd_max": 1960551.4761381035,
    "size_m2_min": 62.0,
    "size_m2_max": 163.0,
    "bedrooms_min": 1,
    "bedrooms_max": 3,
    "unit_types": "1, 2 & 3 Bedroom",
    "amenities": [
        "pool", "jacuzzi", "rooftop", "lounge", "restaurant", "gym", "cinema",
        "golf", "spa", "parking", "security",
    ],
    "developer_name": "IN-CAP",
    "delivery_class": "under_construction",
    "operating_costs": [],
    "investment_metrics": [],
    "market_comparison": {
        "price_pps": 5151.43,
        "benchmark_pps": 5151.43,
        "benchmark_scope": "Regional Type Median",
        "delta_pct": 0.0,
        "category": "Market Price",
        "captured_at": "2026-11-16T07:00:04.768734",
    },
    "city_research_hash": (
        "fdc10333be94ddc36aa341a1bbef641eec8c437a7181b2b2da9f9abc1cc5fc22"
    ),
}
# The fingerprint this exact input hashes to. Casamigo's product pages read the
# brief by this key, so changing it regenerates every cached analysis (paid).
# The value is the one a live 2026-11-18 `investment_analysis_cache` row stored.
_PINNED_FINGERPRINT = (
    "d675ab6872772261b115e6fa20ec4606c9b88e9365dfc568ec44a4662cd13478"
)


class AnalysisFingerprintPinTest(unittest.TestCase):
    def test_fingerprint_of_the_pinned_input_is_stable(self):
        self.assertEqual(
            investment_analysis_service.source_hash("zonna", _PINNED_INPUT),
            _PINNED_FINGERPRINT,
        )

    def test_builder_reproduces_the_pinned_input(self):
        """The builder, not just source_hash, must produce the pinned cache key."""
        from mcp_server import currency

        dev = {
            "slug": "zonna",
            "name": "Zonna",
            "location": "Playa del Carmen",
            "zone": "Playa Mamitas",
            "property_type": "Condo",
            "status": None,
            "delivery_status": "under_construction",
        }
        structured = {
            "price_range": "11,014,764 - 36,365,093",
            "currency": "MXN",
            "size_m2_min": 62.0,
            "size_m2_max": 163.0,
            "bedrooms_min": 1,
            "bedrooms_max": 3,
            "unit_types": "1, 2 & 3 Bedroom",
            "amenities": _PINNED_INPUT["amenities"],
            "developer_name": "IN-CAP",
            "operating_costs": [],
            "investment_metrics": [],
        }
        with mock.patch.object(
            currency, "convert",
            side_effect=lambda amount, _src, _dst: amount / 18.5485,
        ):
            built = investment_analysis_inputs.build_analysis_inputs(
                slug="zonna", dev=dev, docs=[], structured=structured,
                psqm_rows=[], amenities=_PINNED_INPUT["amenities"],
                city_research={"city_name": "Playa del Carmen"},
                market_comparison=_PINNED_INPUT["market_comparison"],
            )

        # Everything except the two USD conversions (which come from the shared
        # exchange-rate cache) must match the pinned input exactly.
        for key, value in _PINNED_INPUT.items():
            if key in ("price_usd_min", "price_usd_max", "city_research_hash"):
                continue
            self.assertEqual(built.analysis_input[key], value, key)
        self.assertEqual(built.fingerprint, investment_analysis_service.source_hash(
            "zonna", built.analysis_input,
        ))


class RunStageTest(unittest.TestCase):
    def test_stage_spawns_the_neutral_refresh_script(self):
        completed = mock.Mock(returncode=0, stdout="ready", stderr="")
        with mock.patch.object(
            investment_analysis_service.subprocess, "run", return_value=completed,
        ) as run, mock.patch.object(
            investment_analysis_service, "latest_status",
            return_value={"status": "succeeded", "source_hash": "abc"},
        ):
            result = investment_analysis_service.run_stage(
                "zonna", mcp_payload={"development": {"name": "Zonna"}},
                force=False,
            )

        command = run.call_args.args[0]
        self.assertTrue(command[1].endswith("refresh_investment_analysis.py"))
        self.assertEqual(command[-2:], ["--dev", "zonna"])
        self.assertNotIn("--force-analysis", command)
        self.assertNotIn("--analysis-only", command)
        self.assertEqual(
            run.call_args.kwargs["env"][
                investment_analysis_service.publication_snapshot.PAYLOAD_ENV
            ],
            '{"development": {"name": "Zonna"}}',
        )
        self.assertEqual(result, {"status": "succeeded", "source_hash": "abc"})

    def test_stage_forwards_force_and_raises_on_a_failed_result(self):
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(
            investment_analysis_service.subprocess, "run", return_value=completed,
        ) as run, mock.patch.object(
            investment_analysis_service, "latest_status",
            return_value={"status": "failed", "error": "no grounded sources"},
        ):
            with self.assertRaisesRegex(RuntimeError, "no grounded sources"):
                investment_analysis_service.run_stage("zonna", force=True)

        self.assertIn("--force-analysis", run.call_args.args[0])
        self.assertNotIn(
            investment_analysis_service.publication_snapshot.PAYLOAD_ENV,
            run.call_args.kwargs["env"],
        )

    def test_stage_surfaces_the_script_failure(self):
        failed = mock.Mock(returncode=2, stdout="", stderr="Development not found")
        with mock.patch.object(
            investment_analysis_service.subprocess, "run", return_value=failed,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "refresh_investment_analysis.py failed for nope",
            ):
                investment_analysis_service.run_stage("nope")


if __name__ == "__main__":
    unittest.main()
