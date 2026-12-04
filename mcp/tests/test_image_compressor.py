# -*- coding: utf-8 -*-
"""Image compression must survive a source that is already its own destination.

A Drive file whose name already ends in `.webp` makes
`result.with_suffix(".webp")` the same path as the downloaded file. When the
re-encoded WebP is not smaller, the compressor keeps the original — and the old
code did that by copying the file onto itself, which raises `SameFileError`.

The cost was not a crash in isolation: the exception propagated out of one
development's ingest, and every hourly scanner run from 2026-11-28 to 2026-12-03
was recorded as `failed` because of that single image. A run that reports failure
because one file is its own destination hides real failures behind it.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import image_compressor


class SameFileTest(unittest.TestCase):
    def _tiny_webp(self, path: Path) -> None:
        """A real, already-optimised WebP: re-encoding it will not be smaller."""
        from PIL import Image
        Image.new("RGB", (8, 8), (120, 30, 30)).save(path, format="WEBP", quality=95)

    def test_an_already_webp_source_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photo.webp"
            self._tiny_webp(path)
            result = image_compressor.compress_image(path, path)
            self.assertIsNotNone(result, "a source equal to the destination must not fail")
            self.assertTrue(path.exists())

    def test_keeping_the_original_does_not_copy_onto_itself(self):
        """The copy must be skipped when source and destination are the same path.

        Asserted on behaviour: a copy onto itself raises `SameFileError`, so a
        successful return with no `shutil.copy2` call is the guarantee. mtime is
        deliberately not compared — it is not the contract and its resolution made
        the test pass or fail depending on the filesystem's timer.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.webp"
            self._tiny_webp(src)
            with mock.patch("shutil.copy2") as copy:
                result = image_compressor.compress_image(src, src)
            self.assertIsNotNone(result)
            copy.assert_not_called()
            self.assertTrue(src.exists())

    def test_a_different_destination_is_still_written(self):
        """The guard must not turn "copy the original" into "write nothing"."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.webp"
            self._tiny_webp(src)
            dst = Path(tmp) / "out" / "b.webp"
            result = image_compressor.compress_image(src, dst)
            self.assertIsNotNone(result)
            self.assertTrue(dst.exists())
            self.assertTrue(src.exists())


if __name__ == "__main__":
    unittest.main()
