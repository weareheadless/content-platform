# -*- coding: utf-8 -*-
"""A vision call states the image's real type, not always `image/jpeg`.

The live scanner sent a PNG price list as `data:image/jpeg;base64,...` and
commandcode rejected it with HTTP 400 ("The image data is not a JPEG image,
which its data URL says it is"). Every builder now goes through one helper that
reads the type from the bytes.
"""
from __future__ import annotations

import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import image_data_url, price_sqm


def _image_bytes(fmt: str) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (2, 2), (10, 20, 30)).save(out, format=fmt)
    return out.getvalue()


def _payload(url: str) -> bytes:
    return base64.b64decode(url.split(",", 1)[1])


class SniffTest(unittest.TestCase):
    def test_magic_numbers(self):
        self.assertEqual(image_data_url.sniff_image_type(_image_bytes("PNG")), "image/png")
        self.assertEqual(image_data_url.sniff_image_type(_image_bytes("JPEG")), "image/jpeg")
        self.assertEqual(image_data_url.sniff_image_type(_image_bytes("WEBP")), "image/webp")
        self.assertEqual(image_data_url.sniff_image_type(_image_bytes("GIF")), "image/gif")
        self.assertIsNone(image_data_url.sniff_image_type(b"not an image at all"))


class DataUrlTest(unittest.TestCase):
    def test_png_bytes_get_the_png_type(self):
        data = _image_bytes("PNG")
        url = image_data_url.data_url_for_bytes(data)
        self.assertTrue(url.startswith("data:image/png;base64,"), url[:40])
        self.assertEqual(_payload(url), data)

    def test_jpeg_bytes_get_the_jpeg_type(self):
        data = _image_bytes("JPEG")
        url = image_data_url.data_url_for_bytes(data)
        self.assertTrue(url.startswith("data:image/jpeg;base64,"), url[:40])

    def test_webp_bytes_keep_an_accepted_type(self):
        data = _image_bytes("WEBP")
        url = image_data_url.data_url_for_bytes(data)
        self.assertTrue(url.startswith("data:image/webp;base64,"), url[:40])
        self.assertIn(image_data_url.sniff_image_type(data),
                      image_data_url.ACCEPTED_TYPES)

    def test_gif_bytes_keep_an_accepted_type(self):
        url = image_data_url.data_url_for_bytes(_image_bytes("GIF"))
        self.assertTrue(url.startswith("data:image/gif;base64,"), url[:40])

    def test_an_unaccepted_format_is_converted_to_png(self):
        # BMP is a real image but not a type the vision API takes.
        url = image_data_url.data_url_for_bytes(_image_bytes("BMP"))
        self.assertTrue(url.startswith("data:image/png;base64,"), url[:40])
        self.assertEqual(image_data_url.sniff_image_type(_payload(url)), "image/png")

    def test_bytes_that_are_not_an_image_are_rejected_clearly(self):
        with self.assertRaises(image_data_url.UnsupportedImageError) as caught:
            image_data_url.data_url_for_bytes(b"not an image", source="sheet.pdf")
        self.assertIn("sheet.pdf", str(caught.exception))
        self.assertIn("data URL", str(caught.exception))

    def test_path_reads_the_bytes_not_the_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A PNG that a careless producer named `.jpg`.
            path = Path(tmp) / "sheet.jpg"
            path.write_bytes(_image_bytes("PNG"))
            url = image_data_url.data_url_for_path(path)
        self.assertTrue(url.startswith("data:image/png;base64,"), url[:40])


class VisionPathTest(unittest.TestCase):
    def test_a_single_image_is_sent_with_its_real_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "sheet.png"
            image.write_bytes(_image_bytes("PNG"))
            with mock.patch.object(price_sqm.config, "VISION_API_KEY", "k"), \
                    mock.patch.object(price_sqm.extractor, "chat_completion",
                                      return_value=('{"price_range": null}', "stop")) as call:
                price_sqm._extract_price_data_from_image("Dev", image)
        messages = call.call_args.kwargs["messages"]
        image_part = messages[0]["content"][1]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_a_rendered_page_is_sent_with_its_real_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "sheet.pdf"
            pdf.write_bytes(b"%PDF-1.4 image-only price list")
            page = Path(tmp) / "page-1.png"
            page.write_bytes(_image_bytes("PNG"))
            with mock.patch.object(price_sqm.config, "VISION_API_KEY", "k"), \
                    mock.patch.object(price_sqm.extractor, "render_pdf_pages",
                                      return_value=[page]), \
                    mock.patch.object(price_sqm.extractor, "chat_completion",
                                      return_value=('{"price_range": null}', "stop")) as call:
                price_sqm._extract_price_data_via_vision("Dev", str(pdf))
        messages = call.call_args.kwargs["messages"]
        image_part = messages[0]["content"][1]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main()
