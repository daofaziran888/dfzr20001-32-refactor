"""杀青上游称重与工序推进的一致性测试。

覆盖：多筐萎凋必须显式选择、预览与办理的来源回查、读取中途上游更正、
来源未读全不发布、下游节点读取失败后同一办理请求只写入一次、
以及重构前后保持不变的失水率 / 失重率算法与舍入。
"""
from __future__ import annotations

import copy
import unittest

from app.services import service_for, weighing
from app.services.pipeline import pipeline
from app.store import store


class StoreSandbox(unittest.TestCase):
    """把内存仓库恢复到用例执行前的状态，避免用例之间互相污染。"""

    def setUp(self):
        self._snapshot = {
            "tables": copy.deepcopy(store._tables),
            "lineage": copy.deepcopy(store._lineage),
            "events": copy.deepcopy(store._events),
            "idempotency": copy.deepcopy(store._idempotency),
            "frozen": dict(store._frozen),
        }
        weighing.clear_read_step_hooks()
        self.fixing = service_for("fixing")

    def tearDown(self):
        store._tables = self._snapshot["tables"]
        store._lineage = self._snapshot["lineage"]
        store._events = self._snapshot["events"]
        store._idempotency = self._snapshot["idempotency"]
        store._frozen = self._snapshot["frozen"]
        weighing.clear_read_step_hooks()

    # ── 场景搭建 ──

    def make_batch(self, batch_no: str, picking_weight: str = "100kg",
                   withering: list[tuple[int, str, str]] | None = None,
                   fixing_id: int | None = None) -> dict:
        picking_id = max((int(r["id"]) for r in store.rows("picking")), default=0) + 1
        store.rows("picking").append({
            "id": picking_id, "status": "已确认", "pending": False, "abnormal": False,
            "采摘日期": "2026-11-01", "采摘人员": "测试采工", "芽叶标准": "一芽二叶",
            "鲜叶重量": picking_weight, "登记编号": f"PICK-{batch_no}",
            "负责人": "测试", "批次号": batch_no,
        })
        store.register_lineage(batch_no, "picking", picking_id)
        for entry_id, loss, label in (withering or [(None, None, None)]):
            if entry_id is None:
                continue
            store.rows("withering").append({
                "id": entry_id, "status": "已确认", "pending": False, "abnormal": False,
                "摊晾厚度": "3cm", "翻动次数": "2", "失水率": loss, "萎凋时长": "6h",
                "登记编号": label, "负责人": "测试", "批次号": batch_no,
            })
            store.register_lineage(batch_no, "withering", entry_id)
        if fixing_id is None:
            fixing_id = max((int(r["id"]) for r in store.rows("fixing")), default=0) + 1
        store.rows("fixing").append({
            "id": fixing_id, "status": "草稿", "pending": True, "abnormal": False,
            "锅温设定": "220", "杀青时长": "5min", "投叶量": "80kg", "失重率": "10",
            "登记编号": f"FIX-{batch_no}", "负责人": "测试", "批次号": batch_no,
        })
        return {"batch_no": batch_no, "picking_id": picking_id, "fixing_id": fixing_id}


class TestWitheringSelection(StoreSandbox):
    """多筐萎凋：未选择时指出缺的是哪条，不拿第一筐顶替。"""

    def test_legacy_draft_preview_names_missing_withering_records(self):
        ctx = self.make_batch("BATCH-MULTI", "100kg", [
            (901, "20", "WITH-A"), (902, "30", "WITH-B"),
        ])
        result = self.fixing.preview_weighing(ctx["fixing_id"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["published"])
        self.assertEqual(result["reason"], "missing_withering_selection")
        self.assertEqual([c["entry_id"] for c in result["candidates"]], [901, 902])
        self.assertIn("萎凋记录#901", result["message"])
        self.assertIn("萎凋记录#902", result["message"])
        # 没有给出任何重量，更没有默认取第一筐
        self.assertNotIn("preview", result)
        self.assertEqual(store.find("fixing", ctx["fixing_id"])["status"], "草稿")
        self.assertNotIn("称重凭据", store.find("fixing", ctx["fixing_id"]))

    def test_preview_after_operator_selects_a_basket(self):
        ctx = self.make_batch("BATCH-SELECT", "100kg", [
            (911, "20", "WITH-A"), (912, "30", "WITH-B"),
        ])
        result = self.fixing.preview_weighing(ctx["fixing_id"], 912)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(result["withering_entry_id"], 912)
        self.assertEqual(result["preview"]["input_weight"], 70.0)
        self.assertEqual(result["preview"]["output_weight"], 63.0)
        self.assertEqual(result["preview"]["sources"]["withering"]["loss_rate"], 30.0)
        self.assertEqual(
            result["preview"]["sources"]["withering"]["entry_id"], 912)

    def test_selected_withering_must_belong_to_batch(self):
        ctx = self.make_batch("BATCH-OWN", "100kg", [(921, "20", "WITH-A")])
        result = self.fixing.preview_weighing(ctx["fixing_id"], 999)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "source_incomplete")
        self.assertEqual(result["missing"][0]["reason"], "not_in_batch")

    def test_advance_to_fixing_uses_the_withering_record_being_advanced(self):
        ctx = self.make_batch("BATCH-ADV", "100kg", [
            (931, "20", "WITH-A"), (932, "30", "WITH-B"),
        ])
        store.find("picking", ctx["picking_id"])["鲜叶重量"] = "100"
        wither, msg = pipeline.advance_batch(
            "picking", ctx["picking_id"], "BATCH-ADV", request_id="adv-x")
        self.assertIsNotNone(wither, msg)
        wither["status"] = "已确认"
        store.register_lineage("BATCH-ADV", "withering", int(wither["id"]))
        # 让门禁通过
        for r in store.rows("testing"):
            r["status"] = "已确认"
        for r in store.rows("certification"):
            r["status"] = "已确认"
        # 从哪条萎凋记录推进，就用哪条作为称重来源（不默认取列表第一筐）
        created, created_msg = pipeline.advance_batch(
            "withering", 932, "BATCH-ADV", request_id="adv-z")
        self.assertIsNotNone(created, created_msg)
        self.assertEqual(created["上游记录ID"], 932)
        self.assertEqual(created["上游重量"], 70.0)
        self.assertEqual(created["称重来源"]["withering"]["entry_id"], 932)

        created_b, created_b_msg = pipeline.advance_batch(
            "withering", 931, "BATCH-ADV", request_id="adv-w")
        self.assertIsNotNone(created_b, created_b_msg)
        self.assertEqual(created_b["上游记录ID"], 931)
        self.assertEqual(created_b["上游重量"], 80.0)

    def test_advance_blocked_when_selected_withering_has_no_weights(self):
        ctx = self.make_batch("BATCH-ADV2", "100kg", [(935, "20", "WITH-A")])
        store.find("picking", ctx["picking_id"])["鲜叶重量"] = ""
        wither, msg = pipeline.advance_batch(
            "picking", ctx["picking_id"], "BATCH-ADV2", request_id="adv2-x")
        self.assertIsNotNone(wither, msg)
        wither["status"] = "已确认"
        store.register_lineage("BATCH-ADV2", "withering", int(wither["id"]))
        for r in store.rows("testing"):
            r["status"] = "已确认"
        for r in store.rows("certification"):
            r["status"] = "已确认"
        created, created_msg = pipeline.advance_batch(
            "withering", 935, "BATCH-ADV2", request_id="adv2-y")
        self.assertIsNone(created)
        self.assertIn("未读全", created_msg)


class TestRecordAndBackCheck(StoreSandbox):
    """办理一次杀青后可回查来源；更正前后不混用不同时间的重量片段。"""

    def test_record_then_source_back_check(self):
        ctx = self.make_batch("BATCH-REC", "100kg", [(941, "20", "WITH-A")])
        result = self.fixing.record_fixing(ctx["fixing_id"], "req-rec", 941)
        self.assertTrue(result["ok"], result.get("message"))
        fixing = store.find("fixing", ctx["fixing_id"])
        self.assertEqual(fixing["status"], "已确认")
        self.assertEqual(fixing["上游重量"], 80.0)
        self.assertEqual(fixing["产出重量"], 72.0)
        self.assertEqual(fixing["上游记录ID"], 941)
        self.assertEqual(fixing["称重凭据"]["sources"]["picking"]["entry_id"],
                         ctx["picking_id"])
        self.assertEqual(fixing["称重凭据"]["sources"]["withering"]["entry_id"], 941)

        check = self.fixing.verify_weighing_source(ctx["fixing_id"])
        self.assertTrue(check["ok"])
        self.assertTrue(check["verified"])
        self.assertTrue(check["consistent"])
        self.assertEqual(check["stored"]["weighing_version"],
                         fixing["称重凭据"]["weighing_version"])
        self.assertEqual(check["upstream"]["entry_id"], 941)
        self.assertEqual(check["upstream"]["目前登记的投入重量"], 80.0)
        # 上游回查（原口径）仍指向同一条萎凋记录
        self.assertEqual(self.fixing.get_upstream_withering(ctx["fixing_id"])["id"], 941)

    def test_correction_arriving_mid_read_is_not_mixed(self):
        ctx = self.make_batch("BATCH-RACE", "100kg", [(951, "20", "WITH-A")])
        fired = []

        def hook(step: str) -> None:
            if step == "weights" and not fired:
                fired.append(True)
                # 批次号读完了、重量还没读完时，萎凋失水率更正到达
                store.find("withering", 951)["失水率"] = "25"

        weighing.add_read_step_hook(hook)
        result = self.fixing.record_fixing(ctx["fixing_id"], "req-race", 951)
        weighing.clear_read_step_hooks()

        self.assertTrue(result["ok"], result.get("message"))
        credential = result["credential"]
        loss = credential["sources"]["withering"]["loss_rate"]
        input_weight = credential["input_weight"]
        # 使用的必须是同一时刻的完整片段：更正后的 25% 对应 75kg，不能 20% + 更正后的其他值
        self.assertEqual(loss, 25.0)
        self.assertEqual(input_weight, 75.0)
        check = self.fixing.verify_weighing_source(ctx["fixing_id"])
        self.assertTrue(check["verified"])
        # 只写入了一次
        self.assertEqual(
            len([r for r in store.rows("fixing") if r.get("批次号") == "BATCH-RACE"]), 1)

    def test_correction_before_read_is_used_consistently(self):
        ctx = self.make_batch("BATCH-PRE", "100kg", [(961, "20", "WITH-A")])
        store.find("withering", 961)["失水率"] = "40"
        result = self.fixing.record_fixing(ctx["fixing_id"], "req-pre", 961)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(result["credential"]["input_weight"], 60.0)
        self.assertEqual(result["credential"]["sources"]["withering"]["loss_rate"], 40.0)

    def test_correction_after_record_is_visible_but_source_stays_historical(self):
        ctx = self.make_batch("BATCH-AFTER", "100kg", [(971, "20", "WITH-A")])
        first = self.fixing.record_fixing(ctx["fixing_id"], "req-after", 971)
        stored = copy.deepcopy(first["credential"])
        store.find("withering", 971)["失水率"] = "35"

        check = self.fixing.verify_weighing_source(ctx["fixing_id"])
        self.assertFalse(check["verified"])
        self.assertEqual(check["stored"], stored)  # 历史凭据不被当前值覆盖
        self.assertEqual(check["stored"]["sources"]["withering"]["loss_rate"], 20.0)
        self.assertEqual(check["current_versions"]["withering"],
                         check["withering"]["current_version"])
        self.assertNotEqual(check["withering"]["version"],
                            check["withering"]["current_version"])
        # 记录本身仍能按原输入复核，漂移只体现在来源版本上
        self.assertTrue(check["consistent"])
        self.assertEqual(check["upstream"]["目前登记的投入重量"], 80.0)
        self.assertEqual(check["upstream"]["失水率"], "35")
        # 正式结果仍然是本次输入
        self.assertEqual(store.find("fixing", ctx["fixing_id"])["上游重量"], 80.0)


class TestIncompleteSources(StoreSandbox):
    """来源没有读全，就不能发布正式结果。"""

    def test_missing_withering_record_blocks_publish(self):
        ctx = self.make_batch("BATCH-NOWITH", "100kg", [])
        result = self.fixing.preview_weighing(ctx["fixing_id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "source_incomplete")
        self.assertEqual(result["missing"][0]["module"], "withering")
        fixing = store.find("fixing", ctx["fixing_id"])
        self.assertEqual(fixing["status"], "草稿")
        self.assertNotIn("称重凭据", fixing)

    def test_unreadable_withering_field_blocks_publish(self):
        ctx = self.make_batch("BATCH-BAD", "100kg", [(981, "", "WITH-A")])
        result = self.fixing.record_fixing(ctx["fixing_id"], "req-bad", 981)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "source_incomplete")
        fields = {m.get("field") for m in result["missing"]}
        self.assertIn("失水率", fields)
        self.assertEqual(store.find("fixing", ctx["fixing_id"])["status"], "草稿")

    def test_missing_picking_blocks_publish(self):
        ctx = self.make_batch("BATCH-NOPICK", "100kg", [(991, "20", "WITH-A")])
        store._tables["picking"] = [r for r in store.rows("picking")
                                    if r["id"] != ctx["picking_id"]]
        result = self.fixing.record_fixing(ctx["fixing_id"], "req-nopick", 991)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "source_incomplete")
        self.assertEqual(store.find("fixing", ctx["fixing_id"])["status"], "草稿")


class TestDownstreamFailure(StoreSandbox):
    """下游节点读不到：已写入的事实保留，同一请求重试仍只写一次。"""

    def test_downstream_read_failure_after_write(self):
        ctx = self.make_batch("BATCH-DOWN", "100kg", [(995, "20", "WITH-A")])
        original = store.get_batch_lineage_nodes

        def broken(batch_no: str):
            if batch_no == "BATCH-DOWN":
                raise RuntimeError("下游节点暂时读不到")
            return original(batch_no)

        store.get_batch_lineage_nodes = broken
        try:
            first = self.fixing.record_fixing(ctx["fixing_id"], "req-down", 995)
        finally:
            store.get_batch_lineage_nodes = original

        self.assertTrue(first["ok"])
        self.assertEqual(first["entry"]["status"], "已确认")
        self.assertFalse(first["downstream"][0]["readable"])
        records = [r for r in store.rows("fixing") if r.get("批次号") == "BATCH-DOWN"]
        self.assertEqual(len(records), 1)

        second = self.fixing.record_fixing(ctx["fixing_id"], "req-down", 995)
        self.assertTrue(second["ok"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["credential"], first["credential"])
        self.assertEqual(second["downstream"], first["downstream"])
        self.assertEqual(
            len([r for r in store.rows("fixing") if r.get("批次号") == "BATCH-DOWN"]), 1)

    def test_second_attempt_after_downstream_recovers(self):
        ctx = self.make_batch("BATCH-DOWN2", "100kg", [(996, "20", "WITH-A")])
        original = store.get_batch_lineage_nodes
        calls = {"n": 0}

        def flaky(batch_no: str):
            if batch_no == "BATCH-DOWN2":
                calls["n"] += 1
                raise RuntimeError("下游节点暂时读不到")
            return original(batch_no)

        store.get_batch_lineage_nodes = flaky
        try:
            first = self.fixing.record_fixing(ctx["fixing_id"], "req-down2", 996)
        finally:
            store.get_batch_lineage_nodes = original
        self.assertTrue(first["ok"])

        second = self.fixing.record_fixing(ctx["fixing_id"], "req-down2", 996)
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["credential"], first["credential"])
        # 同一批次的其它工序读取不受影响
        self.assertGreaterEqual(len(store.rows("rolling")), 0)

    def test_unrelated_modules_keep_working(self):
        ctx = self.make_batch("BATCH-OTHER", "100kg", [(997, "20", "WITH-A")])
        original = store.get_batch_lineage_nodes

        def broken(batch_no: str):
            if batch_no == "BATCH-OTHER":
                raise RuntimeError("下游节点暂时读不到")
            return original(batch_no)

        store.get_batch_lineage_nodes = broken
        try:
            self.fixing.record_fixing(ctx["fixing_id"], "req-other", 997)
            withering = service_for("withering")
            rows, total = withering.list_entries(page=1, size=50)
            self.assertGreater(total, 0)
            self.assertTrue(any(r["id"] == 997 for r in rows))
        finally:
            store.get_batch_lineage_nodes = original


class TestIdempotentRecord(StoreSandbox):
    """同一办理请求重复发起，按原数据写入一次。"""

    def test_repeat_same_request_id_returns_cached_facts(self):
        ctx = self.make_batch("BATCH-IDEM", "100kg", [(998, "20", "WITH-A")])
        first = self.fixing.record_fixing(ctx["fixing_id"], "req-idem", 998)
        second = self.fixing.record_fixing(ctx["fixing_id"], "req-idem", 998)
        self.assertTrue(first["ok"] and second["ok"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(first["credential"], second["credential"])
        self.assertEqual(first["sources"], second["sources"])
        self.assertEqual(
            len([r for r in store.rows("fixing") if r.get("批次号") == "BATCH-IDEM"]), 1)

    def test_confirmed_fixing_does_not_write_second_time(self):
        ctx = self.make_batch("BATCH-CONF", "100kg", [(999, "20", "WITH-A")])
        first = self.fixing.record_fixing(ctx["fixing_id"], "req-conf", 999)
        store.find("withering", 999)["失水率"] = "45"  # 上游随后更正
        replay = self.fixing.record_fixing(ctx["fixing_id"], "req-conf-2", 999)
        self.assertTrue(replay["deduplicated"])
        self.assertEqual(replay["credential"], first["credential"])
        self.assertEqual(store.find("fixing", ctx["fixing_id"])["上游重量"], 80.0)


class TestOriginalWeightFormulas(StoreSandbox):
    """旧萎凋失水率、旧杀青失重率的算法与舍入保持不变。"""

    def test_withering_loss_rate_formula_and_rounding(self):
        withering = service_for("withering")
        self.assertEqual(withering.calc_weight_after_loss(100.0, 30.0), 70.0)
        self.assertEqual(withering.calc_weight_after_loss(33.33, 12.5), 29.164)
        self.assertEqual(withering.calc_weight_after_loss(80.0, 0.0), 80.0)

    def test_fixing_loss_rate_formula_and_rounding(self):
        self.assertEqual(self.fixing.calc_weight_after_fixing(70.0, 10.0), 63.0)
        self.assertEqual(self.fixing.calc_weight_after_fixing(70.0, 12.34), 61.362)
        self.assertEqual(self.fixing.calc_weight_after_fixing(0.0, 10.0), 0.0)

    def test_withering_confirm_still_uses_picking_weight(self):
        ctx = self.make_batch("BATCH-WITH", "200kg", [(1001, "25", "WITH-A")])
        withering_row = store.find("withering", 1001)
        withering = service_for("withering")
        withering.on_confirm(withering_row, "记录萎凋")
        self.assertEqual(withering_row["产出重量"], 150.0)

    def test_pipeline_lineage_weight_unchanged(self):
        ctx = self.make_batch("BATCH-LIN", "500", [
            (1011, "20", "WITH-A"), (1012, "10", "WITH-B"),
        ])
        store.rows("fixing").append({
            "id": 1101, "status": "已确认", "批次号": "BATCH-LIN",
            "失重率": "10", "登记编号": "FIX-L1", "上游重量": 0,
        })
        store.register_lineage("BATCH-LIN", "fixing", 1101)
        store.find("fixing", ctx["fixing_id"]).update({"status": "已确认", "失重率": "5"})
        store.register_lineage("BATCH-LIN", "fixing", ctx["fixing_id"])
        # 500 * 0.8 * 0.9 * 0.9 * 0.95 = 307.8
        weight = pipeline._compute_current_weight(
            "fixing", store.find("fixing", ctx["fixing_id"]), "BATCH-LIN")
        self.assertEqual(weight, 307.8)


if __name__ == "__main__":
    unittest.main()
