"""Data contracts for the foreman rule trial-calculation receipt (规则试算回执).

A trial receipt always carries two isolated computation arms:

* ``OFFICIAL_DICTIONARY`` — the pinned official (baseline) lexicon edition that was
  authoritative when the trial was issued; its full rule basis is frozen in the receipt
  so the receipt can be recomputed on its original basis after a dictionary edition change.
* ``TEMPORARY_RULES`` — the foreman-supplied provisional rule set, evaluated through
  ephemeral engines that never touch the shared formal-query caches or edition store.

The receipt ledger is keyed by ``(foreman_id, trial_key)`` so timeout retries replay the
original receipt instead of appending a new ledger record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "trial-receipt/v1"

ARM_OFFICIAL = "OFFICIAL_DICTIONARY"
ARM_TEMPORARY = "TEMPORARY_RULES"

#: Temporary rules are overlaid on the official dictionary (same surface/policy id wins;
#: a zone carrying temporary policies replaces that zone's official windows).
COMPOSITION_OVERLAY = "OVERLAY"
#: The temporary arm is evaluated with only the supplied temporary rules.
COMPOSITION_STANDALONE = "STANDALONE"
COMPOSITIONS = (COMPOSITION_OVERLAY, COMPOSITION_STANDALONE)

#: Receipt basis is identical to the current official edition at issuance / last assessment.
REUSE_CURRENT = "CURRENT"
#: Post-换版 system judgment: the queried axes are unchanged -> the receipt may be reused.
REUSE_REUSABLE = "REUSABLE"
#: Post-换版 system judgment: rewrite or wet verdict drifted -> recalculation required.
REUSE_AFFECTED = "AFFECTED_RECALC"
#: The current official edition could not be loaded (e.g. removed) -> conservative flag.
REUSE_BASIS_UNAVAILABLE = "BASIS_UNAVAILABLE"
REUSE_STATUSES = (REUSE_CURRENT, REUSE_REUSABLE, REUSE_AFFECTED, REUSE_BASIS_UNAVAILABLE)

REVIEW_PENDING = "PENDING"
REVIEW_CONFIRMED = "CONFIRMED"
REVIEW_REJECTED = "REJECTED"
REVIEW_NEEDS_CHANGES = "NEEDS_CHANGES"
REVIEW_DECISIONS = (REVIEW_CONFIRMED, REVIEW_REJECTED, REVIEW_NEEDS_CHANGES)

RECOMPUTE_ORIGINAL = "ORIGINAL_BASIS"
RECOMPUTE_CURRENT = "CURRENT_OFFICIAL"


class TrialReceiptNotFound(KeyError):
    """Raised when a receipt id does not exist in the trial receipt ledger."""

    def __init__(self, receipt_id: str) -> None:
        self.receipt_id = receipt_id
        super().__init__(f"TRIAL_RECEIPT_NOT_FOUND: {receipt_id}")


class TrialReceiptRecalcRequired(RuntimeError):
    """Raised when a foreman tries to review a receipt flagged as affected by a 换版."""

    def __init__(self, receipt_id: str, reuse_status: str) -> None:
        self.receipt_id = receipt_id
        self.reuse_status = reuse_status
        super().__init__(
            f"TRIAL_RECEIPT_AFFECTED_RECALC_REQUIRED: receipt={receipt_id} reuse={reuse_status}"
        )


@dataclass
class TrialReceipt:
    """Immutable-ish (review/reuse/recompute fields are updated) trial receipt document."""

    receipt_id: str
    foreman_id: str
    trial_key: str
    created_at: str
    request: dict[str, Any]
    understanding: dict[str, Any]
    official_basis: dict[str, Any]
    official_arm: dict[str, Any]
    temporary_basis: dict[str, Any]
    temporary_arm: dict[str, Any]
    comparison: dict[str, Any]
    schema: str = SCHEMA_VERSION
    trial_id: str | None = None
    reuse_status: str = REUSE_CURRENT
    reuse_assessment: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    recompute_history: list[dict[str, Any]] = field(default_factory=list)
    audit_entry_id: str | None = None
    updated_at: str | None = None
    #: Transient per-call flag: True when this object is the replay of a timeout retry.
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "foreman_id": self.foreman_id,
            "trial_id": self.trial_id,
            "trial_key": self.trial_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at or self.created_at,
            "idempotent_replay": self.idempotent_replay,
            "request": self.request,
            "understanding": self.understanding,
            "official_basis": self.official_basis,
            "official_arm": self.official_arm,
            "temporary_basis": self.temporary_basis,
            "temporary_arm": self.temporary_arm,
            "comparison": self.comparison,
            "reuse_status": self.reuse_status,
            "reuse_assessment": self.reuse_assessment,
            "review": self.review,
            "recompute_history": list(self.recompute_history),
            "audit_entry_id": self.audit_entry_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrialReceipt":
        return cls(
            schema=str(data.get("schema", SCHEMA_VERSION)),
            receipt_id=str(data["receipt_id"]),
            foreman_id=str(data["foreman_id"]),
            trial_key=str(data["trial_key"]),
            created_at=str(data["created_at"]),
            updated_at=data.get("updated_at"),
            trial_id=data.get("trial_id"),
            request=dict(data.get("request") or {}),
            understanding=dict(data.get("understanding") or {}),
            official_basis=dict(data.get("official_basis") or {}),
            official_arm=dict(data.get("official_arm") or {}),
            temporary_basis=dict(data.get("temporary_basis") or {}),
            temporary_arm=dict(data.get("temporary_arm") or {}),
            comparison=dict(data.get("comparison") or {}),
            reuse_status=str(data.get("reuse_status", REUSE_CURRENT)),
            reuse_assessment=data.get("reuse_assessment"),
            review=data.get("review"),
            recompute_history=list(data.get("recompute_history") or []),
            audit_entry_id=data.get("audit_entry_id"),
            idempotent_replay=False,
        )


@dataclass(frozen=True)
class ReuseScanReport:
    """Batch system judgment over stored receipts after an official dictionary 换版."""

    scanned: int
    reusable: int
    affected: int
    unavailable: int
    items: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "reusable": self.reusable,
            "affected": self.affected,
            "unavailable": self.unavailable,
            "items": [dict(item) for item in self.items],
        }


__all__ = [
    "SCHEMA_VERSION",
    "ARM_OFFICIAL",
    "ARM_TEMPORARY",
    "COMPOSITION_OVERLAY",
    "COMPOSITION_STANDALONE",
    "COMPOSITIONS",
    "REUSE_CURRENT",
    "REUSE_REUSABLE",
    "REUSE_AFFECTED",
    "REUSE_BASIS_UNAVAILABLE",
    "REUSE_STATUSES",
    "REVIEW_PENDING",
    "REVIEW_CONFIRMED",
    "REVIEW_REJECTED",
    "REVIEW_NEEDS_CHANGES",
    "REVIEW_DECISIONS",
    "RECOMPUTE_ORIGINAL",
    "RECOMPUTE_CURRENT",
    "TrialReceipt",
    "TrialReceiptNotFound",
    "TrialReceiptRecalcRequired",
    "ReuseScanReport",
]
