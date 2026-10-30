# -*- coding: utf-8 -*-
"""Regression tests for the reused neighborhood/POI search."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def _load_script(name: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


complete_listing_from_mcp = _load_script("complete_listing_from_mcp")
geo = importlib.import_module("pipeline.geospatial_agent")
rc = complete_listing_from_mcp.rc


class _Quota:
    def record_call(self):
        return None


def _place(place_id, name, lat, lng, *, rating=4.8, reviews=100, types=None):
    return {
        "place_id": place_id,
        "name": name,
        "rating": rating,
        "user_ratings_total": reviews,
        "types": types or [],
        "geometry": {"location": {"lat": lat, "lng": lng}},
    }


class NeighborhoodPoiTest(unittest.TestCase):
    def test_single_text_search_per_phase_uses_working_query_and_drops_lodging(self):
        lat, lng = 20.1896089, -87.4746255
        doorstep = [
            _place("cafe-1", "Cafe One", lat, lng, types=["cafe"]),
            _place("hotel-1", "Hotel One", lat, lng, types=["lodging"]),
            _place("far-1", "Far Cafe", lat + 0.02, lng, types=["restaurant"]),
        ]
        neighborhood = [
            _place("park-1", "Park One", lat + 0.01, lng, types=["park"]),
            _place("hotel-2", "Hotel Two", lat + 0.01, lng, types=["lodging"]),
            _place("cenote-1", "Cenote One", lat + 0.02, lng,
                   types=["cenote", "tourist_attraction"]),
        ]
        with mock.patch.object(
            geo, "_find_nearby_places_by_text_query",
            side_effect=[doorstep, neighborhood],
        ) as search, mock.patch.object(
            geo, "get_batch_travel_times", return_value={},
        ):
            result = geo.run_geospatial_agent_v2((lat, lng), "test-key", _Quota(), {})

        self.assertEqual(search.call_args_list[0].args[2], "restaurant cafe bakery bar")
        self.assertEqual(search.call_args_list[0].args[3], 1000)
        self.assertEqual(
            search.call_args_list[1].args[2],
            "supermarket spa gym park cenote restaurant cafe bar",
        )
        self.assertEqual(search.call_args_list[1].args[3], 3000)
        names = [
            place["name"]
            for key in ("doorstep_places", "neighborhood_places")
            for place in result[key]
        ]
        self.assertIn("Cafe One", names)
        self.assertIn("Park One", names)
        self.assertIn("Cenote One", names)
        self.assertNotIn("Hotel One", names)
        self.assertNotIn("Hotel Two", names)
        self.assertNotIn("Far Cafe", names)

    def test_nature_search_runs_only_when_base_result_has_no_nature_poi(self):
        lat, lng = 20.1896089, -87.4746255
        base = [
            _place("cafe-1", "Cafe One", lat, lng, types=["cafe"]),
            _place("gym-1", "Gym One", lat + 0.01, lng, types=["gym"]),
        ]
        nature = [
            _place("park-1", "Park One", lat + 0.01, lng, types=["park"]),
        ]
        with mock.patch.object(
            geo, "_find_nearby_places_by_text_query",
            side_effect=[base, base, nature],
        ) as search, mock.patch.object(
            geo, "get_batch_travel_times", return_value={},
        ):
            result = geo.run_geospatial_agent_v2((lat, lng), "test-key", _Quota(), {})

        self.assertEqual(search.call_count, 3)
        self.assertEqual(search.call_args_list[2].args[2], "park")
        names = [place["name"] for place in result["neighborhood_places"]]
        self.assertIn("Park One", names)

    def test_neighborhood_cache_is_persisted_and_reused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "geospatial_api_cache.json"
            calls = []

            def fake_discover(**kwargs):
                calls.append(dict(kwargs["api_cache"]))
                kwargs["api_cache"]["fake-key"] = {"status": "OK", "results": []}
                return "<p>Generated neighborhood</p>"

            with mock.patch.object(rc, "_GEOSPATIAL_CACHE_PATH", cache_path), \
                 mock.patch.object(
                     rc, "discover_and_write_neighborhood_section",
                     side_effect=fake_discover,
                 ):
                first = rc.neighborhood_html(
                    "Alpha", (20.1, -87.4), "Tulum", "Condominium",
                )
                second = rc.neighborhood_html(
                    "Alpha", (20.1, -87.4), "Tulum", "Condominium",
                )

            self.assertEqual(rc._GEOSPATIAL_CACHE_MAX_AGE_SECONDS, 90 * 24 * 60 * 60)
            self.assertIn("Generated neighborhood", first)
            self.assertIn("Generated neighborhood", second)
            self.assertEqual(calls[0], {})
            self.assertIn("fake-key", calls[1])
            self.assertTrue(cache_path.is_file())
            self.assertEqual(
                json.loads(cache_path.read_text(encoding="utf-8")),
                {"fake-key": {"status": "OK", "results": []}},
            )
