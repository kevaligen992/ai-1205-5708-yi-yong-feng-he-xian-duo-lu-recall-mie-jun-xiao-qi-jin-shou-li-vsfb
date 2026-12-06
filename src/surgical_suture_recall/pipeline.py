"""End-to-end orchestrator connecting all 7 independent suture recall and EtO gate modules."""

from __future__ import annotations

import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from surgical_suture_recall.core import (
    StaleVersionError,
    SterileSQLiteStore,
    SutureRecallError,
    load_json_file,
    resolve_writable_dir,
)
from surgical_suture_recall.eto_sterile_ban_gate import EtOSterileBanService
from surgical_suture_recall.needle_bm25_recall import BM25Config, NeedleBM25Service
from surgical_suture_recall.sterile_policy_store import (
    PolicyPublishRequest,
    PolicyPublishResult,
    SterilePolicyService,
    SterilePolicySnapshot,
)
from surgical_suture_recall.suture_ips_calibrator import (
    IPSConfig,
    SutureIPSCalibratorService,
)
from surgical_suture_recall.suture_recall_audit import (
    QueryEvalCase,
    SutureRecallAuditService,
)
from surgical_suture_recall.suture_requisition import (
    AuditProgressSnapshot,
    SutureRequisitionService,
)
from surgical_suture_recall.suture_spec_lexer import (
    SutureSpecLexerService,
    SutureSpecRecord,
)
from surgical_suture_recall.tissue_vector_recall import (
    TissueVectorConfig,
    TissueVectorService,
)


def default_project_root() -> Path:
    """Locate repository root cleanly across source checkout and container layouts."""
    return Path(__file__).resolve().parents[2]


class SutureProcurementPipeline:
    """Coordinates lexing, sparse/dense recall, EtO ban gate, IPS fusion, policy WAL, and audit."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_path: str | Path | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        resolved_cfg = Path(
            config_path or os.environ.get("SUTURE_CONFIG_PATH") or (root / "configs/sterile_policy.json")
        )
        self._raw_config: dict[str, Any] = load_json_file(resolved_cfg) if resolved_cfg.is_file() else {}
        self._data_dir = Path(
            data_dir or os.environ.get("SUTURE_DATA_DIR") or (root / "sample_data")
        )
        state_dir = resolve_writable_dir(Path(db_path).parent if db_path else None)
        self._db_store = SterileSQLiteStore(db_path or (state_dir / "sterile_recall.sqlite3"))

        bm25_raw = self._raw_config.get("bm25", {})
        bm25_cfg = BM25Config(
            k1=float(bm25_raw.get("k1", 1.5)),
            b=float(bm25_raw.get("b", 0.72)),
            delta=float(bm25_raw.get("delta", 0.5)),
            cache_capacity=int(bm25_raw.get("cache_capacity", 256)),
            field_weights=dict(bm25_raw.get("field_weights", BM25Config().field_weights)),
        )
        tv_raw = self._raw_config.get("tissue_vector", {})
        tv_cfg = TissueVectorConfig(
            temperature=float(tv_raw.get("temperature", 0.35)),
            cosine_weight=float(tv_raw.get("cosine_weight", 0.58)),
            half_life_weight=float(tv_raw.get("half_life_weight", 0.42)),
            absorbability_mismatch_penalty=float(tv_raw.get("absorbability_mismatch_penalty", 0.65)),
        )
        ips_raw = self._raw_config.get("ips_calibration", {})
        ips_cfg = IPSConfig(
            propensity_alpha=float(ips_raw.get("propensity_alpha", 0.55)),
            propensity_min=float(ips_raw.get("propensity_min", 0.18)),
            max_ips_weight=float(ips_raw.get("max_ips_weight", 5.5)),
            rrf_k=int(ips_raw.get("rrf_k", 30)),
            zscore_weight=float(ips_raw.get("zscore_weight", 0.55)),
            rrf_weight=float(ips_raw.get("rrf_weight", 0.45)),
            bm25_channel_weight=float(ips_raw.get("bm25_channel_weight", 0.52)),
            dense_channel_weight=float(ips_raw.get("dense_channel_weight", 0.48)),
            softmax_temperature=float(ips_raw.get("softmax_temperature", 0.85)),
            ips_boost_strength=float(ips_raw.get("ips_boost_strength", 0.25)),
        )

        self.lexer = SutureSpecLexerService()
        self.bm25 = NeedleBM25Service(config=bm25_cfg)
        self.tissue_vec = TissueVectorService(config=tv_cfg)
        self.sterile_gate = EtOSterileBanService()
        self.ips_calibrator = SutureIPSCalibratorService(config=ips_cfg)
        self.policy_store = SterilePolicyService(db_store=self._db_store, snapshot_dir=state_dir)
        self.audit = SutureRecallAuditService(db_store=self._db_store, receipt_dir=state_dir)
        self.requisition_svc = SutureRequisitionService()

        # Wire cross-module propagation: policy publish invalidates M4/M5/M2 and logs to M7
        self.policy_store.register_cache_target("eto_sterile_ban_gate", self.sterile_gate)
        self.policy_store.register_cache_target("suture_ips_calibrator", self.ips_calibrator)
        self.policy_store.register_cache_target("needle_bm25_recall", self.bm25)
        self.policy_store.set_audit_sink(self.audit)

        strat_raw = self._raw_config.get("strategies", {})
        self._strategies: dict[str, str] = {
            "primary": str(strat_raw.get("primary", "CSSD-ETO-POLICY-2026")),
            "auxiliary": str(strat_raw.get("auxiliary", "CSSD-ETO-POLICY-AUX-2026")),
        }

        self._records: list[SutureSpecRecord] = []
        self._records_by_sku: dict[str, SutureSpecRecord] = {}
        self._reference_ts: str = "2026-10-15T08:00:00Z"
        self._policy_events: dict[str, Any] = {}
        self.bootstrap_sample_workspace()

    def bootstrap_sample_workspace(self) -> None:
        """Load catalog, baseline EtO policy, and build sparse + dense indices."""
        catalog_path = self._data_dir / "suture_catalog.json"
        events_path = self._data_dir / "eto_policy_events.json"

        if events_path.is_file():
            self._policy_events = load_json_file(events_path)
            if "initial_policy" in self._policy_events:
                self.policy_store.ensure_baseline_policy(self._policy_events["initial_policy"])
            if "auxiliary_policy" in self._policy_events:
                self.policy_store.ensure_baseline_policy(self._policy_events["auxiliary_policy"])

        policy = self.active_policy
        if catalog_path.is_file():
            raw_cat = load_json_file(catalog_path)
            self._reference_ts = str(raw_cat.get("reference_timestamp", self._reference_ts))
            self.load_catalog(raw_cat.get("items", []), policy=policy)

    @property
    def active_policy(self) -> SterilePolicySnapshot:
        """Return active SterilePolicySnapshot, bootstrapping minimal fallback if empty."""
        snap = self.policy_store.get_active_snapshot()
        if snap is not None:
            return snap
        return self.policy_store.ensure_baseline_policy(
            {
                "policy_id": "CSSD-ETO-POLICY-2026",
                "expected_version": 0,
                "max_eto_residual_ppm": 10.0,
                "default_shelf_life_days": 730,
                "rules": [],
            }
        )

    def load_catalog(
        self,
        raw_items: list[dict[str, Any]],
        policy: SterilePolicySnapshot | None = None,
    ) -> int:
        """Normalize catalog records and rebuild BM25+ and dense tissue vector indices."""
        snap = policy or self.active_policy
        self._records = self.lexer.normalize_catalog(raw_items)
        self._records_by_sku = {r.sku_id: r for r in self._records}
        field_map = {r.sku_id: r.sparse_fields for r in self._records}
        self.bm25.build_index(
            records=self._records,
            record_fields=field_map,
            policy_version=snap.version,
            policy_hash=snap.policy_hash,
            policy_id=snap.policy_id,
        )
        self.tissue_vec.index_catalog(self._records)
        return len(self._records)

    @property
    def records(self) -> list[SutureSpecRecord]:
        """Expose normalized catalog records."""
        return list(self._records)

    @property
    def records_by_sku(self) -> dict[str, SutureSpecRecord]:
        """Expose SKU lookup map."""
        return dict(self._records_by_sku)

    def recommend(
        self,
        query_text: str,
        department: str = "GENERAL_SURGERY",
        check_timestamp: str | None = None,
        top_k: int = 5,
        recall_depth: int = 16,
        query_id: str = "Q-ADHOC",
    ) -> dict[str, Any]:
        """Execute full 7-module procurement recommendation and EtO ban linkage."""
        policy = self.active_policy
        ts = check_timestamp or self._reference_ts
        parsed = self.lexer.parse_query(query_text)
        q_fields = self.lexer.extract_query_fields(parsed)

        bm25_res = self.bm25.recall(
            parsed_query=parsed,
            query_fields=q_fields,
            top_k=recall_depth,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            policy_id=policy.policy_id,
        )
        dense_res = self.tissue_vec.recall(parsed_query=parsed, top_k=recall_depth)
        gate_batch = self.sterile_gate.evaluate_candidates(
            records=self._records,
            policy=policy,
            check_timestamp=ts,
            department=department,
        )
        cal_res = self.ips_calibrator.calibrate_and_fuse(
            query_signature=parsed.canonical_signature,
            records_by_sku=self._records_by_sku,
            bm25_hits=bm25_res.hits,
            dense_hits=dense_res.hits,
            ban_decisions=gate_batch.decisions,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            top_k=top_k,
            policy_id=policy.policy_id,
        )
        audit_rec = self.audit.record_procurement_run(
            query_id=query_id,
            department=department,
            calibration=cal_res,
            ban_decisions=gate_batch.decisions,
        )
        return {
            "query_id": query_id,
            "parsed_query": {
                "normalized_query": parsed.normalized_query,
                "usp_gauge": parsed.usp_gauge,
                "metric_ep": parsed.metric_ep,
                "material_family": parsed.material_family.value if parsed.material_family else None,
                "absorbable_intent": parsed.absorbable_intent,
                "needle_curvature": parsed.needle_curvature,
                "needle_point": parsed.needle_point.value if parsed.needle_point else None,
                "needle_length_mm": parsed.needle_length_mm,
                "target_retention_days": parsed.target_retention_days,
                "warnings": list(parsed.diagnostic.warnings),
            },
            "policy": {
                "policy_id": policy.policy_id,
                "version": policy.version,
                "policy_hash": policy.policy_hash,
            },
            "eligible_procurement_list": list(audit_rec.eligible_procurement_list),
            "banned_lot_manifest": list(audit_rec.banned_lot_manifest),
            "diagnostics": {
                "bm25_cache_status": bm25_res.cache_status,
                "ips_cache_status": cal_res.diagnostics.cache_status,
                "gate_cache_hits": gate_batch.cache_hits,
                "gate_cache_misses": gate_batch.cache_misses,
                "logsumexp_value": cal_res.diagnostics.logsumexp_value,
                "entropy": cal_res.diagnostics.entropy,
                "tail_items_promoted": cal_res.diagnostics.tail_items_promoted,
                "overlap_conflicts": list(gate_batch.overlap_conflicts),
                "audit_entry_id": audit_rec.entry_id,
            },
        }

    def publish_policy_payload(self, payload: dict[str, Any]) -> PolicyPublishResult:
        """Publish a new EtO policy version and propagate invalidation across modules."""
        req = PolicyPublishRequest.from_dict(payload)
        return self.policy_store.publish_policy(req)

    @property
    def strategy_channels(self) -> dict[str, str]:
        """Expose the requisition strategy channel registry (primary/auxiliary)."""
        return dict(self._strategies)

    def resolve_strategy_policy(self, strategy: str | None) -> SterilePolicySnapshot:
        """Resolve a requisition strategy channel to its active policy snapshot."""
        key = (strategy or "primary").strip().lower()
        policy_id = self._strategies.get(key)
        if policy_id is None:
            raise SutureRecallError(
                "UNKNOWN_STRATEGY",
                f"未知请领策略通道: {strategy}",
                {"known_strategies": sorted(self._strategies)},
            )
        snap = self.policy_store.get_active_snapshot(policy_id)
        if snap is None:
            raise SutureRecallError(
                "STRATEGY_NOT_PUBLISHED",
                f"请领策略 {key} 对应策略 {policy_id} 尚未发布，无法用于请领",
                {"strategy": key, "policy_id": policy_id},
            )
        return snap

    def _audit_progress_snapshot(self, policy: SterilePolicySnapshot) -> AuditProgressSnapshot:
        """Assemble regulator-audit progress for the given policy version."""
        verified = self.audit.fetch_verified_lots(policy.policy_id, policy.version)
        catalog_lots = tuple(sorted({r.lot_no for r in self._records}))
        return self.requisition_svc.compute_progress(
            policy_id=policy.policy_id,
            policy_version=policy.version,
            verified_lots=verified,
            catalog_lots=catalog_lots,
        )

    def requisition(
        self,
        query_text: str,
        department: str = "GENERAL_SURGERY",
        check_timestamp: str | None = None,
        top_k: int = 5,
        recall_depth: int = 16,
        requisition_id: str | None = None,
        purpose: str = "DEPARTMENT_RESTOCK",
        strategy: str = "primary",
    ) -> dict[str, Any]:
        """Requisition （请领） entry: purpose/progress-driven ban scope with dual manifests."""
        policy = self.resolve_strategy_policy(strategy)
        strategy_key = (strategy or "primary").strip().lower()
        ts = check_timestamp or self._reference_ts
        req_id = requisition_id or f"REQ-{uuid.uuid4().hex[:12].upper()}"

        try:
            progress = self._audit_progress_snapshot(policy)
            scope_decision = self.requisition_svc.resolve_scope(purpose, progress)
        except ValueError as exc:
            raise SutureRecallError(
                "UNKNOWN_REQUISITION_PURPOSE",
                f"未知请领用途: {purpose}",
                {"known_purposes": ["SURGERY_PREP", "DEPARTMENT_RESTOCK", "REGULATOR_AUDIT"]},
            ) from exc

        parsed = self.lexer.parse_query(query_text)
        q_fields = self.lexer.extract_query_fields(parsed)
        bm25_res = self.bm25.recall(
            parsed_query=parsed,
            query_fields=q_fields,
            top_k=recall_depth,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            policy_id=policy.policy_id,
        )
        dense_res = self.tissue_vec.recall(parsed_query=parsed, top_k=recall_depth)

        if scope_decision.evaluate_full_catalog:
            gate_records = self._records
        else:
            candidate_skus = {h.sku_id for h in bm25_res.hits} | {h.sku_id for h in dense_res.hits}
            gate_records = [r for r in self._records if r.sku_id in candidate_skus]
        gate_batch = self.sterile_gate.evaluate_candidates(
            records=gate_records,
            policy=policy,
            check_timestamp=ts,
            department=department,
        )
        cal_res = self.ips_calibrator.calibrate_and_fuse(
            query_signature=parsed.canonical_signature,
            records_by_sku=self._records_by_sku,
            bm25_hits=bm25_res.hits,
            dense_hits=dense_res.hits,
            ban_decisions=gate_batch.decisions,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            top_k=top_k,
            policy_id=policy.policy_id,
        )

        audit_section: dict[str, Any] | None = None
        if scope_decision.split_audit_manifest:
            verified = self.audit.fetch_verified_lots(policy.policy_id, policy.version)
            partition = self.requisition_svc.build_audit_partition(
                ban_decisions=gate_batch.decisions,
                progress=progress,
                verified_lots=verified,
            )
            audit_section = partition.to_dict()

        req_rec = self.audit.record_requisition_run(
            requisition_id=req_id,
            department=department,
            purpose=scope_decision.purpose,
            strategy=strategy_key,
            ban_scope=scope_decision.ban_scope,
            policy_id=policy.policy_id,
            calibration=cal_res,
            ban_decisions=gate_batch.decisions,
            audit_section=audit_section,
            audit_progress=progress.to_dict(),
        )
        return {
            "requisition_id": req_id,
            "purpose": scope_decision.purpose,
            "strategy": strategy_key,
            "ban_scope": scope_decision.ban_scope,
            "scope_rationale": scope_decision.rationale,
            "full_catalog_deferred": scope_decision.full_catalog_deferred,
            "policy": {
                "policy_id": policy.policy_id,
                "version": policy.version,
                "policy_hash": policy.policy_hash,
            },
            "eligible_procurement_list": list(req_rec.eligible_procurement_list),
            "banned_lot_manifest": list(req_rec.banned_lot_manifest),
            "audit": audit_section,
            "audit_progress": progress.to_dict(),
            "diagnostics": {
                "bm25_cache_status": bm25_res.cache_status,
                "ips_cache_status": cal_res.diagnostics.cache_status,
                "gate_evaluated_lots": len(gate_records),
                "gate_cache_hits": gate_batch.cache_hits,
                "gate_cache_misses": gate_batch.cache_misses,
                "overlap_conflicts": list(gate_batch.overlap_conflicts),
                "audit_entry_id": req_rec.entry_id,
            },
        }

    def audit_progress(self, strategy: str = "primary", policy_id: str | None = None) -> dict[str, Any]:
        """Report regulator-audit verification progress for one strategy or policy."""
        if policy_id is not None:
            snap = self.policy_store.get_active_snapshot(policy_id)
            if snap is None:
                raise SutureRecallError(
                    "STRATEGY_NOT_PUBLISHED",
                    f"策略 {policy_id} 尚未发布",
                    {"policy_id": policy_id},
                )
            policy = snap
        else:
            policy = self.resolve_strategy_policy(strategy)
        return self._audit_progress_snapshot(policy).to_dict()

    def record_audit_verification(
        self,
        lots: list[str] | tuple[str, ...],
        verifier: str = "CSSD",
        note: str = "",
        strategy: str = "primary",
        policy_id: str | None = None,
    ) -> dict[str, Any]:
        """Register lot-level regulator-audit checkpoints under the active policy version."""
        if not lots:
            raise SutureRecallError("EMPTY_VERIFICATION_LOTS", "逐批核对登记至少需要一个批号", {})
        if policy_id is not None:
            snap = self.policy_store.get_active_snapshot(policy_id)
            if snap is None:
                raise SutureRecallError(
                    "STRATEGY_NOT_PUBLISHED",
                    f"策略 {policy_id} 尚未发布",
                    {"policy_id": policy_id},
                )
            policy = snap
        else:
            policy = self.resolve_strategy_policy(strategy)
        result = self.audit.record_audit_verification(
            policy_id=policy.policy_id,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            lots=lots,
            verifier=verifier,
            note=note,
        )
        result["progress"] = self._audit_progress_snapshot(policy).to_dict()
        return result

    def reconcile_ledger(
        self,
        policy_id: str | None = None,
        strategy: str = "primary",
    ) -> dict[str, Any]:
        """Reconcile the audit ledger to the actually-effective policy version （台账对账）."""
        if policy_id is None:
            key = (strategy or "primary").strip().lower()
            policy_id = self._strategies.get(key, self._strategies["primary"])
        active = self.policy_store.get_active_snapshot(policy_id)
        history = self.policy_store.fetch_version_history(policy_id)
        history_versions = {entry.version for entry in history}

        propagations = [
            e for e in self.audit.fetch_entries_by_kind("POLICY_CACHE_PROPAGATION")
            if e["payload"].get("policy_id") == policy_id
        ]
        requisitions = [
            e for e in self.audit.fetch_entries_by_kind("REQUISITION")
            if e["payload"].get("policy_id") == policy_id
        ]
        rejections = [
            e for e in self.audit.fetch_entries_by_kind("POLICY_SWITCH_REJECTED")
            if e["payload"].get("policy_id") == policy_id
        ]

        discrepancies: list[str] = []
        propagation_versions = sorted({e["policy_version"] for e in propagations})
        if active is not None and propagation_versions:
            latest_propagated = propagation_versions[-1]
            if latest_propagated != active.version:
                discrepancies.append(
                    f"台账最新传播版次 v{latest_propagated} 与实际生效版次 v{active.version} 不一致"
                )
        if active is None:
            discrepancies.append(f"策略 {policy_id} 无实际生效版本")
        for entry in requisitions:
            if entry["policy_version"] not in history_versions:
                discrepancies.append(
                    f"请领单 {entry['payload'].get('requisition_id')} 记录版次 "
                    f"v{entry['policy_version']} 不在实际生效版次历史 {sorted(history_versions)}"
                )
        for entry in rejections:
            retained = entry["payload"].get("actual_active_version")
            if retained not in history_versions:
                discrepancies.append(
                    f"拒绝记录 {entry['entry_id']} 指向的保留版次 v{retained} 不在生效版次历史中"
                )

        return {
            "policy_id": policy_id,
            "actual_active_version": active.version if active is not None else None,
            "actual_active_hash": active.policy_hash if active is not None else None,
            "version_history": [entry.to_dict() for entry in history],
            "ledger": {
                "propagation_versions": propagation_versions,
                "requisition_count": len(requisitions),
                "requisition_versions": sorted({e["policy_version"] for e in requisitions}),
                "rejected_attempts": [e["payload"] for e in rejections],
            },
            "consistent": not discrepancies,
            "discrepancies": discrepancies,
        }

    def evaluate_benchmark(self, top_k: int = 5) -> dict[str, Any]:
        """Run all clinical benchmark queries and return safe IR & ban leakage metrics."""
        queries_path = self._data_dir / "clinical_queries.json"
        raw = load_json_file(queries_path)
        cases: list[QueryEvalCase] = []
        per_query_runs: list[dict[str, Any]] = []

        for q in raw.get("queries", []):
            res = self.recommend(
                query_text=q["raw_query"],
                department=q.get("department", "GENERAL_SURGERY"),
                check_timestamp=q.get("check_timestamp", self._reference_ts),
                top_k=top_k,
                query_id=q["query_id"],
            )
            ranked = tuple(item["sku_id"] for item in res["eligible_procurement_list"])
            banned = tuple(item["sku_id"] for item in res["banned_lot_manifest"])
            cases.append(
                QueryEvalCase(
                    query_id=q["query_id"],
                    ranked_skus=ranked,
                    relevant_skus=tuple(q.get("relevant_sku_ids", ())),
                    banned_skus=banned,
                    k=top_k,
                )
            )
            per_query_runs.append(
                {
                    "query_id": q["query_id"],
                    "scenario_tag": q.get("scenario_tag", ""),
                    "top_eligible": list(ranked),
                    "excluded_banned_count": len(banned),
                }
            )

        summary = self.audit.evaluate_batch(cases)
        return {
            "summary": asdict(summary),
            "runs": per_query_runs,
        }

    def run_demo(self) -> dict[str, Any]:
        """Execute standard procurement recommendation + benchmark + policy v2 propagation."""
        eval_before = self.evaluate_benchmark(top_k=5)
        q1_run = self.recommend(
            query_text="腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持",
            department="GENERAL_SURGERY",
            top_k=5,
            query_id="DEMO-Q01",
        )
        # Warm cache hit then publish v2 policy to observe cross-module invalidation
        _ = self.recommend(
            query_text="腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持",
            department="GENERAL_SURGERY",
            top_k=5,
            query_id="DEMO-Q01-WARM",
        )
        v2_payload = dict(self._policy_events.get("policy_update_v2", {}))
        v2_payload["expected_version"] = self.active_policy.version
        pub_res = self.publish_policy_payload(v2_payload)
        q_plastic_after = self.recommend(
            query_text="4-0 PGLA 3/8弧 反角针 16mm 可吸收",
            department="PLASTIC_SURGERY",
            top_k=5,
            query_id="DEMO-PLASTIC-V2",
        )
        receipt_path = self.audit.export_receipt(
            "demo_receipt.json",
            {
                "policy_version": pub_res.snapshot.version,
                "policy_hash": pub_res.snapshot.policy_hash,
                "invalidated_modules": pub_res.invalidated_modules,
                "benchmark_summary": eval_before["summary"],
            },
        )
        return {
            "mode": "demo",
            "catalog_size": len(self._records),
            "demo_query_eligible": q1_run["eligible_procurement_list"],
            "demo_query_banned_count": len(q1_run["banned_lot_manifest"]),
            "policy_v2_propagation": {
                "new_version": pub_res.snapshot.version,
                "policy_hash": pub_res.snapshot.policy_hash,
                "invalidated_modules": pub_res.invalidated_modules,
                "audit_entry_id": pub_res.audit_entry_id,
            },
            "plastic_after_v2_eligible": q_plastic_after["eligible_procurement_list"],
            "benchmark": eval_before["summary"],
            "receipt_file": receipt_path,
        }

    def run_degraded(self) -> dict[str, Any]:
        """Exercise boundary expiry, BI recall, overlap rules, stale lock, empty sets, extreme logits."""
        snap = self.active_policy
        expired_sku = self._records_by_sku["SUT-PGLA-30-12T22-EXPIRED"]
        bi_sku = self._records_by_sku["SUT-PGLA-20-12T26-B"]
        boundary_verdict = self.sterile_gate.evaluate_one(
            expired_sku, snap, check_timestamp="2026-10-15T08:00:00Z", department="GENERAL_SURGERY"
        )
        bi_verdict = self.sterile_gate.evaluate_one(
            bi_sku, snap, check_timestamp="2026-10-15T08:00:00Z", department="GENERAL_SURGERY"
        )

        # Overlapping policy effective windows
        overlap_rules = self._policy_events.get("degraded_overlap_rules", [])
        overlap_req = {
            "policy_id": "CSSD-ETO-DEGRADED-OVL",
            "expected_version": 0,
            "max_eto_residual_ppm": 10.0,
            "default_shelf_life_days": 730,
            "rules": overlap_rules,
        }
        ovl_existing = self.policy_store.get_active_snapshot("CSSD-ETO-DEGRADED-OVL")
        if ovl_existing is not None:
            overlap_req["expected_version"] = ovl_existing.version
        ovl_res = self.publish_policy_payload(overlap_req)

        # Stale optimistic version submission
        stale_error: dict[str, Any] = {}
        try:
            self.publish_policy_payload(
                {
                    "policy_id": "CSSD-ETO-DEGRADED-OVL",
                    "expected_version": max(0, ovl_res.snapshot.version - 1),
                    "max_eto_residual_ppm": 12.0,
                    "default_shelf_life_days": 730,
                    "rules": [],
                }
            )
        except StaleVersionError as exc:
            stale_error = {"code": exc.code, "details": exc.details}

        # Empty relevant set safe NDCG/Recall@k
        empty_eval = self.audit.evaluate_ranking(
            query_id="DEGRADED-EMPTY",
            ranked_skus=["SUT-PGLA-20-12T26-A"],
            relevant_skus=[],
            banned_skus=[],
            k=5,
        )

        # Extreme logits ±500 stability
        extreme_lse = self.ips_calibrator.logsumexp([-500.0, 0.0, 500.0], temperature=1.0)
        _, extreme_probs, extreme_ent = self.ips_calibrator.softmax_with_entropy(
            [-500.0, 0.0, 500.0], temperature=1.0
        )

        return {
            "mode": "degraded",
            "boundary_expiry_guard_23": {
                "sku_id": boundary_verdict.sku_id,
                "is_banned": boundary_verdict.is_banned,
                "reason_code": boundary_verdict.primary_reason_code,
            },
            "bi_recall_guard_19": {
                "sku_id": bi_verdict.sku_id,
                "is_banned": bi_verdict.is_banned,
                "reason_code": bi_verdict.primary_reason_code,
            },
            "overlap_detection_guard_25": {
                "overlap_count": len(ovl_res.snapshot.overlaps),
                "overlaps": [asdict(o) for o in ovl_res.snapshot.overlaps],
            },
            "stale_version_guard_26": stale_error,
            "empty_relevant_guard_43": asdict(empty_eval),
            "extreme_logits_guard_31": {
                "logsumexp": extreme_lse,
                "probs": extreme_probs,
                "entropy": extreme_ent,
            },
        }
