"""Rule trial-calculation receipt (规则试算回执) subsystem.

Issues foreman-facing receipts comparing the official dictionary and ad-hoc temporary
rules on two axes — colloquial-name rewrite (俗称改写) and wet-zone verdict (湿区裁决) —
with concurrency isolation, pinned-basis recomputation after lexicon 换版, system-judged
reuse eligibility, and idempotent timeout-retry replay.
"""

from ceramic_tile_query.trial_receipt.contracts import (
    COMPOSITION_OVERLAY,
    COMPOSITION_STANDALONE,
    RECOMPUTE_CURRENT,
    RECOMPUTE_ORIGINAL,
    REVIEW_CONFIRMED,
    REVIEW_NEEDS_CHANGES,
    REVIEW_REJECTED,
    REUSE_AFFECTED,
    REUSE_BASIS_UNAVAILABLE,
    REUSE_CURRENT,
    REUSE_REUSABLE,
    SCHEMA_VERSION,
    ReuseScanReport,
    TrialReceipt,
    TrialReceiptNotFound,
    TrialReceiptRecalcRequired,
)
from ceramic_tile_query.trial_receipt.receipt_store import TrialReceiptStore
from ceramic_tile_query.trial_receipt.service import TrialReceiptService

__all__ = [
    "TrialReceiptService",
    "TrialReceiptStore",
    "TrialReceipt",
    "TrialReceiptNotFound",
    "TrialReceiptRecalcRequired",
    "ReuseScanReport",
    "SCHEMA_VERSION",
    "COMPOSITION_OVERLAY",
    "COMPOSITION_STANDALONE",
    "RECOMPUTE_CURRENT",
    "RECOMPUTE_ORIGINAL",
    "REVIEW_CONFIRMED",
    "REVIEW_NEEDS_CHANGES",
    "REVIEW_REJECTED",
    "REUSE_AFFECTED",
    "REUSE_BASIS_UNAVAILABLE",
    "REUSE_CURRENT",
    "REUSE_REUSABLE",
]
