# -*- coding: utf-8 -*-
"""Tests for classifier.select_files_for_download (per-dev download budget)."""
import unittest

from mcp_server import classifier


def _file(name, mime, doc_type, path=""):
    return {"name": name, "mimeType": mime, "doc_type": doc_type, "id": name, "path": path}


class DocumentPathTest(unittest.TestCase):
    def test_decomposed_folder_names_and_plurals(self):
        for folder, expected in (("Presentacio\u0301n", "brochure"),
                                 ("Ficha te\u0301cnica", "technical_specs"),
                                 ("Fichas técnicas", "technical_specs")):
            self.assertEqual(classifier.classify_file("A.pdf", folder, "application/pdf"), expected)
            self.assertEqual(classifier.classify_file("prices.pdf", folder, "application/pdf"), "price_list")
            self.assertEqual(classifier.classify_file("WhatsApp.pdf", folder, "application/pdf"), "skip")


class ScoreImageTest(unittest.TestCase):
    """Tests for score_image() — marketing-quality image scoring."""

    def test_gold_mine_showroom(self):
        f = _file("showroom_unit_1.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_GOLD_MINE)

    def test_gold_mine_render(self):
        f = _file("render_3d_vista.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_GOLD_MINE)

    def test_gold_mine_furnished(self):
        f = _file("furnished_model_unit.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_GOLD_MINE)

    def test_high_priority_interior(self):
        f = _file("bedroom_master.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_HIGH)

    def test_high_priority_kitchen(self):
        f = _file("cocina_abierta.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_HIGH)

    def test_high_priority_bathroom(self):
        f = _file("bano_principal.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_HIGH)

    def test_medium_priority_pool(self):
        f = _file("pool_alberca.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_MEDIUM)

    def test_medium_priority_facade(self):
        f = _file("fachada_exterior.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_MEDIUM)

    def test_medium_priority_drone(self):
        f = _file("drone_aerial_view.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_MEDIUM)

    def test_low_priority_lifestyle(self):
        f = _file("lifestyle_gallery_01.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_LOW)

    def test_construction_score(self):
        """Construction progress images are included (not excluded)."""
        f = _file("construction_progress_01.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_CONSTRUCTION)

    def test_construction_path_based(self):
        f = _file("photo.jpg", "image/jpeg", "other", path="Avance de Obra/2026")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_CONSTRUCTION)

    def test_construction_below_marketing(self):
        """Construction (10) should sort below marketing images (15+)."""
        self.assertLess(classifier.IMAGE_SCORE_CONSTRUCTION, classifier.IMAGE_SCORE_MEDIUM)

    def test_event_still_excluded(self):
        f = _file("inauguration_party.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_EXCLUDED)

    def test_whatsapp_property_image_names_are_reviewed_but_chat_exports_stay_skipped(self):
        self.assertEqual(
            classifier.classify_file("WhatsApp Image 2026-10-07.jpg", "", "image/jpeg"),
            "other",
        )
        self.assertEqual(
            classifier.classify_file("WhatsApp Chat Screenshot.png", "", "image/png"),
            "skip",
        )

    def test_logo_excluded(self):
        f = _file("logo_empresa.png", "image/png", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_EXCLUDED)

    def test_screenshot_excluded(self):
        f = _file("screenshot_web.png", "image/png", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_EXCLUDED)

    def test_default_score(self):
        f = _file("IMG_12345.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_DEFAULT)

    def test_path_based_scoring(self):
        # Score should also check the folder path.
        f = _file("photo.jpg", "image/jpeg", "other", path="showroom/finished_unit")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_GOLD_MINE)

    def test_path_based_exclusion(self):
        f = _file("photo.jpg", "image/jpeg", "other", path="eventos/inauguracion")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_EXCLUDED)

    def test_gold_mine_beats_high(self):
        # When both gold mine and high keywords match, gold mine wins.
        f = _file("showroom_bedroom.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_GOLD_MINE)

    def test_high_beats_medium(self):
        f = _file("bedroom_pool_view.jpg", "image/jpeg", "other")
        self.assertEqual(classifier.score_image(f), classifier.IMAGE_SCORE_HIGH)


class GalleryCurationTest(unittest.TestCase):
    def test_vision_captions_prevent_bathrooms_from_dominating_magia_gallery(self):
        images = [
            {"name": "IMG_9127.jpg", "category": "showroom",
             "caption": "Modern bedroom with blue accent wall and marble bathroom"},
            {"name": "IMG_9128.jpg", "category": "interior",
             "caption": "Bathroom with marble walls and vessel sink"},
            {"name": "IMG_9129.jpg", "category": "interior",
             "caption": "Bathroom with marble walls and glass shower enclosure"},
            {"name": "IMG_9130.jpg", "category": "interior",
             "caption": "Bathroom vanity with view into bedroom with large windows"},
            {"name": "IMG_9131.jpg", "category": "showroom",
             "caption": "Bright bedroom with large windows and white furniture"},
            {"name": "IMG_9132.jpg", "category": "interior",
             "caption": "Hallway with large mirror reflecting a bedroom and blue wall"},
            {"name": "IMG_9137.jpg", "category": "amenity",
             "caption": "Gym with cardio equipment overlooking a pool area"},
            {"name": "IMG_9138.jpg", "category": "amenity",
             "caption": "Indoor gym with treadmills and weight machines"},
            {"name": "IMG_9139.jpg", "category": "amenity",
             "caption": "Swimming pool area with lounge chairs and palm trees"},
            {"name": "IMG_9140.jpg", "category": "amenity",
             "caption": "Swimming pool with lounge chairs and umbrellas at resort"},
            {"name": "IMG_9141.jpg", "category": "amenity",
             "caption": "Outdoor lounge seating on grassy garden area"},
            {"name": "IMG_9142.jpg", "category": "amenity",
             "caption": "Swimming pool with lounge chairs and pergola at resort"},
        ]

        selected = classifier.select_gallery_images(images, limit=8)
        names = [image["name"] for image in selected]

        self.assertIn("IMG_9139.jpg", names)
        self.assertIn("IMG_9141.jpg", names)
        self.assertIn("IMG_9131.jpg", names)
        self.assertIn("IMG_9137.jpg", names)
        self.assertEqual(sum(
            classifier.gallery_image_assessment(image)["scene"] == "bathroom"
            for image in selected
        ), 1)
        self.assertLessEqual(sum(
            classifier.gallery_image_assessment(image)["scene"] == "pool"
            for image in selected
        ), 2)
        self.assertEqual(names, [image["name"] for image in
                                 classifier.select_gallery_images(images, limit=8)])

    def test_gallery_curation_filters_non_real_estate_and_construction(self):
        images = [
            {"name": "pool.jpg", "category": "amenity", "caption": "Pool with palm trees"},
            {"name": "event.jpg", "category": "other", "caption": "Real estate community event",
             "is_real_estate": 0},
            {"name": "construction.jpg", "category": "exterior", "caption": "Building exterior",
             "fresh_tag": "construction"},
        ]
        self.assertEqual(
            [image["name"] for image in classifier.select_gallery_images(images)],
            ["pool.jpg"],
        )

    def test_gallery_assessment_prefers_captioned_scenes_over_bathroom_filename_keywords(self):
        bathroom = {"name": "bathroom_01.jpg", "category": "interior",
                    "caption": "Bathroom vanity and shower"}
        pool = {"name": "IMG_001.jpg", "category": "amenity",
                "caption": "Swimming pool with garden and lounge chairs"}

        self.assertGreater(
            classifier.gallery_image_assessment(pool)["score"],
            classifier.gallery_image_assessment(bathroom)["score"],
        )

    def test_rental_gallery_prioritizes_unit_interiors_and_fills_available_slots(self):
        images = [
            {"name": "pool-1.jpg", "category": "amenity", "caption": "Rooftop swimming pool"},
            {"name": "bedroom.jpg", "category": "showroom", "caption": "Bright furnished bedroom with King bed"},
            {"name": "living.jpg", "category": "interior", "caption": "Studio living and dining area"},
            {"name": "kitchen.jpg", "category": "interior", "caption": "Modern kitchenette with cabinets"},
            {"name": "balcony.jpg", "category": "exterior", "caption": "Balcony with ocean view"},
            {"name": "facade-1.jpg", "category": "exterior", "caption": "Residential building exterior"},
            {"name": "facade-2.jpg", "category": "exterior", "caption": "Apartment building facade with greenery"},
            {"name": "terrace-1.jpg", "category": "amenity", "caption": "Rooftop terrace with lounge chairs"},
            {"name": "terrace-2.jpg", "category": "amenity", "caption": "Private terrace with plunge pool and greenery"},
            {"name": "pool-2.jpg", "category": "amenity", "caption": "Rooftop pool with ocean view"},
        ]

        selected = classifier.select_gallery_images(
            images, limit=10, fill_to_limit=True, rental=True,
        )
        names = [image["name"] for image in selected]
        self.assertEqual(len(selected), 10)
        self.assertLess(names.index("bedroom.jpg"), names.index("pool-1.jpg"))
        self.assertLess(names.index("living.jpg"), names.index("pool-1.jpg"))
        self.assertLessEqual(sum(
            classifier.gallery_image_assessment(image, rental=True)["scene"] == "pool"
            for image in selected
        ), 2)

    def test_resale_gallery_puts_unit_interiors_before_at_most_two_outdoor_scenes(self):
        images = [
            {"name": "bedroom-1.jpg", "category": "interior", "caption": "Primary bedroom with large windows"},
            {"name": "bedroom-2.jpg", "category": "interior", "caption": "Second bedroom with wardrobe"},
            {"name": "living.jpg", "category": "interior", "caption": "Living room connected to dining area"},
            {"name": "kitchen.jpg", "category": "interior", "caption": "Kitchen with stone counter"},
            {"name": "bathroom.jpg", "category": "interior", "caption": "Bathroom with walk-in shower"},
            {"name": "hallway.jpg", "category": "interior", "caption": "Entry hallway with storage"},
            {"name": "room.jpg", "category": "interior", "caption": "Bright apartment interior with natural light"},
            {"name": "model.jpg", "category": "showroom", "caption": "Furnished model unit with living area"},
            {"name": "storage.jpg", "category": "interior", "caption": "Small storage closet with wooden shelves and cleaning tools"},
            {"name": "pool.jpg", "category": "amenity", "caption": "Swimming pool with lounge chairs"},
            {"name": "garden.jpg", "category": "amenity", "caption": "Garden lounge with palm trees"},
            {"name": "facade.jpg", "category": "exterior", "caption": "Condominium building exterior"},
        ]

        selected = classifier.select_gallery_images(
            images, limit=10, fill_to_limit=True, interior_first=True,
        )

        self.assertEqual(len(selected), 10)
        self.assertNotIn("storage.jpg", {image["name"] for image in selected})
        self.assertTrue(all(
            classifier.gallery_image_assessment(image, interior_first=True)["family"] == "interior"
            for image in selected[:7]
        ))
        self.assertTrue(all(
            classifier.gallery_image_assessment(image, interior_first=True)["family"] != "interior"
            for image in selected[7:]
        ))

    def test_rental_selector_can_promote_balcony_views_as_a_distinct_scene(self):
        image = {"name": "view.jpg", "category": "exterior",
                 "caption": "Balcony view overlooking town and ocean"}
        assessment = classifier.gallery_image_assessment(image, rental=True)
        self.assertEqual(assessment["scene"], "balcony")
        self.assertEqual(assessment["family"], "exterior")

    def test_rental_selector_uses_a_full_studio_view_as_the_gallery_hero(self):
        images = [
            {"name": "bedroom.jpg", "category": "showroom",
             "caption": "Furnished bedroom with wooden cabinetry and TV"},
            {"name": "pool.jpg", "category": "amenity",
             "caption": "Rooftop pool with city view"},
            {"name": "studio-wide.jpg", "category": "interior",
             "caption": "Furnished studio interior with bed, dining table, and kitchenette"},
        ]
        selected = classifier.select_gallery_images(images, limit=3, rental=True)
        self.assertEqual(selected[0]["name"], "studio-wide.jpg")

    def test_gallery_fill_does_not_reintroduce_duplicate_captions(self):
        images = [
            {"name": "bedroom.jpg", "category": "interior", "caption": "Studio bedroom with bed"},
            {"name": "pool-1.jpg", "category": "amenity", "caption": "Rooftop pool with ocean view"},
            {"name": "pool-copy.jpg", "category": "amenity", "caption": "Rooftop pool with ocean view"},
            {"name": "kitchen.jpg", "category": "interior", "caption": "Studio kitchenette with dining table"},
        ]
        selected = classifier.select_gallery_images(
            images, limit=6, fill_to_limit=True, rental=True,
        )
        captions = [image["caption"] for image in selected]
        self.assertEqual(captions.count("Rooftop pool with ocean view"), 1)


class SelectFilesForDownloadTest(unittest.TestCase):
    def test_spanish_price_list_in_pesos(self):
        self.assertEqual(
            classifier.classify_file("LISTA EN PESOS OCTUBRE 2025.pdf", "", "application/pdf"),
            "price_list",
        )

    def test_prioritizes_key_docs(self):
        files = [
            _file("photo1.jpg", "image/jpeg", "other"),
            _file("brochure.pdf", "application/pdf", "brochure"),
            _file("pricelist.pdf", "application/pdf", "price_list"),
            _file("photo2.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        # brochure + price_list come first (priority), then images.
        self.assertEqual(types[0], "brochure")
        self.assertEqual(types[1], "price_list")
        self.assertIn("other", types)  # images are "other"

    def test_respects_max_files(self):
        files = [_file(f"doc{i}.pdf", "application/pdf", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        self.assertLessEqual(len(sel), 20)

    def test_respects_max_images(self):
        files = [_file(f"img{i}.jpg", "image/jpeg", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        images = [f for f in sel if f["mimeType"].startswith("image/")]
        self.assertLessEqual(len(images), 12)

    def test_respects_max_other_docs(self):
        files = [_file(f"doc{i}.pdf", "application/pdf", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        other_docs = [f for f in sel if f["doc_type"] == "other" and f["mimeType"] == "application/pdf"]
        self.assertLessEqual(len(other_docs), 3)

    def test_empty(self):
        self.assertEqual(classifier.select_files_for_download([], 20, 12, 3), [])

    def test_key_docs_never_dropped_when_budget_small(self):
        files = [
            _file("brochure.pdf", "application/pdf", "brochure"),
            _file("pricelist.pdf", "application/pdf", "price_list"),
            _file("avail.pdf", "application/pdf", "availability_map"),
            _file("img1.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=3, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        self.assertIn("brochure", types)
        self.assertIn("price_list", types)
        self.assertIn("availability_map", types)

    def test_caps_per_type(self):
        # 7 brochures should be capped to max_per_type (default 2).
        files = [_file(f"brochure{i}.pdf", "application/pdf", "brochure") for i in range(7)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        brochures = [f for f in sel if f["doc_type"] == "brochure"]
        self.assertLessEqual(len(brochures), 2)

    def test_caps_per_type_custom(self):
        files = [_file(f"brochure{i}.pdf", "application/pdf", "brochure") for i in range(7)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3, max_per_type=1)
        brochures = [f for f in sel if f["doc_type"] == "brochure"]
        self.assertEqual(len(brochures), 1)

    def test_image_scoring_picks_best_first(self):
        """Gold mine images should be selected before default-scored images."""
        files = [
            _file("IMG_001.jpg", "image/jpeg", "other"),
            _file("showroom_model.jpg", "image/jpeg", "other"),
            _file("IMG_002.jpg", "image/jpeg", "other"),
            _file("pool_amenities.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=3, max_other=3)
        images = [f for f in sel if f["mimeType"].startswith("image/")]
        # showroom should be first (gold mine), then pool (medium), then defaults.
        self.assertEqual(images[0]["name"], "showroom_model.jpg")
        self.assertEqual(images[1]["name"], "pool_amenities.jpg")

    def test_rental_image_candidates_deduplicate_copies_across_drive_subfolders(self):
        files = [
            {**_file("bedroom.jpg", "image/jpeg", "other", "Unit 501"),
             "md5Checksum": "same-photo"},
            {**_file("bedroom-copy.jpg", "image/jpeg", "other", "Unit PB001"),
             "md5Checksum": "same-photo"},
            {**_file("kitchen.jpg", "image/jpeg", "other", "Unit PB001"),
             "md5Checksum": "kitchen-photo"},
        ]
        selected = classifier.select_files_for_download(
            files, max_files=20, max_images=10, max_other=3,
            deduplicate_images=True,
        )
        self.assertEqual({file["name"] for file in selected}, {"bedroom.jpg", "kitchen.jpg"})

    def test_download_candidate_pool_balances_filename_scenes_before_vision_review(self):
        files = [
            *[_file(f"bathroom_{i:02}.jpg", "image/jpeg", "other", "Photos")
              for i in range(8)],
            _file("bedroom_main.jpg", "image/jpeg", "other", "Photos"),
            _file("pool_garden.jpg", "image/jpeg", "other", "Photos"),
            _file("living_room.jpg", "image/jpeg", "other", "Photos"),
        ]
        selected = classifier.select_files_for_download(
            files, max_files=20, max_images=8, max_other=3,
        )
        images = [file["name"] for file in selected if file["mimeType"].startswith("image/")]

        self.assertEqual(len(images), 8)
        self.assertIn("pool_garden.jpg", images)
        self.assertIn("bedroom_main.jpg", images)
        self.assertIn("living_room.jpg", images)

    def test_construction_images_included_not_excluded(self):
        """Construction progress images are included (not excluded anymore)."""
        files = [
            _file("showroom_unit.jpg", "image/jpeg", "other"),
            _file("construction_progress.jpg", "image/jpeg", "other"),
            _file("avance_obra.jpg", "image/jpeg", "other"),
            _file("logo_empresa.png", "image/png", "other"),
            _file("inauguration_fiesta.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        images = [f for f in sel if f["mimeType"].startswith("image/")]
        # showroom + 2 construction = 3 images; logos/events excluded
        self.assertEqual(len(images), 3)
        self.assertEqual(images[0]["name"], "showroom_unit.jpg")

    def test_image_scoring_with_path(self):
        """Folder path should also influence image scoring."""
        files = [
            _file("photo.jpg", "image/jpeg", "other", path="Renders/3D"),
            _file("photo2.jpg", "image/jpeg", "other", path="Eventos/Inauguracion"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        images = [f for f in sel if f["mimeType"].startswith("image/")]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["name"], "photo.jpg")

    def test_spreadsheet_price_list_selected(self):
        """A Google Sheets price list (exportable to PDF) must be selected as a
        document, not dropped — it carries the development's prices."""
        files = [
            _file("Precios Akasha", "application/vnd.google-apps.spreadsheet", "price_list"),
            _file("brochure.pdf", "application/pdf", "brochure"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        self.assertIn("price_list", types)
        self.assertIn("brochure", types)
        # The spreadsheet is treated as a document (not an image/video).
        self.assertEqual(sel[0]["doc_type"], "brochure")
        self.assertEqual(sel[1]["doc_type"], "price_list")

    def test_presentation_selected_as_document(self):
        """A Google Slides presentation (exportable to PDF) is a document."""
        files = [
            _file("Presentacion", "application/vnd.google-apps.presentation", "brochure"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        self.assertEqual(len(sel), 1)
        self.assertEqual(sel[0]["doc_type"], "brochure")

    def test_price_list_image_selected_as_document(self):
        """A price list shared as a PNG image must be selected as a document
        (prioritized), not buried in the gallery image pool."""
        files = [
            _file("Lista de precios 2024.png", "image/png", "price_list"),
            _file("brochure.pdf", "application/pdf", "brochure"),
            _file("photo1.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        # price_list + brochure come first (documents), then the gallery image.
        self.assertEqual(types[0], "brochure")
        self.assertEqual(types[1], "price_list")
        self.assertIn("other", types)

    def test_brochure_image_selected_as_document(self):
        """A brochure shared as an image is a document, not a gallery image."""
        files = [
            _file("brochure.png", "image/png", "brochure"),
            _file("photo.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        self.assertEqual(types[0], "brochure")
        self.assertIn("other", types)


class ClassifyFileTest(unittest.TestCase):
    def test_skips_sensitive_docs(self):
        # Bank account / purchase / reservation docs must be skipped.
        for name in ["Cuenta Bancaria MXN.pdf", "Offer To Purchase.pdf",
                     "Reservation Letter.pdf", "Bank Account USD.pdf"]:
            self.assertEqual(classifier.classify_file(name, "", "application/pdf"), "skip",
                             f"expected skip for {name}")

    def test_classifies_price_list(self):
        self.assertEqual(classifier.classify_file("PRICE LIST 2026.pdf", "", "application/pdf"), "price_list")

    def test_classifies_brochure(self):
        self.assertEqual(classifier.classify_file("Brochure.pdf", "", "application/pdf"), "brochure")

    def test_payment_filename_overrides_price_list_folder(self):
        self.assertEqual(
            classifier.classify_file(
                "DESCUENTOS AUTORIZADOS BOJO -AGOSTO 2026.pdf",
                "2. Lista de precios",
                "application/pdf",
            ),
            "financing_plan",
        )

    def test_payment_filename_variants_are_financing(self):
        for name in ("MGLR_Esquemas_240620.pdf", "MetodosdePago2.pdf"):
            self.assertEqual(
                classifier.classify_file(name, "2. Lista de precios", "application/pdf"),
                "financing_plan",
            )

    def test_refines_payment_only_price_list(self):
        self.assertEqual(
            classifier.refine_document_type(
                "price_list",
                {"financing_plan": "30% during construction", "price_range": None},
                "ESQUEMA DE PAGOS: 30% enganche, 70% contra entrega",
            ),
            "financing_plan",
        )

    def test_keeps_price_list_with_unit_price_evidence(self):
        data = {
            "financing_plan": "30% during construction",
            "price_range": "3,711,602 - 8,751,329 MXN",
        }
        self.assertEqual(
            classifier.refine_document_type(
                "price_list", data, "Prices from $3,711,602 MXN; 30% enganche",
            ),
            "price_list",
        )

    def test_image_price_list_classified(self):
        """An image price list (e.g. 'lista de precios.png' in a 'lista de
        precios' folder) must be classified as price_list, not 'other'."""
        self.assertEqual(
            classifier.classify_file("lista de precios.png", "lista de precios", "image/png"),
            "price_list")
        self.assertEqual(
            classifier.classify_file("Lista de Precios.jpg", "PRECIOS", "image/jpeg"),
            "price_list")

    def test_image_brochure_classified(self):
        self.assertEqual(
            classifier.classify_file("brochure.png", "BROCHURE", "image/png"),
            "brochure")

    def test_generic_image_still_other(self):
        """Generic photos (renders, unit shots) remain 'other' (gallery)."""
        self.assertEqual(
            classifier.classify_file("render 3d.jpg", "RENDERS", "image/jpeg"),
            "other")
        self.assertEqual(
            classifier.classify_file("NC-AC-28.jpg", "Fotos areas comunes", "image/jpeg"),
            "other")


class DetectImageTagTest(unittest.TestCase):
    """Tests for detect_image_tag() — construction/showroom detection."""

    def test_construction_by_filename(self):
        f = {"name": "avance_obra_2026.jpg", "path": ""}
        self.assertEqual(classifier.detect_image_tag(f), "construction")

    def test_construction_phase(self):
        f = {"name": "phase_2_progress.jpg", "path": ""}
        self.assertEqual(classifier.detect_image_tag(f), "construction")

    def test_construction_by_path(self):
        f = {"name": "photo_001.jpg", "path": "Construction Progress/2026"}
        self.assertEqual(classifier.detect_image_tag(f), "construction")

    def test_showroom_by_filename(self):
        f = {"name": "showroom_model_unit.jpg", "path": ""}
        self.assertEqual(classifier.detect_image_tag(f), "showroom")

    def test_showroom_furnished(self):
        f = {"name": "amuebleado_piloto.jpg", "path": ""}
        self.assertEqual(classifier.detect_image_tag(f), "showroom")

    def test_showroom_by_path(self):
        f = {"name": "photo.jpg", "path": "Casa Muestra/Decorada"}
        self.assertEqual(classifier.detect_image_tag(f), "showroom")

    def test_marketing_image_returns_none(self):
        f = {"name": "pool_amenities.jpg", "path": ""}
        self.assertIsNone(classifier.detect_image_tag(f))

    def test_render_returns_none(self):
        """Renders are marketing, not construction."""
        f = {"name": "render_3d_vista.jpg", "path": ""}
        self.assertIsNone(classifier.detect_image_tag(f))


if __name__ == "__main__":
    unittest.main()


class PhotoInVideoFolderTest(unittest.TestCase):
    """A "PHOTOS & VIDEOS" folder must not turn a still image into a video tour."""

    def test_an_image_under_a_video_folder_is_a_photo(self):
        from mcp_server import classifier
        self.assertEqual(classifier.classify_file(
            "aflora-tulum-1-BR-GH-9.jpg",
            "4. PHOTOS & VIDEOS/PHOTOS/1. RESIDENCES/aflora-tulum-1-BR-GH-9.jpg",
            "image/jpeg"), "other")
        self.assertEqual(classifier.classify_file(
            "tour.mp4", "4. PHOTOS & VIDEOS/tour.mp4", "video/mp4"), "video_tour")

    def test_a_stored_video_tour_image_reads_as_a_photo(self):
        from mcp_server import catalog
        self.assertEqual(catalog.effective_document_type(
            "x", {"doc_type": "video_tour", "mime_type": "image/jpeg"}), "other")
        self.assertEqual(catalog.effective_document_type(
            "x", {"doc_type": "video_tour", "mime_type": "video/mp4"}), "video_tour")
