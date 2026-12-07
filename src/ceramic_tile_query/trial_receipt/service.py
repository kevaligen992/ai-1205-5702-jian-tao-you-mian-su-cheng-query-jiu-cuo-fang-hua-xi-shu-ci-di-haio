"""Public facade for the rule trial-calculation receipt workflow.

Workflow implemented here
-------------------------
1. ``issue_receipt`` builds the official-dictionary arm and the temporary-rule arm through
   the isolated engine, freezes both bases into a persisted receipt ledger row, and writes
   exactly one ``TRIAL_RECEIPT_ISSUED`` audit event per unique ``(foreman_id, trial_key)``.
   Timeout retries with the same trial identity return the original receipt
   (``idempotent_replay=True``) without inserting any new ledger/audit record.
2. ``recompute_receipt`` replays the frozen original basis (or the current official edition)
   and verifies reproducibility.
3. ``scan_reuse`` / ``assess_receipt`` let the system judge, after an official dictionary
   换版, which receipts are unaffected and may be reused for the foreman's continued review.
4. ``review_receipt`` records the foreman's复核 decision; receipts flagged
   ``AFFECTED_RECALC`` are blocked until recalculated.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from ceramic_tile_query.ceramic_audit_vault import CeramicAuditVaultService
from ceramic_tile_query.core import CeramicWalStore
from ceramic_tile_query.glaze_dialect_parser import GlazeDialectParserService
from ceramic_tile_query.slip_rating_norm import SlipRatingNormService
from ceramic_tile_query.tile_lexicon_rollout import TileLexiconRolloutService
from ceramic_tile_query.trial_receipt.contracts import (
    COMPOSITION_OVERLAY,
    COMPOSITIONS,
    RECOMPUTE_CURRENT,
    RECOMPUTE_ORIGINAL,
    REVIEW_DECISIONS,
    REUSE_AFFECTED,
    REUSE_BASIS_UNAVAILABLE,
    REUSE_CURRENT,
    REUSE_REUSABLE,
    SCHEMA_VERSION,
    TrialReceipt,
    TrialReceiptNotFound,
    TrialReceiptRecalcRequired,
    ReuseScanReport,
)
from ceramic_tile_query.trial_receipt.receipt_store import TrialReceiptStore
from ceramic_tile_query.trial_receipt.trial_engine import (
    arm_decision_signature,
    build_comparison,
    build_understanding,
    diff_lexicon_basis,
    fingerprint,
    mark_query_relevant,
    merge_temporary_rule_sets,
    normalize_alias_rules,
    normalize_wetzone_policies,
    run_rule_arm,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_receipt_id() -> str:
    return f"TR-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8].upper()}"


class TrialReceiptService:
    """Issue, replay, recompute, reuse-assess, and review rule trial receipts."""

    def __init__(
        self,
        store: CeramicWalStore,
        *,
        parser_service: GlazeDialectParserService | None = None,
        slip_service: SlipRatingNormService | None = None,
        rollout_service: TileLexiconRolloutService | None = None,
        audit_service: CeramicAuditVaultService | None = None,
        beam_width: int = 5,
        length_alpha: float = 0.65,
        max_ngram_repeat: int = 1,
    ) -> None:
        self._store = TrialReceiptStore(store)
        self._parser = parser_service or GlazeDialectParserService()
        self._slip = slip_service or SlipRatingNormService()
        self._rollout = rollout_service
        self._audit = audit_service
        self._beam = {
            "beam_width": int(beam_width),
            "length_alpha": float(length_alpha),
            "max_ngram_repeat": int(max_ngram_repeat),
        }
        # Process-local serialization for same-key concurrent issuance; the UNIQUE index is
        # the cross-thread/cross-process backstop.
        self._locks_guard = threading.Lock()
        self._key_locks: dict[tuple[str, str], threading.Lock] = {}

    # ------------------------------------------------------------------ identity
    def _key_lock(self, foreman_id: str, trial_key: str) -> threading.Lock:
        key = (foreman_id, trial_key)
        with self._locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    @staticmethod
    def _resolve_trial_key(
        *,
        foreman_id: str,
        trial_id: str | None,
        idempotency_key: str | None,
        request_id: str | None,
        request_doc: dict[str, Any],
    ) -> tuple[str, str | None]:
        explicit = trial_id or idempotency_key or request_id
        if explicit:
            return f"id:{explicit}", explicit
        return f"content:{fingerprint(request_doc)[:32]}", None

    # -------------------------------------------------------------------- issuance
    def issue_receipt(
        self,
        *,
        raw_query: str,
        foreman_id: str = "FM-DEFAULT",
        trial_id: str | None = None,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        zone_hint: str | None = None,
        eval_date: str = "2026-12-05",
        temporary_rules: dict[str, Any] | None = None,
        official_edition_id: str | None = None,
        composition: str = COMPOSITION_OVERLAY,
        record_audit: bool = True,
    ) -> TrialReceipt:
        """Issue a trial receipt; identical ``(foreman_id, trial_id)`` retries replay it."""
        if not isinstance(raw_query, str) or not raw_query.strip():
            raise ValueError("raw_query must be a non-empty string")
        if composition not in COMPOSITIONS:
            raise ValueError(f"composition must be one of {COMPOSITIONS}, got {composition!r}")
        foreman_id = str(foreman_id or "FM-DEFAULT")
        temp_doc = self._normalize_temporary_rules(temporary_rules)

        request_doc: dict[str, Any] = {
            "raw_query": raw_query,
            "foreman_id": foreman_id,
            "zone_hint": zone_hint,
            "eval_date": eval_date,
            "composition": composition,
            "temporary_rules": temp_doc,
        }
        trial_key, explicit_trial_id = self._resolve_trial_key(
            foreman_id=foreman_id,
            trial_id=str(trial_id) if trial_id else None,
            idempotency_key=str(idempotency_key) if idempotency_key else None,
            request_id=str(request_id) if request_id else None,
            request_doc=request_doc,
        )

        lock = self._key_lock(foreman_id, trial_key)
        with lock:
            existing = self._store.find_by_key(foreman_id, trial_key)
            if existing is not None:
                # Timeout retry / concurrent duplicate: return the original receipt,
                # no new ledger row and no new audit record.
                existing.idempotent_replay = True
                return existing

            receipt = self._build_receipt(
                raw_query=raw_query,
                foreman_id=foreman_id,
                trial_key=trial_key,
                trial_id=explicit_trial_id,
                zone_hint=zone_hint,
                eval_date=eval_date,
                temp_doc=temp_doc,
                composition=composition,
                official_edition_id=official_edition_id,
            )
            try:
                self._store.insert(receipt)
            except sqlite3.IntegrityError:
                # Another thread/process won the insert race; replay the stored original.
                winner = self._store.find_by_key(foreman_id, trial_key)
                if winner is not None:
                    winner.idempotent_replay = True
                    return winner
                raise

            if record_audit and self._audit is not None:
                entry = self._audit.record_trial_receipt_event(
                    "TRIAL_RECEIPT_ISSUED",
                    edition_id=receipt.official_basis["edition_id"],
                    config_hash=receipt.official_basis["config_hash"],
                    receipt_id=receipt.receipt_id,
                    verdict="TRIAL_RECEIPT_ISSUED",
                    payload={
                        "foreman_id": foreman_id,
                        "trial_id": receipt.trial_id,
                        "trial_key": trial_key,
                        "official_edition_id": receipt.official_basis["edition_id"],
                        "official_config_hash": receipt.official_basis["config_hash"],
                        "temporary_rule_fingerprint": receipt.temporary_basis["config_hash"],
                        "rewrite_changed": receipt.comparison["rewrite_changed"],
                        "wet_verdict_changed": receipt.comparison["wet_verdict_changed"],
                        "receipt_schema": SCHEMA_VERSION,
                    },
                )
                receipt.audit_entry_id = entry.entry_id
                self._store.attach_audit_entry(receipt.receipt_id, entry.entry_id)
            return receipt

    # Backward/ergonomic alias matching the business wording "出一张试算回执".
    create_receipt = issue_receipt

    @staticmethod
    def _normalize_temporary_rules(temporary_rules: dict[str, Any] | None) -> dict[str, Any]:
        if temporary_rules is None:
            return {"alias_rules": [], "wetzone_policies": []}
        if not isinstance(temporary_rules, dict):
            raise ValueError("temporary_rules must be an object with alias_rules/wetzone_policies")
        return {
            "alias_rules": normalize_alias_rules(temporary_rules.get("alias_rules", [])),
            "wetzone_policies": normalize_wetzone_policies(
                temporary_rules.get("wetzone_policies", [])
            ),
        }

    def _resolve_official_edition(self, official_edition_id: str | None) -> Any:
        if self._rollout is None:
            raise RuntimeError("TrialReceiptService requires a TileLexiconRolloutService")
        if official_edition_id:
            return self._rollout.get_edition(str(official_edition_id))
        pointer = self._rollout.get_rollout_status()["pointer"]
        return self._rollout.get_edition(pointer["baseline_edition"])

    def _build_receipt(
        self,
        *,
        raw_query: str,
        foreman_id: str,
        trial_key: str,
        trial_id: str | None,
        zone_hint: str | None,
        eval_date: str,
        temp_doc: dict[str, Any],
        composition: str,
        official_edition_id: str | None,
    ) -> TrialReceipt:
        now = _now_iso()
        receipt_id = _new_receipt_id()

        edition = self._resolve_official_edition(official_edition_id)
        official_snapshot: dict[str, Any] = {
            "edition_id": edition.edition_id,
            "version": edition.version,
            "status": edition.status,
            "config_hash": edition.config_hash,
            "temperature": edition.payload.get("temperature", 1.48),
            "ood_energy_threshold": edition.payload.get("ood_energy_threshold", -1.35),
            "alias_rules": normalize_alias_rules(edition.payload.get("alias_rules", [])),
            "wetzone_policies": normalize_wetzone_policies(
                edition.payload.get("wetzone_policies", [])
            ),
            "frozen_at": now,
        }

        understanding = build_understanding(
            self._parser,
            self._slip,
            raw_query=raw_query,
            query_id=receipt_id,
            zone_hint=zone_hint,
        )

        official_arm = run_rule_arm(
            arm="OFFICIAL_DICTIONARY",
            basis_edition_id=official_snapshot["edition_id"],
            basis_version=official_snapshot["version"],
            basis_config_hash=official_snapshot["config_hash"],
            alias_rules=official_snapshot["alias_rules"],
            wetzone_policies=official_snapshot["wetzone_policies"],
            understanding=understanding,
            eval_date=eval_date,
            receipt_query_id=receipt_id,
            **self._beam,
        )

        effective_alias, effective_policies, merge_meta = merge_temporary_rule_sets(
            official_alias_rules=official_snapshot["alias_rules"],
            official_policies=official_snapshot["wetzone_policies"],
            temp_alias_rules=temp_doc["alias_rules"],
            temp_policies=temp_doc["wetzone_policies"],
            composition=composition,
        )
        temp_fp = fingerprint(
            {"alias_rules": effective_alias, "wetzone_policies": effective_policies}
        )
        temporary_basis = {
            "edition_id": f"TRIAL-RULESET-{temp_fp[:16].upper()}",
            "version": 1,
            "config_hash": temp_fp,
            "composition": composition,
            "merge": merge_meta,
            "alias_rules": effective_alias,
            "wetzone_policies": effective_policies,
        }
        temporary_arm = run_rule_arm(
            arm="TEMPORARY_RULES",
            basis_edition_id=temporary_basis["edition_id"],
            basis_version=1,
            basis_config_hash=temp_fp,
            alias_rules=effective_alias,
            wetzone_policies=effective_policies,
            understanding=understanding,
            eval_date=eval_date,
            receipt_query_id=receipt_id,
            **self._beam,
        )

        comparison = build_comparison(official_arm, temporary_arm)

        return TrialReceipt(
            receipt_id=receipt_id,
            foreman_id=foreman_id,
            trial_key=trial_key,
            trial_id=trial_id,
            created_at=now,
            updated_at=now,
            request={
                "raw_query": raw_query,
                "foreman_id": foreman_id,
                "zone_hint": zone_hint,
                "eval_date": eval_date,
                "composition": composition,
                "temporary_rules": temp_doc,
            },
            understanding=understanding,
            official_basis=official_snapshot,
            official_arm=official_arm,
            temporary_basis=temporary_basis,
            temporary_arm=temporary_arm,
            comparison=comparison,
            reuse_status=REUSE_CURRENT,
        )

    # ---------------------------------------------------------------------- reads
    def get_receipt(self, receipt_id: str) -> TrialReceipt:
        receipt = self._store.get(str(receipt_id))
        if receipt is None:
            raise TrialReceiptNotFound(str(receipt_id))
        return receipt

    def list_receipts(
        self,
        foreman_id: str | None = None,
        limit: int = 200,
        reuse_status: str | None = None,
    ) -> list[TrialReceipt]:
        return self._store.list_receipts(
            foreman_id=foreman_id, limit=limit, reuse_status=reuse_status
        )

    def ledger_count(self, foreman_id: str | None = None) -> int:
        return self._store.count(foreman_id)

    # ------------------------------------------------------------------ recompute
    def recompute_receipt(
        self,
        receipt_id: str,
        basis: str = RECOMPUTE_ORIGINAL,
        *,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """Re-run a stored receipt.

        ``ORIGINAL_BASIS`` replays the frozen official snapshot + frozen temporary rules and
        verifies the stored arms reproduce exactly (the 换版-proof path).
        ``CURRENT_OFFICIAL`` replays the official arm against the live baseline edition while
        keeping the frozen temporary rules; it returns the recalculated document without
        overwriting the historical receipt.
        """
        receipt = self.get_receipt(receipt_id)
        if basis not in (RECOMPUTE_ORIGINAL, RECOMPUTE_CURRENT):
            raise ValueError(f"basis must be {RECOMPUTE_ORIGINAL!r} or {RECOMPUTE_CURRENT!r}")

        understanding = build_understanding(
            self._parser,
            self._slip,
            raw_query=receipt.request["raw_query"],
            query_id=receipt.receipt_id,
            zone_hint=receipt.request.get("zone_hint"),
        )

        if basis == RECOMPUTE_ORIGINAL:
            rebuilt_official = run_rule_arm(
                arm="OFFICIAL_DICTIONARY",
                basis_edition_id=receipt.official_basis["edition_id"],
                basis_version=receipt.official_basis.get("version"),
                basis_config_hash=receipt.official_basis["config_hash"],
                alias_rules=receipt.official_basis["alias_rules"],
                wetzone_policies=receipt.official_basis["wetzone_policies"],
                understanding=understanding,
                eval_date=receipt.request.get("eval_date", "2026-12-05"),
                receipt_query_id=receipt.receipt_id,
                **self._beam,
            )
            rebuilt_temp = run_rule_arm(
                arm="TEMPORARY_RULES",
                basis_edition_id=receipt.temporary_basis["edition_id"],
                basis_version=receipt.temporary_basis.get("version"),
                basis_config_hash=receipt.temporary_basis["config_hash"],
                alias_rules=receipt.temporary_basis["alias_rules"],
                wetzone_policies=receipt.temporary_basis["wetzone_policies"],
                understanding=understanding,
                eval_date=receipt.request.get("eval_date", "2026-12-05"),
                receipt_query_id=receipt.receipt_id,
                **self._beam,
            )
            matches_official = arm_decision_signature(rebuilt_official) == arm_decision_signature(
                receipt.official_arm
            )
            matches_temp = arm_decision_signature(rebuilt_temp) == arm_decision_signature(
                receipt.temporary_arm
            )
            # Also compare the full rewritten expression/token payload and ban ids.
            matches_official_full = (
                rebuilt_official["rewrite"]["equivalence_expression"]
                == receipt.official_arm["rewrite"]["equivalence_expression"]
                and rebuilt_official["wetzone"].get("ban_order_id")
                == receipt.official_arm["wetzone"].get("ban_order_id")
            )
            matches_temp_full = (
                rebuilt_temp["rewrite"]["equivalence_expression"]
                == receipt.temporary_arm["rewrite"]["equivalence_expression"]
                and rebuilt_temp["wetzone"].get("ban_order_id")
                == receipt.temporary_arm["wetzone"].get("ban_order_id")
            )
            report = {
                "receipt_id": receipt.receipt_id,
                "basis": RECOMPUTE_ORIGINAL,
                "recomputed_at": _now_iso(),
                "official_basis": {
                    "edition_id": receipt.official_basis["edition_id"],
                    "version": receipt.official_basis.get("version"),
                    "config_hash": receipt.official_basis["config_hash"],
                },
                "matches_stored": bool(
                    matches_official and matches_temp and matches_official_full and matches_temp_full
                ),
                "official_arm_matches": bool(matches_official and matches_official_full),
                "temporary_arm_matches": bool(matches_temp and matches_temp_full),
                "rebuilt_official_signature": arm_decision_signature(rebuilt_official),
                "rebuilt_temporary_signature": arm_decision_signature(rebuilt_temp),
            }
            self._store.append_recompute_report(receipt, report)
            if record_audit and self._audit is not None:
                self._audit.record_trial_receipt_event(
                    "TRIAL_RECEIPT_RECOMPUTED",
                    edition_id=receipt.official_basis["edition_id"],
                    config_hash=receipt.official_basis["config_hash"],
                    receipt_id=receipt.receipt_id,
                    verdict="RECOMPUTE_MATCH" if report["matches_stored"] else "RECOMPUTE_DRIFT",
                    payload={"basis": RECOMPUTE_ORIGINAL, "matches_stored": report["matches_stored"]},
                )
            return {"report": report, "rebuilt_official_arm": rebuilt_official,
                    "rebuilt_temporary_arm": rebuilt_temp}

        # CURRENT_OFFICIAL: re-evaluate the official axis against the live baseline edition.
        if self._rollout is None:
            raise RuntimeError("TrialReceiptService requires a TileLexiconRolloutService")
        current = self._resolve_official_edition(None)
        current_official = run_rule_arm(
            arm="OFFICIAL_DICTIONARY",
            basis_edition_id=current.edition_id,
            basis_version=current.version,
            basis_config_hash=current.config_hash,
            alias_rules=normalize_alias_rules(current.payload.get("alias_rules", [])),
            wetzone_policies=normalize_wetzone_policies(current.payload.get("wetzone_policies", [])),
            understanding=understanding,
            eval_date=receipt.request.get("eval_date", "2026-12-05"),
            receipt_query_id=receipt.receipt_id,
            **self._beam,
        )
        current_comparison = build_comparison(current_official, receipt.temporary_arm)
        result = {
            "receipt_id": receipt.receipt_id,
            "basis": RECOMPUTE_CURRENT,
            "recomputed_at": _now_iso(),
            "current_official_basis": {
                "edition_id": current.edition_id,
                "version": current.version,
                "config_hash": current.config_hash,
            },
            "official_arm": current_official,
            "temporary_arm": receipt.temporary_arm,
            "comparison": current_comparison,
            "drift_vs_original_official": arm_decision_signature(current_official)
            != arm_decision_signature(receipt.official_arm),
        }
        if record_audit and self._audit is not None:
            self._audit.record_trial_receipt_event(
                "TRIAL_RECEIPT_RECOMPUTED",
                edition_id=current.edition_id,
                config_hash=current.config_hash,
                receipt_id=receipt.receipt_id,
                verdict="CURRENT_RECALCULATED",
                payload={
                    "basis": RECOMPUTE_CURRENT,
                    "drift_vs_original_official": result["drift_vs_original_official"],
                },
            )
        return result

    # -------------------------------------------------------------- reuse judgment
    def assess_receipt(self, receipt_id: str) -> dict[str, Any]:
        """Judge one receipt against the live official dictionary after a 换版."""
        receipt = self.get_receipt(receipt_id)
        if self._rollout is None:
            raise RuntimeError("TrialReceiptService requires a TileLexiconRolloutService")
        assessed_at = _now_iso()
        try:
            current = self._resolve_official_edition(None)
        except KeyError as exc:
            assessment = {
                "assessed_at": assessed_at,
                "reuse_status": REUSE_BASIS_UNAVAILABLE,
                "reasons": ["OFFICIAL_EDITION_UNAVAILABLE"],
                "judgment": "当前正式词典版本无法加载，回执暂不能判定沿用，需人工核对原依据。",
            }
            self._store.update_reuse_assessment(receipt, REUSE_BASIS_UNAVAILABLE, assessment)
            return assessment

        understanding = build_understanding(
            self._parser,
            self._slip,
            raw_query=receipt.request["raw_query"],
            query_id=receipt.receipt_id,
            zone_hint=receipt.request.get("zone_hint"),
        )
        current_arm = run_rule_arm(
            arm="OFFICIAL_DICTIONARY",
            basis_edition_id=current.edition_id,
            basis_version=current.version,
            basis_config_hash=current.config_hash,
            alias_rules=normalize_alias_rules(current.payload.get("alias_rules", [])),
            wetzone_policies=normalize_wetzone_policies(current.payload.get("wetzone_policies", [])),
            understanding=understanding,
            eval_date=receipt.request.get("eval_date", "2026-12-05"),
            receipt_query_id=receipt.receipt_id,
            **self._beam,
        )

        stored_sig = arm_decision_signature(receipt.official_arm)
        current_sig = arm_decision_signature(current_arm)
        rewrite_drift = stored_sig["rewrite_expression"] != current_sig["rewrite_expression"] or (
            stored_sig["canonical_tokens"] != current_sig["canonical_tokens"]
        )
        wet_drift = (
            stored_sig["wet_allowed"] != current_sig["wet_allowed"]
            or stored_sig["applied_policy_id"] != current_sig["applied_policy_id"]
            or stored_sig["violated_clauses"] != current_sig["violated_clauses"]
        )

        diff = diff_lexicon_basis(receipt.official_basis, current.payload)
        diff = mark_query_relevant(
            diff,
            understanding,
            canonical_tokens=receipt.official_arm["rewrite"].get("canonical_tokens", []),
        )

        reasons: list[str] = []
        if rewrite_drift:
            reasons.append("OFFICIAL_REWRITE_DRIFT")
        if wet_drift:
            reasons.append("OFFICIAL_WET_VERDICT_DRIFT")
        if diff["query_relevant"]["has_relevant_change"] and not reasons:
            # Rule text touched the query but the decision signature stayed stable: still
            # reusable, with the rule-level note attached for the foreman's awareness.
            reasons.append("RELEVANT_RULE_TEXT_CHANGED_BUT_DECISION_STABLE")

        if rewrite_drift or wet_drift:
            status = REUSE_AFFECTED
            judgment = (
                "正式词典换版已改变本笔试算的"
                + ("俗称改写" if rewrite_drift else "")
                + ("与" if rewrite_drift and wet_drift else "")
                + ("湿区裁决" if wet_drift else "")
                + "，原回执仅可按原依据复算留存，工长需按新词典重新试算复核。"
            )
        else:
            status = REUSE_REUSABLE
            judgment = (
                "换版未改变本笔试算涉及的俗称改写与湿区裁决，系统判定原回执可沿用，"
                "工长可继续复核。"
            )

        assessment = {
            "assessed_at": assessed_at,
            "reuse_status": status,
            "reasons": reasons,
            "judgment": judgment,
            "original_official_basis": {
                "edition_id": receipt.official_basis["edition_id"],
                "version": receipt.official_basis.get("version"),
                "config_hash": receipt.official_basis["config_hash"],
            },
            "current_official_basis": {
                "edition_id": current.edition_id,
                "version": current.version,
                "config_hash": current.config_hash,
            },
            "decision_drift": {
                "rewrite_drift": rewrite_drift,
                "wet_verdict_drift": wet_drift,
                "stored_signature": stored_sig,
                "current_signature": current_sig,
            },
            "rule_diff": diff,
        }
        self._store.update_reuse_assessment(receipt, status, assessment)
        return assessment

    def scan_reuse(
        self,
        *,
        foreman_id: str | None = None,
        receipt_ids: Sequence[str] | None = None,
        limit: int = 500,
    ) -> ReuseScanReport:
        """Assess every (or selected) stored receipt against the current official edition."""
        if receipt_ids:
            receipts = [self.get_receipt(rid) for rid in receipt_ids]
        else:
            receipts = self._store.list_receipts(foreman_id=foreman_id, limit=limit)

        items: list[dict[str, Any]] = []
        reusable = affected = unavailable = 0
        for receipt in receipts:
            assessment = self.assess_receipt(receipt.receipt_id)
            status = assessment["reuse_status"]
            if status == REUSE_REUSABLE:
                reusable += 1
            elif status == REUSE_AFFECTED:
                affected += 1
            else:
                unavailable += 1
            items.append(
                {
                    "receipt_id": receipt.receipt_id,
                    "foreman_id": receipt.foreman_id,
                    "trial_id": receipt.trial_id,
                    "reuse_status": status,
                    "reasons": assessment.get("reasons", []),
                    "judgment": assessment.get("judgment"),
                    "rewrite_changed_in_trial": receipt.comparison.get("rewrite_changed"),
                    "wet_verdict_changed_in_trial": receipt.comparison.get("wet_verdict_changed"),
                    "drift": assessment.get("decision_drift"),
                }
            )
        return ReuseScanReport(
            scanned=len(receipts),
            reusable=reusable,
            affected=affected,
            unavailable=unavailable,
            items=tuple(items),
        )

    # ---------------------------------------------------------------------- review
    def review_receipt(
        self,
        receipt_id: str,
        *,
        decision: str,
        reviewer_id: str | None = None,
        note: str = "",
        record_audit: bool = True,
    ) -> TrialReceipt:
        """Record the foreman's continued review decision on a reusable/current receipt."""
        decision = str(decision).strip().upper()
        if decision not in REVIEW_DECISIONS:
            raise ValueError(f"decision must be one of {REVIEW_DECISIONS}, got {decision!r}")
        receipt = self.get_receipt(receipt_id)
        if receipt.reuse_status == REUSE_AFFECTED:
            raise TrialReceiptRecalcRequired(receipt.receipt_id, receipt.reuse_status)

        review = {
            "decision": decision,
            "reviewer_id": str(reviewer_id or receipt.foreman_id),
            "note": str(note or ""),
            "reviewed_at": _now_iso(),
        }
        self._store.update_review(receipt, review)
        receipt.review = review
        if record_audit and self._audit is not None:
            self._audit.record_trial_receipt_event(
                "TRIAL_REVIEW_RECORDED",
                edition_id=receipt.official_basis["edition_id"],
                config_hash=receipt.official_basis["config_hash"],
                receipt_id=receipt.receipt_id,
                verdict=decision,
                payload={
                    "reviewer_id": review["reviewer_id"],
                    "note": review["note"],
                    "reuse_status": receipt.reuse_status,
                },
            )
        return receipt


__all__ = ["TrialReceiptService", "TrialReceiptNotFound", "TrialReceiptRecalcRequired"]
