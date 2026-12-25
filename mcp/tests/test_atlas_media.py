# -*- coding: utf-8 -*-
"""Focused tests for the pure Step 11 media manifest and gallery floor-plan exclusion."""
import unittest

from mcp_server import atlas_media, classifier


def _sha(number: int) -> str:
    return f"{number:064x}"


def _provenance(**overrides):
    value = {
        "basis": "developer_shared",
        "reviewed_mapping_ref":
            "developer-drive:jade:publicly_shareable:reviewed-2025-08-12",
        "shareability": "publicly_shareable_after_review",
        "reviewed_at": "2025-08-12T10:00:00Z",
    }
    value.update(overrides)
    return value


def _row(**overrides):
    row = {
        "sha256": _sha(1),
        "url": "https://static.casamigo.net/property-images/jade/fachada.webp",
        "kind": "property",
        "category": "render",
        "is_real_estate": True,
        "score": None,
        "rank": 1,
        "width": 1800,
        "height": 1200,
        "mime": "image/webp",
        "order": 0,
        "caption": {"en": "Facade", "es": "Fachada"},
        "alt": {"en": "Jade facade", "es": "Fachada de Jade"},
        "source_page": "https://evidence.example/permalink/jade/facade-2025-08",
        "captured_at": "2025-08-11T14:36:53Z",
        "captured_at_basis": "camera",
        "usage_provenance": _provenance(),
        "is_construction": False,
        "is_showroom": False,
        "caption_category": None,
    }
    row.update(overrides)
    return row


class BuildMediaTest(unittest.TestCase):
    def test_caps_references_at_contract_limit(self):
        rows = [_row(sha256=_sha(i), url=f"https://static.casamigo.net/property-images/jade/{i}.webp",
                     category="render" if i < 80 else "construction",
                     is_construction=i >= 80,
                     captured_at=f"2025-08-{1 + i % 28:02d}T14:36:53Z")
                for i in range(140)]
        result = atlas_media.build_media(rows)
        self.assertEqual(len(result["media"]), atlas_media.MAX_GALLERY)
        self.assertEqual(len(result["constructionUpdates"]), atlas_media.MAX_CONSTRUCTION)
        self.assertLessEqual(len(result["media"]) + len(result["constructionUpdates"]), 100)

    def test_empty_rows(self):
        self.assertEqual(
            atlas_media.build_media([]),
            {"media": [], "cover_index": None, "constructionUpdates": []},
        )

    def test_filters_non_real_estate_documents_other_unknown_and_bad_kind(self):
        rows = [
            _row(sha256=_sha(1), category="document"),
            _row(sha256=_sha(2), category="other"),
            _row(sha256=_sha(3), category="unknown"),
            _row(sha256=_sha(4), category="render", is_real_estate=False),
            _row(sha256=_sha(5), category="render", is_real_estate=0),
            _row(sha256=_sha(6), kind="document", category="render"),
            _row(sha256=_sha(7), kind="video", category="render"),
            _row(sha256=_sha(8), kind="unit", category="render"),
            _row(sha256=_sha(9), caption_category="document", category="render"),
            _row(sha256=_sha(10), category="render"),
        ]
        missing_flag = _row(sha256=_sha(11), category="render")
        missing_flag.pop("is_real_estate")
        rows.append(missing_flag)

        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]], [_sha(10)])
        self.assertEqual(result["cover_index"], 0)

    def test_requires_identity_timestamps_basis_provenance_and_source_page(self):
        rows = [
            _row(sha256=""),
            _row(sha256="abc"),
            _row(sha256="g" * 64),
            _row(sha256="A" * 64),
            _row(sha256=_sha(2), source_page=None),
            _row(sha256=_sha(3), source_page="https://drive.google.com/file/d/1"),
            _row(sha256=_sha(4), source_page="https://docs.google.com/document/d/1"),
            _row(sha256=_sha(5),
                 source_page="https://evidence.example/x?token=secret"),
            _row(sha256=_sha(6),
                 source_page="https://evidence.example/x?X-Amz-Signature=abc"),
            _row(sha256=_sha(7), captured_at="not-a-timestamp"),
            _row(sha256=_sha(8), captured_at="2025-08-11"),
            _row(sha256=_sha(9), captured_at="2025-08-11T14:36:53"),
            _row(sha256=_sha(10), captured_at="2025-08-11T14:36:53-05:00"),
            _row(sha256=_sha(11), captured_at_basis=None),
            _row(sha256=_sha(12), captured_at_basis="resync"),
            _row(sha256=_sha(13), usage_provenance="developer-brochure:jade"),
            _row(sha256=_sha(14), usage_provenance={
                "basis": "developer_public",
                "reviewed_mapping_ref": None,
                "shareability": "public",
            }),
            _row(sha256=_sha(15), usage_provenance=_provenance(basis="unknown")),
            _row(sha256=_sha(16), usage_provenance=_provenance(
                reviewed_at="not-a-timestamp")),
            _row(sha256=_sha(17), usage_provenance=_provenance(
                reviewed_mapping_ref="")),
            _row(sha256=_sha(18), category="render"),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]], [_sha(18)])

    def test_structured_provenance_and_basis_round_trip(self):
        row = _row(
            sha256=_sha(1),
            captured_at="2025-08-11T14:36:53+00:00",
            captured_at_basis="source_modified",
            usage_provenance=_provenance(
                basis="developer_public",
                reviewed_mapping_ref=None,
                shareability="public",
                reviewed_at=None,
            ),
        )
        result = atlas_media.build_media([row])
        entry = result["media"][0]
        self.assertEqual(entry["captured_at_basis"], "source_modified")
        self.assertEqual(entry["captured_at"], "2025-08-11T14:36:53+00:00")
        self.assertEqual(entry["usage_provenance"], {
            "basis": "developer_public",
            "reviewed_mapping_ref": None,
            "shareability": "public",
            "reviewed_at": None,
        })

    def test_default_scores_follow_owner_category_scoring(self):
        rows = [
            _row(sha256=_sha(1), category="showroom"),
            _row(sha256=_sha(2), category="render"),
            _row(sha256=_sha(3), category="interior"),
            _row(sha256=_sha(4), category="exterior"),
            _row(sha256=_sha(5), category="amenity"),
            _row(sha256=_sha(6), category="floor_plan", kind="floor_plan"),
            _row(sha256=_sha(7), category="construction",
                 is_construction=True, captured_at_basis="first_seen"),
        ]
        result = atlas_media.build_media(rows)
        scores = {entry["category"]: entry["score"] for entry in result["media"]}
        self.assertEqual(scores["showroom"], .50)
        self.assertEqual(scores["render"], .50)
        self.assertEqual(scores["interior"], .30)
        self.assertEqual(scores["exterior"], .15)
        self.assertEqual(scores["amenity"], .15)
        self.assertEqual(scores["floor_plan"], .05)
        self.assertEqual(result["constructionUpdates"][0]["score"], .10)
        self.assertEqual(
            [entry["category"] for entry in result["media"]],
            ["showroom", "render", "interior", "exterior", "amenity", "floor_plan"],
        )

    def test_explicit_score_overrides_category_default_and_cover_stays_eligible(self):
        rows = [
            _row(sha256=_sha(1), category="interior", score=99),
            _row(sha256=_sha(2), category="render", score=20),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]],
                         [_sha(1), _sha(2)])
        self.assertEqual([entry["score"] for entry in result["media"]], [.99, .20])
        self.assertEqual(result["cover_index"], 1)

    def test_ranks_and_orders_are_sequential_in_both_arrays(self):
        rows = [
            _row(sha256=_sha(1), category="amenity", rank=90, order=44),
            _row(sha256=_sha(2), category="render", rank=7, order=3),
            _row(sha256=_sha(3), category="floor_plan", kind="floor_plan",
                 rank=12, order=8),
            _row(sha256=_sha(4), category="construction", is_construction=True,
                 captured_at="2026-12-10T16:00:00Z", rank=55, order=9),
            _row(sha256=_sha(5), category="construction", is_construction=True,
                 captured_at="2026-11-01T09:00:00Z", rank=2, order=1),
            _row(sha256=_sha(6), category="interior", rank=500, order=500),
        ]
        result = atlas_media.build_media(rows)
        media = result["media"]
        self.assertEqual([entry["order"] for entry in media], list(range(len(media))))
        self.assertEqual([entry["rank"] for entry in media],
                         list(range(1, len(media) + 1)))
        self.assertEqual([entry["category"] for entry in media],
                         ["render", "interior", "amenity", "floor_plan"])
        updates = result["constructionUpdates"]
        self.assertEqual([entry["order"] for entry in updates], [0, 1])
        self.assertEqual([entry["rank"] for entry in updates], [1, 2])
        self.assertEqual([entry["sha256"] for entry in updates],
                         [_sha(5), _sha(4)])

    def test_cover_is_best_showroom_render_or_exterior_only(self):
        rows = [
            _row(sha256=_sha(1), category="amenity", score=99),
            _row(sha256=_sha(2), category="floor_plan", kind="floor_plan", score=98),
            _row(sha256=_sha(3), category="showroom", score=80),
            _row(sha256=_sha(4), category="render", score=90),
            _row(sha256=_sha(5), category="exterior", score=70),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual(result["cover_index"], 1)
        self.assertEqual(result["media"][1]["category"], "render")

        no_cover = atlas_media.build_media([
            _row(sha256=_sha(6), category="amenity"),
            _row(sha256=_sha(7), category="interior"),
            _row(sha256=_sha(8), category="floor_plan", kind="floor_plan"),
        ])
        # Fallback: the best interior/amenity photo, never the floor plan.
        self.assertEqual(no_cover["media"][no_cover["cover_index"]]["category"]
                         in {"interior", "amenity"}, True)

        plans_only = atlas_media.build_media([
            _row(sha256=_sha(9), category="floor_plan", kind="floor_plan"),
            _row(sha256=_sha(10), category="construction"),
        ])
        self.assertIsNone(plans_only["cover_index"])

    def test_floor_plans_are_typed_media_outside_marketing_gallery_and_cover(self):
        rows = [
            _row(sha256=_sha(1), category="floor_plan", kind="floor_plan",
                 score=99, rank=1, order=0),
            _row(sha256=_sha(2), category="render", score=80, rank=2, order=1),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]],
                         [_sha(2), _sha(1)])
        floor_plan = result["media"][1]
        self.assertEqual(floor_plan["kind"], "floor_plan")
        self.assertEqual(floor_plan["category"], "floor_plan")
        self.assertEqual(result["cover_index"], 0)
        self.assertEqual(result["constructionUpdates"], [])

    def test_construction_updates_are_separate_and_require_timestamp_and_basis(self):
        rows = [
            _row(sha256=_sha(1), category="construction",
                 captured_at="2026-12-10T16:00:00Z", is_construction=True,
                 caption_category="construction", captured_at_basis="first_seen"),
            _row(sha256=_sha(2), category="construction",
                 captured_at="2026-11-01T09:00:00Z", is_construction=True,
                 captured_at_basis="source_modified"),
            _row(sha256=_sha(3), category="construction",
                 captured_at=None, is_construction=True),
            _row(sha256=_sha(4), category="construction",
                 captured_at="2026-10-01T09:00:00Z", is_construction=True,
                 captured_at_basis=None),
            _row(sha256=_sha(5), category="render", score=80),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]], [_sha(5)])
        self.assertEqual(result["cover_index"], 0)
        self.assertEqual(
            [entry["sha256"] for entry in result["constructionUpdates"]],
            [_sha(2), _sha(1)],
        )
        for index, update in enumerate(result["constructionUpdates"]):
            self.assertEqual(update["kind"], "property")
            self.assertEqual(update["category"], "construction")
            self.assertTrue(update["is_real_estate"])
            self.assertEqual(update["order"], index)
            self.assertEqual(update["rank"], index + 1)

    def test_showroom_flag_promotes_category_and_spans_bilingual_nulls(self):
        rows = [
            _row(sha256=_sha(1), category="interior", is_showroom=True,
                 caption={"en": "Furnished model unit", "es": None},
                 alt={"en": "Model unit", "es": None}),
        ]
        result = atlas_media.build_media(rows)
        entry = result["media"][0]
        self.assertEqual(entry["category"], "showroom")
        self.assertEqual(entry["score"], .50)
        self.assertEqual(result["cover_index"], 0)
        self.assertEqual(entry["caption"], {"en": "Furnished model unit", "es": None})
        self.assertEqual(entry["alt"], {"en": "Model unit", "es": None})

    def test_dedupes_by_hash_keeping_highest_ranked_and_unique_across_arrays(self):
        rows = [
            _row(sha256=_sha(1), category="render", score=40,
                 url="https://static.casamigo.net/property-images/jade/a.webp"),
            _row(sha256=_sha(1), category="render", score=90,
                 url="https://static.casamigo.net/property-images/jade/b.webp"),
            _row(sha256=_sha(2), category="construction", is_construction=True,
                 captured_at="2026-12-10T16:00:00Z"),
            _row(sha256=_sha(2), category="construction", is_construction=True,
                 captured_at="2026-12-09T16:00:00Z"),
            _row(sha256=_sha(3), category="render"),
            _row(sha256=_sha(3), category="construction", is_construction=True,
                 captured_at="2026-11-01T09:00:00Z"),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["sha256"] for entry in result["media"]],
                         [_sha(1), _sha(3)])
        self.assertEqual(result["media"][0]["score"], .90)
        self.assertEqual(result["media"][0]["url"],
                         "https://static.casamigo.net/property-images/jade/b.webp")
        self.assertEqual([entry["sha256"] for entry in result["constructionUpdates"]],
                         [_sha(2)])

    def test_output_entry_has_contract_keys_only_and_preserves_input(self):
        original = _row()
        snapshot = {
            key: (dict(value) if isinstance(value, dict) else value)
            for key, value in original.items()
        }
        result = atlas_media.build_media([original])
        self.assertEqual(original, snapshot)
        entry = result["media"][0]
        self.assertEqual(set(entry), {
            "sha256", "url", "kind", "category", "is_real_estate", "score",
            "rank", "width", "height", "mime", "order", "caption", "alt",
            "source_page", "captured_at", "captured_at_basis",
            "usage_provenance",
        })
        self.assertIs(entry["is_real_estate"], True)
        self.assertEqual(entry["captured_at_basis"], "camera")
        self.assertEqual(entry["usage_provenance"], _provenance())
        self.assertEqual(entry["caption"], {"en": "Facade", "es": "Fachada"})
        self.assertEqual(entry["score"], .50)

    def test_caption_category_fallback_supports_legacy_rows(self):
        rows = [
            _row(sha256=_sha(1), category=None, caption_category="render", kind=None),
            _row(sha256=_sha(2), category=None, caption_category="floor_plan", kind=None),
        ]
        result = atlas_media.build_media(rows)
        self.assertEqual([entry["category"] for entry in result["media"]],
                         ["render", "floor_plan"])
        self.assertEqual(result["cover_index"], 0)


class GalleryFloorPlanExclusionTest(unittest.TestCase):
    def test_select_gallery_images_excludes_floor_plans(self):
        images = [
            {"name": "plan.jpg", "category": "floor_plan",
             "caption": "Two bedroom floor plan"},
            {"name": "plan-cat.jpg", "caption_category": "floor_plan",
             "caption": "Kitchen layout blueprint"},
            {"name": "plan-kind.jpg", "kind": "floor_plan",
             "caption": "Terrace plan"},
            {"name": "pool.jpg", "category": "amenity",
             "caption": "Rooftop swimming pool"},
        ]
        selected = classifier.select_gallery_images(images, limit=8,
                                                    fill_to_limit=True)
        self.assertEqual([image["name"] for image in selected], ["pool.jpg"])


if __name__ == "__main__":
    unittest.main()
