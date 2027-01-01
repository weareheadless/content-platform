from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

import importlib.util
from pathlib import Path

script = Path(__file__).resolve().parents[1] / "scripts" / "backfill_addresses.py"
spec = importlib.util.spec_from_file_location("_test_backfill_addresses", script)
backfill_addresses = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill_addresses)


ROW = {
    "slug": "test-home",
    "lifecycle_state": "active",
    "gmaps_lat": 19.4,
    "gmaps_lng": -99.1,
    "gmaps_formatted_address": None,
}


class BackfillAddressesLimitTests(unittest.TestCase):
    def run_main(self, argv):
        output = io.StringIO()
        with mock.patch("sys.argv", ["backfill_addresses.py", *argv]):
            with contextlib.redirect_stdout(output):
                result = backfill_addresses.main()
        return result, output.getvalue()

    def test_omitted_limit_processes_all_pending(self):
        with (
            mock.patch.object(backfill_addresses, "pending", return_value=[ROW, ROW]),
            mock.patch.object(backfill_addresses, "api_key", return_value="fake-key"),
            mock.patch.object(backfill_addresses, "reverse", return_value=None) as reverse,
        ):
            result, _ = self.run_main(["--apply"])
        self.assertEqual(result, 0)
        self.assertEqual(reverse.call_count, 2)

    def test_positive_limit_caps_processing(self):
        with (
            mock.patch.object(backfill_addresses, "pending", return_value=[ROW, ROW]),
            mock.patch.object(backfill_addresses, "api_key", return_value="fake-key"),
            mock.patch.object(backfill_addresses, "reverse", return_value=None) as reverse,
        ):
            result, _ = self.run_main(["--apply", "--limit", "1"])
        self.assertEqual(result, 0)
        reverse.assert_called_once()

    def test_zero_returns_before_key_or_provider(self):
        with (
            mock.patch.object(backfill_addresses, "pending", return_value=[ROW]),
            mock.patch.object(backfill_addresses, "api_key") as api_key,
            mock.patch.object(backfill_addresses, "reverse", return_value=None) as reverse,
        ):
            result, _ = self.run_main(["--apply", "--limit", "0"])
        self.assertEqual(result, 0)
        api_key.assert_not_called()
        reverse.assert_not_called()

    def test_negative_errors_before_database(self):
        with mock.patch.object(backfill_addresses, "pending") as pending:
            with self.assertRaises(SystemExit) as error:
                self.run_main(["--apply", "--limit", "-1"])
        self.assertEqual(error.exception.code, 2)
        pending.assert_not_called()


if __name__ == "__main__":
    unittest.main()
