"""A production process that imports unittest.mock is not a test run."""
import os
import sys
import unittest
from unittest import mock

from mcp_server import db, ingestion_client


class ProductionImportOfUnittestTest(unittest.TestCase):
    def test_unittest_module_alone_is_not_a_test_run(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("MCP_TEST_ISOLATION", "PYTEST_CURRENT_TEST")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "orig_argv", ["python", "scripts/run_mcp_scanner.py"]), \
                mock.patch.object(sys, "argv", ["scripts/run_mcp_scanner.py"]):
            self.assertIn("unittest", sys.modules)
            self.assertFalse(db._running_under_tests())
            self.assertFalse(ingestion_client._running_under_tests())

    def test_isolation_env_is_a_test_run(self):
        with mock.patch.dict(os.environ, {"MCP_TEST_ISOLATION": "1"}):
            self.assertTrue(db._running_under_tests())
