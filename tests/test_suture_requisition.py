"""End-to-end tests for M8 requisition entry, dual strategies, and ledger reconciliation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from surgical_suture_recall.core import ReasonCode, StaleVersionError, SutureRecallError
from surgical_suture_recall.pipeline import SutureProcurementPipeline
from surgical_suture_recall.server import create_app

QUERY_FASCIA = "腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持"
QUERY_PROLENE = "4-0 普理灵 不可吸收 3/8弧 圆针 13mm"
EXPIRED_LOT = "ETO-202410-E01"
BI_RECALLED_LOT = "ETO-202609-B14"
RESIDUAL_LOT = "ETO-202610-R02"
SEAL_BREACH_LOT = "ETO-202609-H09"
AUX_ONLY_LOT = "ETO-202608-M12"


class TestSutureRequisition(unittest.TestCase):
    """Purpose/progress-driven ban scope, dual strategies, and version reconciliation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.pipeline = SutureProcurementPipeline(db_path=self.tmp_dir / "req.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _banned_lots(self, res: dict) -> dict[str, str]:
        return {item["lot_no"]: item["primary_reason_code"] for item in res["banned_lot_manifest"]}

    def test_requisition_entry_emits_dual_manifests_and_ledger(self) -> None:
        """请领入口同时输出可采单与禁售单，并落 REQUISITION 台账。"""
        res = self.pipeline.requisition(query_text=QUERY_FASCIA, department="GENERAL_SURGERY")
        self.assertEqual(res["ban_scope"], "FULL_CATALOG")
        self.assertGreater(len(res["eligible_procurement_list"]), 0)
        self.assertGreater(len(res["banned_lot_manifest"]), 0)
        banned_lots = self._banned_lots(res)
        self.assertEqual(banned_lots.get(BI_RECALLED_LOT), ReasonCode.BI_FAILURE_RECALL.value)
        eligible_skus = {item["sku_id"] for item in res["eligible_procurement_list"]}
        self.assertNotIn("SUT-PGLA-20-12T26-B", eligible_skus)

        entries = self.pipeline.audit.fetch_entries_by_kind("REQUISITION")
        self.assertEqual(len(entries), 1)
        payload = entries[0]["payload"]
        self.assertEqual(payload["requisition_id"], res["requisition_id"])
        self.assertEqual(payload["purpose"], "DEPARTMENT_RESTOCK")
        self.assertEqual(payload["strategy"], "primary")
        self.assertEqual(payload["policy_id"], "CSSD-ETO-POLICY-2026")
        self.assertEqual(entries[0]["policy_version"], res["policy"]["version"])

    def test_surgery_prep_defers_full_catalog_check(self) -> None:
        """手术备线只核召回候选，不等全院目录逐批核对。"""
        prep = self.pipeline.requisition(
            query_text=QUERY_PROLENE,
            purpose="SURGERY_PREP",
            recall_depth=4,
        )
        self.assertEqual(prep["ban_scope"], "CANDIDATE_ONLY")
        self.assertTrue(prep["full_catalog_deferred"])
        self.assertLess(prep["diagnostics"]["gate_evaluated_lots"], 24)

        restock = self.pipeline.requisition(
            query_text=QUERY_PROLENE,
            purpose="DEPARTMENT_RESTOCK",
            recall_depth=4,
        )
        self.assertEqual(restock["diagnostics"]["gate_evaluated_lots"], 24)
        # 过期批号不在手术备线候选范围内，但常规请领全目录核验必须覆盖
        prep_lots = self._banned_lots(prep)
        restock_lots = self._banned_lots(restock)
        self.assertNotIn(EXPIRED_LOT, prep_lots)
        self.assertEqual(restock_lots.get(EXPIRED_LOT), ReasonCode.LOT_EXPIRED_BOUNDARY.value)
        self.assertTrue(set(prep_lots).issubset(set(restock_lots)))

    def test_regulator_audit_finds_rule_banned_not_recalled(self) -> None:
        """药监备查拆分本次召回与同版规则封禁批号。"""
        res = self.pipeline.requisition(
            query_text=QUERY_FASCIA,
            purpose="REGULATOR_AUDIT",
        )
        self.assertEqual(res["ban_scope"], "FULL_CATALOG_AUDIT")
        audit = res["audit"]
        self.assertIsNotNone(audit)

        recalled_lots = {item["lot_no"] for item in audit["recalled_lots"]}
        self.assertEqual(recalled_lots, {BI_RECALLED_LOT})

        rule_banned = {item["lot_no"]: item for item in audit["rule_banned_not_recalled_lots"]}
        self.assertIn(RESIDUAL_LOT, rule_banned)
        self.assertIn(SEAL_BREACH_LOT, rule_banned)
        self.assertIn(EXPIRED_LOT, rule_banned)
        self.assertNotIn(BI_RECALLED_LOT, rule_banned)
        self.assertEqual(rule_banned[RESIDUAL_LOT]["primary_reason_code"], ReasonCode.ETO_RESIDUAL_OVERLIMIT.value)

        # 备查未开始：仅本次召回计入已核实禁售范围
        self.assertEqual(audit["progress"]["status"], "PENDING")
        self.assertEqual(audit["certified_ban_lot_count"], 1)
        self.assertIn(EXPIRED_LOT, audit["pending_verification_lots"])

    def test_audit_progress_gates_certified_scope(self) -> None:
        """备查进度推进后，同版规则封禁批号逐步纳入已核实禁售范围。"""
        first = self.pipeline.record_audit_verification(
            lots=[RESIDUAL_LOT, SEAL_BREACH_LOT], verifier="CSSD-张"
        )
        self.assertEqual(first["newly_verified"], 2)
        self.assertEqual(first["progress"]["status"], "IN_PROGRESS")

        res = self.pipeline.requisition(query_text=QUERY_FASCIA, purpose="REGULATOR_AUDIT")
        audit = res["audit"]
        rule_banned = {item["lot_no"]: item for item in audit["rule_banned_not_recalled_lots"]}
        self.assertTrue(rule_banned[RESIDUAL_LOT]["verified"])
        self.assertTrue(rule_banned[SEAL_BREACH_LOT]["verified"])
        self.assertFalse(rule_banned[EXPIRED_LOT]["verified"])
        self.assertEqual(audit["certified_ban_lot_count"], 3)

        # 幂等登记 + 全量核对后进度完成
        again = self.pipeline.record_audit_verification(lots=[RESIDUAL_LOT], verifier="CSSD-张")
        self.assertEqual(again["newly_verified"], 0)
        all_lots = {rec.lot_no for rec in self.pipeline.records}
        done = self.pipeline.record_audit_verification(lots=sorted(all_lots), verifier="CSSD-李")
        self.assertEqual(done["progress"]["status"], "COMPLETED")
        self.assertEqual(done["progress"]["ratio"], 1.0)

    def test_dual_strategies_usable_simultaneously(self) -> None:
        """主策略与辅助策略可同时用于请领，禁售范围各自独立。"""
        query = "4-0 单乔 3/8弧 反角针 19mm 可吸收"
        primary_res = self.pipeline.requisition(query_text=query, strategy="primary")
        aux_res = self.pipeline.requisition(query_text=query, strategy="auxiliary")

        self.assertEqual(primary_res["policy"]["policy_id"], "CSSD-ETO-POLICY-2026")
        self.assertEqual(aux_res["policy"]["policy_id"], "CSSD-ETO-POLICY-AUX-2026")

        primary_lots = self._banned_lots(primary_res)
        aux_lots = self._banned_lots(aux_res)
        # 辅助策略额外封禁主策略未列入的批号 ETO-202608-M12
        self.assertNotIn(AUX_ONLY_LOT, primary_lots)
        self.assertEqual(aux_lots.get(AUX_ONLY_LOT), ReasonCode.PACKAGING_BREACH_HOLD.value)
        # 两策略都封禁本次召回批号
        self.assertIn(BI_RECALLED_LOT, primary_lots)
        self.assertIn(BI_RECALLED_LOT, aux_lots)

    def test_auxiliary_publish_keeps_primary_results_reusable(self) -> None:
        """辅助策略发布后，主策略已算好的推荐结果仍可复用。"""
        warm1 = self.pipeline.requisition(query_text=QUERY_FASCIA)
        self.assertEqual(warm1["diagnostics"]["ips_cache_status"], ReasonCode.CACHE_MISS.value)
        warm2 = self.pipeline.requisition(query_text=QUERY_FASCIA)
        self.assertEqual(warm2["diagnostics"]["ips_cache_status"], ReasonCode.CACHE_HIT.value)
        self.assertEqual(warm2["diagnostics"]["bm25_cache_status"], ReasonCode.CACHE_HIT.value)

        aux_v2 = dict(self.pipeline._policy_events["auxiliary_policy"])
        aux_v2["expected_version"] = 1
        aux_v2["max_eto_residual_ppm"] = 4.5
        pub = self.pipeline.publish_policy_payload(aux_v2)
        self.assertEqual(pub.snapshot.policy_id, "CSSD-ETO-POLICY-AUX-2026")
        self.assertEqual(pub.snapshot.version, 2)

        after = self.pipeline.requisition(query_text=QUERY_FASCIA)
        self.assertEqual(after["diagnostics"]["ips_cache_status"], ReasonCode.CACHE_HIT.value)
        self.assertEqual(after["diagnostics"]["bm25_cache_status"], ReasonCode.CACHE_HIT.value)
        self.assertEqual(after["policy"]["version"], 1)
        self.assertEqual(
            [item["sku_id"] for item in after["eligible_procurement_list"]],
            [item["sku_id"] for item in warm2["eligible_procurement_list"]],
        )

    def test_stale_requisition_completion_does_not_invalidate_new_version(self) -> None:
        """并发切版时，旧请领单完成后不得使新版结果失效。"""
        snap_v1 = self.pipeline.active_policy
        self.assertEqual(snap_v1.version, 1)

        v2_payload = dict(self.pipeline._policy_events["policy_update_v2"])
        v2_payload["expected_version"] = snap_v1.version
        self.pipeline.publish_policy_payload(v2_payload)
        self.assertEqual(self.pipeline.active_policy.version, 2)

        v2_first = self.pipeline.requisition(query_text=QUERY_FASCIA)
        self.assertEqual(v2_first["diagnostics"]["ips_cache_status"], ReasonCode.CACHE_MISS.value)

        # 旧版请领单迟到的完成：仍按 v1 快照评估闸门与融合
        old_gate = self.pipeline.sterile_gate.evaluate_candidates(
            records=self.pipeline.records,
            policy=snap_v1,
            check_timestamp="2026-10-15T08:00:00Z",
            department="GENERAL_SURGERY",
        )
        self.assertEqual(old_gate.policy_version, 1)
        parsed = self.pipeline.lexer.parse_query(QUERY_FASCIA)
        q_fields = self.pipeline.lexer.extract_query_fields(parsed)
        _ = self.pipeline.bm25.recall(
            parsed_query=parsed,
            query_fields=q_fields,
            top_k=16,
            policy_version=snap_v1.version,
            policy_hash=snap_v1.policy_hash,
            policy_id=snap_v1.policy_id,
        )

        # 新版结果必须仍然有效（缓存命中而非重算）
        v2_second = self.pipeline.requisition(query_text=QUERY_FASCIA)
        self.assertEqual(v2_second["policy"]["version"], 2)
        self.assertEqual(v2_second["diagnostics"]["ips_cache_status"], ReasonCode.CACHE_HIT.value)
        self.assertEqual(v2_second["diagnostics"]["bm25_cache_status"], ReasonCode.CACHE_HIT.value)
        self.assertEqual(
            [item["sku_id"] for item in v2_second["eligible_procurement_list"]],
            [item["sku_id"] for item in v2_first["eligible_procurement_list"]],
        )

    def test_failed_switch_retains_previous_version_and_ledger_reconciles(self) -> None:
        """策略切换失败后保留上一版，台账对账到实际生效版次。"""
        v2_payload = dict(self.pipeline._policy_events["policy_update_v2"])
        v2_payload["expected_version"] = self.pipeline.active_policy.version
        pub = self.pipeline.publish_policy_payload(v2_payload)
        self.assertEqual(pub.snapshot.version, 2)

        stale_payload = dict(self.pipeline._policy_events["stale_version_submission"])
        stale_payload["expected_version"] = 1
        with self.assertRaises(StaleVersionError) as ctx:
            self.pipeline.publish_policy_payload(stale_payload)
        self.assertIn("rejection_audit_entry_id", ctx.exception.details)

        # 上一版保留
        active = self.pipeline.active_policy
        self.assertEqual(active.version, 2)
        self.assertEqual(active.max_eto_residual_ppm, 5.0)

        # 拒绝记录记到实际生效版次 v2
        rejections = self.pipeline.audit.fetch_entries_by_kind("POLICY_SWITCH_REJECTED")
        self.assertEqual(len(rejections), 1)
        self.assertEqual(rejections[0]["policy_version"], 2)
        self.assertEqual(rejections[0]["payload"]["retained_version"], 2)
        self.assertEqual(rejections[0]["payload"]["expected_version"], 1)

        # 台账对账：传播版次、请领版次与实际生效版次一致
        _ = self.pipeline.requisition(query_text=QUERY_FASCIA)
        report = self.pipeline.reconcile_ledger()
        self.assertTrue(report["consistent"], msg=report["discrepancies"])
        self.assertEqual(report["actual_active_version"], 2)
        self.assertEqual(report["ledger"]["propagation_versions"], [1, 2])
        self.assertEqual(report["ledger"]["requisition_versions"], [2])
        self.assertEqual(len(report["ledger"]["rejected_attempts"]), 1)
        self.assertEqual([h["version"] for h in report["version_history"]], [1, 2])

    def test_unknown_strategy_and_purpose_rejected(self) -> None:
        with self.assertRaises(SutureRecallError) as ctx_strategy:
            self.pipeline.requisition(query_text=QUERY_FASCIA, strategy="tertiary")
        self.assertEqual(ctx_strategy.exception.code, "UNKNOWN_STRATEGY")

        with self.assertRaises(SutureRecallError) as ctx_purpose:
            self.pipeline.requisition(query_text=QUERY_FASCIA, purpose="WARD_ROUND")
        self.assertEqual(ctx_purpose.exception.code, "UNKNOWN_REQUISITION_PURPOSE")

    def test_http_requisition_progress_verify_reconcile_routes(self) -> None:
        app = create_app(db_path=self.tmp_dir / "http_req.sqlite3")

        st, res = app.dispatch(
            "POST",
            "/api/v1/suture/requisition",
            {"query": QUERY_FASCIA, "purpose": "REGULATOR_AUDIT", "strategy": "primary"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(res["ban_scope"], "FULL_CATALOG_AUDIT")
        self.assertIsNotNone(res["audit"])

        st, progress = app.dispatch("GET", "/api/v1/suture/audit/progress?strategy=primary")
        self.assertEqual(st, 200)
        self.assertEqual(progress["status"], "PENDING")
        self.assertEqual(progress["total_lot_count"], 24)

        st, verify = app.dispatch(
            "POST",
            "/api/v1/suture/audit/verify",
            {"lots": [RESIDUAL_LOT, EXPIRED_LOT], "verifier": "CSSD-王", "strategy": "primary"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(verify["newly_verified"], 2)
        self.assertEqual(verify["progress"]["status"], "IN_PROGRESS")

        st, report = app.dispatch("GET", "/api/v1/suture/audit/reconcile?strategy=primary")
        self.assertEqual(st, 200)
        self.assertTrue(report["consistent"], msg=report["discrepancies"])
        self.assertEqual(report["actual_active_version"], 1)

        st, aux_report = app.dispatch("GET", "/api/v1/suture/audit/reconcile?strategy=auxiliary")
        self.assertEqual(st, 200)
        self.assertEqual(aux_report["policy_id"], "CSSD-ETO-POLICY-AUX-2026")
        self.assertTrue(aux_report["consistent"], msg=aux_report["discrepancies"])

        st, err = app.dispatch(
            "POST",
            "/api/v1/suture/requisition",
            {"query": QUERY_FASCIA, "strategy": "tertiary"},
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "UNKNOWN_STRATEGY")


if __name__ == "__main__":
    unittest.main()
