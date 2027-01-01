import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest import mock


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_drip_vision.py"
_SPEC = importlib.util.spec_from_file_location("backfill_drip_vision_limit_test", _SCRIPT)
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


class DripBackfillLimitTest(unittest.TestCase):
    def run_cli(self, argv, rows=(), outcomes=None):
        conn = mock.Mock()
        conn.execute.side_effect = [
            mock.Mock(fetchall=mock.Mock(return_value=list(rows))),
            mock.Mock(fetchone=mock.Mock(return_value=(0, 0.0, 0))),
        ]
        process = mock.Mock(return_value=True, side_effect=outcomes)
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.db, "get_conn", return_value=conn), \
             mock.patch.object(backfill.drip_vision, "initialize"), \
             mock.patch.object(backfill.drip_vision, "process", process), \
             mock.patch.object(sys, "argv", ["backfill_drip_vision.py", *argv]), \
             mock.patch("builtins.print") as output:
            backfill.main()
        return process, output

    def test_apply_limit_zero_makes_no_provider_attempts(self):
        rows = [{"id": 1}, {"id": 2}]
        process, output = self.run_cli(["--apply", "--limit", "0"], rows)
        process.assert_not_called()
        report = json.loads(output.call_args.args[0])
        self.assertEqual(report["attempts"], 0)
        self.assertEqual(report["pending_at_start"], 2)

    def test_negative_limit_is_rejected_before_database_access(self):
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.db, "get_conn") as get_conn, \
             mock.patch.object(sys, "argv",
                               ["backfill_drip_vision.py", "--apply", "--limit", "-1"]):
            with self.assertRaises(SystemExit) as raised:
                backfill.main()
        self.assertEqual(raised.exception.code, 2)
        get_conn.assert_not_called()

    def test_positive_limit_does_not_count_held_source_as_attempt(self):
        rows = [{"id": 1}, {"id": 2}, {"id": 3}]
        process, output = self.run_cli(["--apply", "--limit", "1"], rows, [False, True, True])
        self.assertEqual([call.args[0]["id"] for call in process.call_args_list], [1, 2])
        report = json.loads(output.call_args.args[0])
        self.assertEqual(report["attempts"], 1)
        self.assertEqual(report["holds"], 1)


if __name__ == "__main__":
    unittest.main()
