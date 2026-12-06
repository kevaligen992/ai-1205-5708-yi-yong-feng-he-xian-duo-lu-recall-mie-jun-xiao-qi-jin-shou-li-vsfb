"""Public service facade for suture recall auditing and safe IR metric evaluation."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from surgical_suture_recall.core import SterileSQLiteStore
from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.suture_ips_calibrator.contracts import CalibrationResult
from surgical_suture_recall.suture_recall_audit.contracts import (
    BatchEvalSummary,
    ProcurementAuditRecord,
    QueryEvalCase,
    QueryEvalMetrics,
    RequisitionAuditRecord,
)
from surgical_suture_recall.suture_recall_audit.recall_ledger import (
    RecallAuditLedger,
    compute_safe_query_metrics,
    summarize_eval_cases,
)


class SutureRecallAuditService:
    """Evaluates retrieval quality safely and persists procurement/ban audit manifests."""

    def __init__(self, db_store: SterileSQLiteStore, receipt_dir: Path | None = None) -> None:
        self._ledger = RecallAuditLedger(db_store=db_store, receipt_dir=receipt_dir)

    def evaluate_ranking(
        self,
        query_id: str,
        ranked_skus: tuple[str, ...] | list[str],
        relevant_skus: tuple[str, ...] | list[str],
        banned_skus: tuple[str, ...] | list[str] = (),
        k: int = 5,
    ) -> QueryEvalMetrics:
        """Compute NDCG@k, Recall@k, MRR, and ban leakage for a single query."""
        case = QueryEvalCase(
            query_id=query_id,
            ranked_skus=tuple(ranked_skus),
            relevant_skus=tuple(relevant_skus),
            banned_skus=tuple(banned_skus),
            k=k,
        )
        return compute_safe_query_metrics(case)

    def evaluate_batch(self, cases: list[QueryEvalCase]) -> BatchEvalSummary:
        """Evaluate a batch of queries with explicit empty-relevant-set separation."""
        return summarize_eval_cases(cases)

    def record_procurement_run(
        self,
        query_id: str,
        department: str,
        calibration: CalibrationResult,
        ban_decisions: dict[str, BanDecision],
    ) -> ProcurementAuditRecord:
        """Record dual procurement/ban manifests into SQLite WAL audit ledger."""
        eligible_list, banned_manifest = self._ledger.build_manifests(
            calibration=calibration,
            ban_decisions=ban_decisions,
        )
        diag_dict: dict[str, object] = {
            "cache_status": calibration.diagnostics.cache_status,
            "logsumexp_value": calibration.diagnostics.logsumexp_value,
            "entropy": calibration.diagnostics.entropy,
            "eligible_count": calibration.diagnostics.eligible_count,
            "banned_excluded_count": calibration.diagnostics.banned_excluded_count,
            "tail_items_promoted": calibration.diagnostics.tail_items_promoted,
        }
        payload = {
            "query_id": query_id,
            "department": department,
            "eligible_procurement_list": list(eligible_list),
            "banned_lot_manifest": list(banned_manifest),
            "diagnostics": diag_dict,
        }
        entry_id = self._ledger.append_ledger_entry(
            event_kind="PROCUREMENT_RECOMMENDATION",
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            payload=payload,
        )
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return ProcurementAuditRecord(
            entry_id=entry_id,
            query_id=query_id,
            department=department,
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            eligible_procurement_list=eligible_list,
            banned_lot_manifest=banned_manifest,
            created_at=now_iso,
            diagnostics=diag_dict,
        )

    def record_policy_propagation(
        self,
        policy_id: str,
        policy_version: int,
        policy_hash: str,
        invalidated_modules: dict[str, int],
        overlap_count: int,
    ) -> str:
        """Implement AuditSinkProtocol to log policy-triggered cache invalidation across modules."""
        payload = {
            "policy_id": policy_id,
            "invalidated_modules": invalidated_modules,
            "overlap_count": overlap_count,
        }
        return self._ledger.append_ledger_entry(
            event_kind="POLICY_CACHE_PROPAGATION",
            policy_version=policy_version,
            policy_hash=policy_hash,
            payload=payload,
        )

    def record_policy_switch_rejected(
        self,
        policy_id: str,
        expected_version: int,
        actual_active_version: int,
        actual_active_hash: str,
        error_code: str,
        error_message: str,
    ) -> str:
        """Log a failed strategy switch; the ledger row reconciles to the retained version."""
        payload = {
            "policy_id": policy_id,
            "expected_version": expected_version,
            "actual_active_version": actual_active_version,
            "retained_version": actual_active_version,
            "error_code": error_code,
            "error_message": error_message,
        }
        return self._ledger.append_ledger_entry(
            event_kind="POLICY_SWITCH_REJECTED",
            policy_version=actual_active_version,
            policy_hash=actual_active_hash,
            payload=payload,
        )

    def record_requisition_run(
        self,
        *,
        requisition_id: str,
        department: str,
        purpose: str,
        strategy: str,
        ban_scope: str,
        policy_id: str,
        calibration: CalibrationResult,
        ban_decisions: dict[str, BanDecision],
        audit_section: dict[str, Any] | None = None,
        audit_progress: dict[str, Any] | None = None,
    ) -> RequisitionAuditRecord:
        """Record a requisition （请领） dual manifest with purpose/strategy/scope into the ledger."""
        eligible_list, banned_manifest = self._ledger.build_manifests(
            calibration=calibration,
            ban_decisions=ban_decisions,
        )
        diag_dict: dict[str, object] = {
            "cache_status": calibration.diagnostics.cache_status,
            "logsumexp_value": calibration.diagnostics.logsumexp_value,
            "entropy": calibration.diagnostics.entropy,
            "eligible_count": calibration.diagnostics.eligible_count,
            "banned_excluded_count": calibration.diagnostics.banned_excluded_count,
            "tail_items_promoted": calibration.diagnostics.tail_items_promoted,
        }
        payload = {
            "requisition_id": requisition_id,
            "department": department,
            "purpose": purpose,
            "strategy": strategy,
            "ban_scope": ban_scope,
            "policy_id": policy_id,
            "eligible_procurement_list": list(eligible_list),
            "banned_lot_manifest": list(banned_manifest),
            "audit_section": audit_section,
            "audit_progress": audit_progress,
            "diagnostics": diag_dict,
        }
        entry_id = self._ledger.append_ledger_entry(
            event_kind="REQUISITION",
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            payload=payload,
        )
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return RequisitionAuditRecord(
            entry_id=entry_id,
            requisition_id=requisition_id,
            department=department,
            purpose=purpose,
            strategy=strategy,
            ban_scope=ban_scope,
            policy_id=policy_id,
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            eligible_procurement_list=eligible_list,
            banned_lot_manifest=banned_manifest,
            created_at=now_iso,
            diagnostics=diag_dict,
        )

    def record_audit_verification(
        self,
        policy_id: str,
        policy_version: int,
        policy_hash: str,
        lots: list[str] | tuple[str, ...],
        verifier: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Register lot-level regulator-audit checkpoints and log them to the ledger."""
        newly_added, total_verified = self._ledger.insert_verification_lots(
            policy_id=policy_id,
            policy_version=policy_version,
            lots=lots,
            verifier=verifier,
            note=note,
        )
        entry_id = self._ledger.append_ledger_entry(
            event_kind="AUDIT_VERIFICATION_CHECKPOINT",
            policy_version=policy_version,
            policy_hash=policy_hash,
            payload={
                "policy_id": policy_id,
                "lots": sorted({str(lot) for lot in lots}),
                "verifier": verifier,
                "note": note,
                "newly_verified": newly_added,
                "verified_lot_count": total_verified,
            },
        )
        return {
            "entry_id": entry_id,
            "policy_id": policy_id,
            "policy_version": policy_version,
            "newly_verified": newly_added,
            "verified_lot_count": total_verified,
        }

    def fetch_verified_lots(self, policy_id: str, policy_version: int) -> tuple[str, ...]:
        """Return lot numbers verified under one policy version."""
        return self._ledger.fetch_verified_lots(policy_id, policy_version)

    def fetch_entries_by_kind(self, event_kind: str, limit: int = 500) -> list[dict[str, Any]]:
        """Query audit ledger entries of one event kind for reconciliation."""
        return self._ledger.fetch_entries_by_kind(event_kind=event_kind, limit=limit)

    def export_receipt(self, filename: str, payload: dict[str, Any]) -> str:
        """Atomically export a JSON audit receipt to writable state directory."""
        return self._ledger.export_run_receipt(filename, payload)

    def list_audit_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Query recent audit ledger records."""
        return self._ledger.fetch_recent_entries(limit=limit)
