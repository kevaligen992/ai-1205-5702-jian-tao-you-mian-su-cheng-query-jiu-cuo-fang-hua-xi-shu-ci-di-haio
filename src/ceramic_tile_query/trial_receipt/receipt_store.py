"""SQLite WAL-backed trial receipt ledger with ``(foreman_id, trial_key)`` uniqueness.

The unique constraint is the storage-level backstop for timeout retries: even two concurrent
processes issuing the same foreman trial can only insert one ledger row; the loser reloads the
original receipt.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ceramic_tile_query.core import CeramicWalStore
from ceramic_tile_query.trial_receipt.contracts import TrialReceipt


class TrialReceiptStore:
    """Append/update store for rule trial receipts in the shared Ceramic WAL database."""

    def __init__(self, store: CeramicWalStore) -> None:
        self.store = store
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        conn = self.store.connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trial_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    foreman_id TEXT NOT NULL,
                    trial_key TEXT NOT NULL,
                    trial_id TEXT,
                    reuse_status TEXT NOT NULL DEFAULT 'CURRENT',
                    review_status TEXT NOT NULL DEFAULT 'PENDING',
                    audit_entry_id TEXT,
                    receipt_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(foreman_id, trial_key)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trial_receipts_foreman
                ON trial_receipts(foreman_id, created_at DESC);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trial_receipts_reuse
                ON trial_receipts(reuse_status);
                """
            )
        finally:
            conn.close()

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> TrialReceipt:
        return TrialReceipt.from_dict(json.loads(row["receipt_json"]))

    def insert(self, receipt: TrialReceipt) -> None:
        """Insert a new receipt row; raise sqlite3.IntegrityError on duplicate trial key."""
        payload = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        conn = self.store.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO trial_receipts (
                    receipt_id, foreman_id, trial_key, trial_id, reuse_status,
                    review_status, audit_entry_id, receipt_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    receipt.receipt_id,
                    receipt.foreman_id,
                    receipt.trial_key,
                    receipt.trial_id,
                    receipt.reuse_status,
                    (receipt.review or {}).get("decision", "PENDING"),
                    receipt.audit_entry_id,
                    payload,
                    receipt.created_at,
                    receipt.updated_at or receipt.created_at,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def find_by_key(self, foreman_id: str, trial_key: str) -> TrialReceipt | None:
        """Find the original receipt for a foreman + trial identity (timeout replay lookup)."""
        conn = self.store.connect()
        try:
            row = conn.execute(
                "SELECT * FROM trial_receipts WHERE foreman_id = ? AND trial_key = ?;",
                (foreman_id, trial_key),
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_receipt(row) if row is not None else None

    def get(self, receipt_id: str) -> TrialReceipt | None:
        conn = self.store.connect()
        try:
            row = conn.execute(
                "SELECT * FROM trial_receipts WHERE receipt_id = ?;", (receipt_id,)
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_receipt(row) if row is not None else None

    def list_receipts(
        self,
        foreman_id: str | None = None,
        limit: int = 200,
        reuse_status: str | None = None,
    ) -> list[TrialReceipt]:
        conn = self.store.connect()
        try:
            sql = "SELECT * FROM trial_receipts WHERE 1=1"
            params: list[Any] = []
            if foreman_id is not None:
                sql += " AND foreman_id = ?"
                params.append(foreman_id)
            if reuse_status is not None:
                sql += " AND reuse_status = ?"
                params.append(reuse_status)
            sql += " ORDER BY rowid DESC LIMIT ?;"
            params.append(max(1, min(int(limit), 1000)))
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        return [self._row_to_receipt(row) for row in rows]

    def count(self, foreman_id: str | None = None) -> int:
        conn = self.store.connect()
        try:
            if foreman_id is None:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM trial_receipts;").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM trial_receipts WHERE foreman_id = ?;",
                    (foreman_id,),
                ).fetchone()
        finally:
            conn.close()
        return int(row["cnt"])

    def _persist(self, receipt: TrialReceipt) -> None:
        receipt.updated_at = _now_iso()
        payload = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        conn = self.store.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                UPDATE trial_receipts
                SET reuse_status = ?, review_status = ?, audit_entry_id = ?,
                    receipt_json = ?, updated_at = ?
                WHERE receipt_id = ?;
                """,
                (
                    receipt.reuse_status,
                    (receipt.review or {}).get("decision", "PENDING"),
                    receipt.audit_entry_id,
                    payload,
                    receipt.updated_at,
                    receipt.receipt_id,
                ),
            )
            if cur.rowcount != 1:
                raise KeyError(f"TRIAL_RECEIPT_NOT_FOUND: {receipt.receipt_id}")
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def update_reuse_assessment(
        self, receipt: TrialReceipt, reuse_status: str, assessment: dict[str, Any]
    ) -> TrialReceipt:
        receipt.reuse_status = reuse_status
        receipt.reuse_assessment = assessment
        self._persist(receipt)
        return receipt

    def update_review(self, receipt: TrialReceipt, review: dict[str, Any]) -> TrialReceipt:
        receipt.review = review
        self._persist(receipt)
        return receipt

    def append_recompute_report(
        self, receipt: TrialReceipt, report: dict[str, Any]
    ) -> TrialReceipt:
        receipt.recompute_history.append(report)
        self._persist(receipt)
        return receipt

    def attach_audit_entry(self, receipt_id: str, entry_id: str) -> None:
        conn = self.store.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE trial_receipts SET audit_entry_id = ?, updated_at = ? WHERE receipt_id = ?;",
                (entry_id, _now_iso(), receipt_id),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


__all__ = ["TrialReceiptStore"]
