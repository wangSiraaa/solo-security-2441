"""修裱施作端：边界、有限变更、隔离层并入与可复看性。

运行：python -m unittest archive_coop.tests.test_restoration -v
"""

import shutil
import tempfile
import unittest

from ..cabinet import IssuingCabinet
from ..policy import SITE_RECOVERY
from ..restoration import (
    MARK_DEFERRED, MARK_IN_REVIEW, MARK_MERGED,
    RestorationBoard, RestorationError,
)
from ..storage import Storage
from ..workbench import Workbench

LEFT_TEXT = "左页正文较长一些的尾巴(接缝处)"
RIGHT_TEXT = "右页正文开头(接缝处)也很长"
PAGES = [(1, LEFT_TEXT), (2, RIGHT_TEXT)]


class RestorationCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="resttest_")
        self.storage = Storage(self.root)
        self.cab = IssuingCabinet(self.storage)
        self.bench = Workbench(self.storage, self.cab)
        self.board = RestorationBoard(self.storage, self.bench)
        self.cab.seal_volume("V", PAGES, SITE_RECOVERY)
        self.order = self.bench.recover("V", ["东甲", "西甲"])
        self.order_id = self.order["order_id"]
        self.task = self.board.sign_task(
            "T1", volume_id="V", order_id=self.order_id,
            page_extent=[1, 2], review_round=1,
            implementer="东甲", reviewer="西甲",
        )
        self.scope = self.board.open_scope("T1")
        self.scope_id = self.scope["scope_id"]
        # 早班在相邻页（page 2，即受托者写 page 1 时的旁页）落一段复查中标注
        self.early = self.board.stage_review_mark(
            self.scope_id, actor="东乙", page_no=2,
            digest=self._digest(2),
            span=[0, 3], replacement="修补",
        )

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _digest(self, page_no):
        return next(
            p["digest"] for p in self.board.readback(self.scope_id)["version"]["pages"]
            if p["page_no"] == page_no
        )

    def reopen(self):
        s = Storage(self.root)
        b = RestorationBoard(s, Workbench(s, IssuingCabinet(s)))
        return b

    # ------------------------------------------------------------ 边界
    def test_writer_page_determined_by_role(self):
        # 东甲份位 1 -> 较早页（page 1）结尾带可写；page 2 只读
        self.assertEqual(self.scope["allowed_pages"], [1])
        seg = {s["page_no"]: s for s in self.scope["segments"]}
        self.assertTrue(seg[1]["writable"])
        self.assertTrue(seg[1]["side"] == "tail")
        self.assertEqual(seg[1]["span"], [len(LEFT_TEXT) - 8, len(LEFT_TEXT)])
        self.assertFalse(seg[2]["writable"])
        self.assertEqual(seg[2]["span"], [0, min(len(RIGHT_TEXT), 8)])

    def test_excludes_pages_not_delivered(self):
        # 指向不存在的恢复单，开 [1,2] 必须被拒
        with self.assertRaises(RestorationError):
            self.board.sign_task(
                "T2", volume_id="V", order_id="ORD_missing",
                page_extent=[1, 2], review_round=1,
                implementer="东甲", reviewer="西甲",
            )

    # ------------------------------------------------------- 普通授权修改
    def test_ordinary_authorized_edit_merges_into_new_version(self):
        d = self.self_digest = self._digest(1)
        res = self.board.apply_mark(
            self.scope_id, actor="东甲", page_no=1, digest=d,
            span=[len(LEFT_TEXT) - 2, len(LEFT_TEXT)], replacement="补",
        )
        self.assertEqual(res["decision"], "approved")
        self.assertEqual(res["status"], MARK_MERGED)
        back = self.board.readback(self.scope_id)
        self.assertEqual(back["approved"][0]["mark_id"], res["mark_id"])
        page = next(p for p in back["version"]["pages"] if p["page_no"] == 1)
        # 不可写部分保留，仅接缝带内变更
        self.assertEqual(page["text"], LEFT_TEXT[:-2] + "补")
        self.assertEqual(page["text"][:len(LEFT_TEXT) - 2], LEFT_TEXT[:len(LEFT_TEXT) - 2])
        # 旁页未被波及
        right = next(p for p in back["version"]["pages"] if p["page_no"] == 2)
        self.assertEqual(right["text"], RIGHT_TEXT)

    def test_rejects_edit_outside_writable_band(self):
        d = self._digest(1)
        with self.assertRaises(RestorationError):
            self.board.apply_mark(
                self.scope_id, actor="东甲", page_no=1, digest=d,
                span=[0, 2], replacement="X",
            )

    def test_rejects_wrong_actor_and_unbound_digest(self):
        d = self._digest(1)
        with self.assertRaises(PermissionError):
            self.board.apply_mark(
                self.scope_id, actor="西甲", page_no=1, digest=d,
                span=[5, 6], replacement="Y",
            )
        with self.assertRaises(RestorationError):
            self.board.apply_mark(
                self.scope_id, actor="东甲", page_no=1, digest="bogus",
                span=[5, 6], replacement="Y",
            )
        with self.assertRaises(PermissionError):
            self.board.apply_mark(
                self.scope_id, actor="东甲", page_no=2, digest=self._digest(2),
                span=[0, 2], replacement="Z",
            )

    # ------------------------------------------------------ 隔离层按版次并入
    def test_deferred_then_reconciled_by_version(self):
        # 先取一段旁页无复查标注的 scope：删掉早班标注的生效（用新任务）
        task = self.board.sign_task(
            "T3", volume_id="V", order_id=self.order_id,
            page_extent=[1, 2], review_round=2,
            implementer="东甲", reviewer="西甲",
        )
        scope = self.board.open_scope("T3")
        d = next(p["digest"] for p in scope["original_pages"] if p["page_no"] == 1)
        res = self.board.apply_mark(
            scope["scope_id"], actor="东甲", page_no=1, digest=d,
            span=[len(LEFT_TEXT) - 2, len(LEFT_TEXT)], replacement="补",
        )
        self.assertEqual(res["decision"], "deferred")
        self.assertEqual(res["status"], MARK_DEFERRED)
        # 联络后，旁页复查标注到位，再按版次并入
        self.board.stage_review_mark(
            scope["scope_id"], actor="东乙", page_no=2,
            digest=next(p["digest"] for p in scope["original_pages"] if p["page_no"] == 2),
            span=[0, 3], replacement="修补",
        )
        rec = self.board.reconcile(scope["scope_id"])
        self.assertIn(res["mark_id"], rec["merged"])
        back = self.board.readback(scope["scope_id"])
        self.assertEqual(back["approved"][0]["mark_id"], res["mark_id"])

    # ------------------------------------------- 双人确认不扩权 / 记录可找回
    def test_two_person_confirmation_does_not_widen(self):
        d1 = self._digest(1)
        d2 = self._digest(2)
        r1 = self.board.confirm_position(self.scope_id, actor="东甲", page_no=1, digest=d1)
        r2 = self.board.confirm_position(self.scope_id, actor="西乙", page_no=2, digest=d2)
        self.assertFalse(r1["widened"])
        self.assertFalse(r2["widened"])
        self.assertEqual(r1["allowed_pages"], [1])
        # 想改旁页仍被拒
        with self.assertRaises(PermissionError):
            self.board.apply_mark(
                self.scope_id, actor="东甲", page_no=2, digest=d2,
                span=[0, 2], replacement="Z",
            )

    def test_marks_and_protections_resolve_to_actual_image(self):
        mark = self.early
        got = self.board.resolve_mark(mark["mark_id"])
        self.assertEqual(got["image_ref"]["page_no"], 2)
        self.assertEqual(got["image_ref"]["digest"], self._digest(2))
        # 重开后仍可回查
        b = self.reopen()
        self.assertEqual(b.resolve_mark(mark["mark_id"])["resolved_text"], RIGHT_TEXT)

    def test_original_and_proof_pages_reviewable_after_reopen(self):
        b = self.reopen()
        mat = b.review_material(self.scope_id)
        self.assertEqual([p["text"] for p in mat["original_image"]], [LEFT_TEXT, RIGHT_TEXT])
        self.assertEqual(mat["original_image"], mat["proof_pages"])

    # ------------------------------------------- 重概括：保存边界实际变动
    def test_rescope_page_extent_changes_saved_boundary(self):
        # 换相邻页幅（同一本册的恢复页幅）
        cab = IssuingCabinet(self.storage)
        bench = Workbench(self.storage, cab)
        board = RestorationBoard(self.storage, bench)
        cab.seal_volume("W", [(1, "一" * 12), (2, "二" * 12), (3, "三" * 12)],
                        SITE_RECOVERY)
        order = bench.recover("W", ["东甲", "西甲"])
        board.sign_task("TW", volume_id="W", order_id=order["order_id"],
                        page_extent=[1, 2], review_round=1,
                        implementer="东甲", reviewer="西甲")
        s1 = board.open_scope("TW")
        s2 = board.open_scope("TW", page_extent=[2, 3], reason="改恢复页幅")
        self.assertEqual(s2["revision"], 2)
        self.assertEqual(s2["page_extent"], [2, 3])
        self.assertNotEqual(s1["boundary"], s2["boundary"])
        self.assertTrue(s2["history"][-1]["event"] == "rescope")

    def test_rescope_role_changes_saved_boundary(self):
        # 只换施作者角色：保存的可写侧随角色改变
        rev0 = self.board.readback(self.scope_id)["revision"]
        s2 = self.board.open_scope("T1", implementer="东乙", reason="换施作者角色")
        self.assertEqual(s2["revision"], rev0 + 1)
        self.assertEqual(s2["allowed_pages"], [2])
        self.assertNotEqual(s2["boundary"], self.scope["boundary"])
        hist = s2["history"][-1]
        self.assertEqual(hist["event"], "rescope")
        self.assertEqual(hist["old"]["implementer"], "东甲")
        self.assertEqual(hist["new"]["implementer"], "东乙")


if __name__ == "__main__":
    unittest.main()
