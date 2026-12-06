"""Public contracts for requisition （请领） purpose-driven ban scope resolution."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RequisitionPurpose(StrEnum):
    """Clinical requisition purposes that drive how wide the sterile ban scope must be."""

    SURGERY_PREP = "SURGERY_PREP"
    DEPARTMENT_RESTOCK = "DEPARTMENT_RESTOCK"
    REGULATOR_AUDIT = "REGULATOR_AUDIT"


class BanScope(StrEnum):
    """Resolved sterile-gate evaluation scope for one requisition."""

    CANDIDATE_ONLY = "CANDIDATE_ONLY"
    FULL_CATALOG = "FULL_CATALOG"
    FULL_CATALOG_AUDIT = "FULL_CATALOG_AUDIT"


class AuditProgressStatus(StrEnum):
    """Regulator-audit （药监备查） lot-by-lot verification progress states."""

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"


@dataclass(frozen=True)
class AuditProgressSnapshot:
    """Lot verification progress of the regulator audit under one policy version."""

    policy_id: str
    policy_version: int
    verified_lot_count: int
    total_lot_count: int
    ratio: float
    status: str
    pending_lots: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize progress snapshot to a JSON-compatible dictionary."""
        return {
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "verified_lot_count": self.verified_lot_count,
            "total_lot_count": self.total_lot_count,
            "ratio": self.ratio,
            "status": self.status,
            "pending_lots": list(self.pending_lots),
        }


@dataclass(frozen=True)
class BanScopeDecision:
    """Resolved ban scope: how widely the EtO gate must sweep for one requisition."""

    purpose: str
    ban_scope: str
    evaluate_full_catalog: bool
    split_audit_manifest: bool
    full_catalog_deferred: bool
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize scope decision to a JSON-compatible dictionary."""
        return {
            "purpose": self.purpose,
            "ban_scope": self.ban_scope,
            "evaluate_full_catalog": self.evaluate_full_catalog,
            "split_audit_manifest": self.split_audit_manifest,
            "full_catalog_deferred": self.full_catalog_deferred,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class AuditBanPartition:
    """Regulator-audit ban manifest split into this-recall vs same-version-rule bans."""

    recalled_lots: tuple[dict[str, Any], ...]
    rule_banned_not_recalled_lots: tuple[dict[str, Any], ...]
    certified_ban_lot_count: int
    pending_verification_lots: tuple[str, ...]
    progress: AuditProgressSnapshot

    def to_dict(self) -> dict[str, Any]:
        """Serialize partition to a JSON-compatible dictionary."""
        return {
            "recalled_lots": list(self.recalled_lots),
            "rule_banned_not_recalled_lots": list(self.rule_banned_not_recalled_lots),
            "certified_ban_lot_count": self.certified_ban_lot_count,
            "pending_verification_lots": list(self.pending_verification_lots),
            "progress": self.progress.to_dict(),
        }
