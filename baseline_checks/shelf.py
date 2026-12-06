"""A sealed packet reaches the destination's visible cabinet on signed receipt."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from archive_coop.cabinet import IssuingCabinet
from archive_coop.policy import SITE_RECOVERY
from archive_coop.storage import Storage
from archive_coop.workbench import Workbench


class CabinetReceipt(unittest.TestCase):
    def test_destination_sees_a_legitimately_received_envelope(self):
        with TemporaryDirectory(prefix="cabinet-") as path:
            storage = Storage(path)
            cabinet = IssuingCabinet(storage)
            desk = Workbench(storage, cabinet)
            cabinet.seal_volume("training", [(1, "sample")], SITE_RECOVERY)
            packet, = cabinet.envelopes_held_by("东甲")
            envelope_id = packet["envelope_id"]
            receipt = cabinet.start_handover(envelope_id, "东甲", "东乙")

            def presented(holder):
                return {item["envelope_id"] for item in desk.present_envelopes("training", [holder])}

            self.assertNotIn(envelope_id, presented("东甲"))
            self.assertNotIn(envelope_id, presented("东乙"))
            cabinet.sign_handover(receipt["receipt_id"], "东乙")
            self.assertNotIn(envelope_id, presented("东甲"))
            self.assertIn(envelope_id, presented("东乙"))


if __name__ == "__main__":
    unittest.main()
