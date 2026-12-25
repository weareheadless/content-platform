import unittest
from unittest import mock

from mcp_server import brokercenter_root as bc


class AdmitNewTest(unittest.TestCase):
    def test_only_rows_with_their_own_folder_become_candidates(self):
        report = {"new": [
            {"name": "Own Folder", "drive_url": "https://drive.google.com/drive/folders/abcDEF123456", "zone": "Tulum", "shared": False},
            {"name": "Shared Drive", "drive_url": "https://drive.google.com/drive/folders/zzz999999999", "shared": True},
            {"name": "No Link", "drive_url": "", "shared": False},
            {"name": "Claimed", "drive_url": "https://drive.google.com/drive/folders/claimed11111", "shared": False},
        ]}

        def create(name, url, **kw):
            if name == "Claimed":
                raise ValueError("Drive folder is already claimed by another development: x")
            return {"development": {"slug": name.lower().replace(" ", "-")}}

        with mock.patch("mcp_server.development_service.create_candidate", side_effect=create) as cc:
            result = bc.admit_new(report)
        self.assertEqual(result["admitted"], ["own-folder"])
        self.assertEqual(result["skipped"], ["Shared Drive", "No Link"])
        self.assertEqual([f["name"] for f in result["failed"]], ["Claimed"])
        self.assertEqual(cc.call_args_list[0].kwargs["source"], "basetotal")
        self.assertEqual(cc.call_args_list[0].kwargs["metadata"], {"zone": "Tulum"})


if __name__ == "__main__":
    unittest.main()
