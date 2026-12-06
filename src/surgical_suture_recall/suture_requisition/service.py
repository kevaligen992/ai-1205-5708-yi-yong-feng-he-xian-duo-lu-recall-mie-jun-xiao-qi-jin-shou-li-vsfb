"""Public service facade for requisition purpose-driven ban scope resolution."""

from __future__ import annotations

from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.suture_requisition.contracts import (
    AuditBanPartition,
    AuditProgressSnapshot,
    BanScopeDecision,
)
from surgical_suture_recall.suture_requisition.scope_resolver import (
    compute_audit_progress,
    partition_audit_bans,
    resolve_ban_scope,
)


class SutureRequisitionService:
    """Decides sterile ban scope from requisition purpose and regulator-audit progress."""

    def compute_progress(
        self,
        policy_id: str,
        policy_version: int,
        verified_lots: tuple[str, ...] | list[str],
        catalog_lots: tuple[str, ...] | list[str],
    ) -> AuditProgressSnapshot:
        """Compute regulator-audit lot verification progress for one policy version."""
        return compute_audit_progress(
            policy_id=policy_id,
            policy_version=policy_version,
            verified_lots=verified_lots,
            catalog_lots=catalog_lots,
        )

    def resolve_scope(self, purpose: str, progress: AuditProgressSnapshot) -> BanScopeDecision:
        """Resolve the sterile-gate ban scope for one requisition."""
        return resolve_ban_scope(purpose=purpose, progress=progress)

    def build_audit_partition(
        self,
        ban_decisions: dict[str, BanDecision],
        progress: AuditProgressSnapshot,
        verified_lots: tuple[str, ...] | list[str],
    ) -> AuditBanPartition:
        """Split banned lots into this-recall vs same-version-rule bans for the audit."""
        return partition_audit_bans(
            ban_decisions=ban_decisions,
            progress=progress,
            verified_lots=verified_lots,
        )
