"""Pure ban-scope resolution: requisition purpose x regulator-audit progress."""

from __future__ import annotations

from surgical_suture_recall.core import ReasonCode
from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.suture_requisition.contracts import (
    AuditBanPartition,
    AuditProgressSnapshot,
    AuditProgressStatus,
    BanScope,
    BanScopeDecision,
    RequisitionPurpose,
)


def compute_audit_progress(
    policy_id: str,
    policy_version: int,
    verified_lots: tuple[str, ...] | list[str],
    catalog_lots: tuple[str, ...] | list[str],
) -> AuditProgressSnapshot:
    """Combine verified checkpoints with the catalog into an audit progress snapshot."""
    catalog_set = {str(lot) for lot in catalog_lots}
    verified_set = {str(lot) for lot in verified_lots} & catalog_set
    total = len(catalog_set)
    verified_count = len(verified_set)
    ratio = verified_count / total if total > 0 else 1.0
    if total == 0 or verified_count >= total:
        status = AuditProgressStatus.COMPLETED.value
    elif verified_count > 0:
        status = AuditProgressStatus.IN_PROGRESS.value
    else:
        status = AuditProgressStatus.PENDING.value
    return AuditProgressSnapshot(
        policy_id=policy_id,
        policy_version=policy_version,
        verified_lot_count=verified_count,
        total_lot_count=total,
        ratio=round(ratio, 6),
        status=status,
        pending_lots=tuple(sorted(catalog_set - verified_set)),
    )


def resolve_ban_scope(
    purpose: str,
    progress: AuditProgressSnapshot,
) -> BanScopeDecision:
    """Resolve sterile-gate ban scope from requisition purpose and audit progress.

    - 手术备线 (SURGERY_PREP): cannot wait for the hospital-wide lot-by-lot check, so the
      gate sweeps recall candidates only and the full-catalog sweep is explicitly deferred.
    - 常规请领 (DEPARTMENT_RESTOCK): full-catalog gate sweep with computed bans enforced.
    - 药监备查 (REGULATOR_AUDIT): full-catalog sweep whose certified ban scope is bounded
      by audit progress, surfacing lots banned by same-version rules but not recalled.
    """
    normalized = RequisitionPurpose(str(purpose).upper())
    if normalized is RequisitionPurpose.SURGERY_PREP:
        return BanScopeDecision(
            purpose=normalized.value,
            ban_scope=BanScope.CANDIDATE_ONLY.value,
            evaluate_full_catalog=False,
            split_audit_manifest=False,
            full_catalog_deferred=True,
            rationale=(
                "手术备线时效优先：仅对召回候选批号执行灭菌闸门，"
                "全院目录逐批核对延后（备查进度 "
                f"{progress.verified_lot_count}/{progress.total_lot_count}）"
            ),
        )
    if normalized is RequisitionPurpose.REGULATOR_AUDIT:
        return BanScopeDecision(
            purpose=normalized.value,
            ban_scope=BanScope.FULL_CATALOG_AUDIT.value,
            evaluate_full_catalog=True,
            split_audit_manifest=True,
            full_catalog_deferred=False,
            rationale=(
                "药监备查：全院目录同版灭菌规则封禁核查，覆盖未被本次召回的封禁批号"
                f"（备查进度 {progress.verified_lot_count}/{progress.total_lot_count}，"
                f"状态 {progress.status}）"
            ),
        )
    return BanScopeDecision(
        purpose=normalized.value,
        ban_scope=BanScope.FULL_CATALOG.value,
        evaluate_full_catalog=True,
        split_audit_manifest=False,
        full_catalog_deferred=False,
        rationale="常规请领：全院目录灭菌闸门核验，同版规则封禁即时生效",
    )


def partition_audit_bans(
    ban_decisions: dict[str, BanDecision],
    progress: AuditProgressSnapshot,
    verified_lots: tuple[str, ...] | list[str],
) -> AuditBanPartition:
    """Split banned lots into this-recall vs same-version-rule bans bounded by progress.

    The certified ban scope grows with audit progress: recalled lots （本次召回） are
    enforced immediately, while same-version-rule bans join the certified scope only
    after their lot has been checkpoint-verified （逐批核对） under this policy version.
    """
    verified_set = {str(lot) for lot in verified_lots}

    recalled: list[dict] = []
    rule_banned: list[dict] = []
    for sku_id, decision in sorted(ban_decisions.items()):
        if not decision.is_banned:
            continue
        entry = {
            "sku_id": sku_id,
            "lot_no": decision.lot_no,
            "primary_reason_code": decision.primary_reason_code,
            "reason_detail": decision.reason_detail,
            "verified": decision.lot_no in verified_set,
        }
        if ReasonCode.BI_FAILURE_RECALL.value in decision.all_reason_codes:
            recalled.append(entry)
        else:
            rule_banned.append(entry)

    certified_count = len(recalled) + sum(1 for entry in rule_banned if entry["verified"])
    return AuditBanPartition(
        recalled_lots=tuple(recalled),
        rule_banned_not_recalled_lots=tuple(rule_banned),
        certified_ban_lot_count=certified_count,
        pending_verification_lots=progress.pending_lots,
        progress=progress,
    )
