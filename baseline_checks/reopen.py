"""A legitimate recovery order survives reopening the local workbench."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from archive_coop.cabinet import IssuingCabinet
from archive_coop.policy import SITE_RECOVERY
from archive_coop.storage import Storage
from archive_coop.workbench import Workbench


class RecoveryReadback(unittest.TestCase):
    def test_reopened_workbench_retrieves_the_same_approved_page(self):
        with TemporaryDirectory(prefix="recover-") as path:
            storage = Storage(path)
            cabinet = IssuingCabinet(storage)
            desk = Workbench(storage, cabinet)
            cabinet.seal_volume("practice", [(1, "sample page")], SITE_RECOVERY)
            original = desk.recover("practice", ["东乙", "西乙"])

            reopened = Storage(path)
            fresh_desk = Workbench(reopened, IssuingCabinet(reopened))
            copy = fresh_desk.get_recovery_order(original["order_id"])

            self.assertTrue(copy["all_pages_recovered"])
            self.assertEqual(copy["volume_id"], "practice")
            self.assertEqual([(item["page_no"], item["text"]) for item in copy["delivered_pages"]],
                             [(1, "sample page")])
            self.assertEqual(copy, original)


if __name__ == "__main__":
    unittest.main()
