import unittest
from unittest import mock

from mcp_server import change_events


class RecordIngestedFileEventTest(unittest.TestCase):
    def test_new_price_list_event_uses_final_persisted_classification(self):
        document = {
            "drive_file_id": "file-1", "drive_name": "Lista en pesos.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
            "local_path": "/catalog/file-1.pdf", "md5": "hash-1",
        }
        with mock.patch.object(change_events.db, "record_change_event", return_value={"id": 1}) as record:
            result = change_events.record_ingested_file(
                "shangri-la-villas", {"id": "file-1", "name": "Lista en pesos.pdf"},
                document, run_id=7,
            )
        self.assertEqual(result["id"], 1)
        args, kwargs = record.call_args
        self.assertEqual(args[0], "price_list_added")
        self.assertEqual(kwargs["dev_slug"], "shangri-la-villas")
        self.assertEqual(kwargs["run_id"], 7)
        self.assertEqual(kwargs["details"]["mime_type"], "application/pdf")

    def test_failed_unpersisted_file_cannot_create_event(self):
        with mock.patch.object(change_events.db, "record_change_event") as record:
            with self.assertRaises(ValueError):
                change_events.record_ingested_file(
                    "shangri-la-villas", {"id": "file-2"},
                    {"drive_file_id": "file-2", "local_path": ""},
                )
        record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
