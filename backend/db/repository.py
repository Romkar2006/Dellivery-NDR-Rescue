"""Repository layer for NDRs, conversations, timelines, idempotency, brand configs, and KPIs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
import time
import json
import sqlite3
import statistics
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from weakref import WeakValueDictionary

from backend.agent.dispatch import compute_dispatch_priority, format_dispatch_note
from backend.contracts import BrandConfig, ConvState, ExtractedOutcome, GoldAction, Language, NDREvent


class NDRRepository:
    """Thread-safe SQLite repository for the Dellivery NDR Rescue platform."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.RLock()
        self.turn_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.eval_keys: dict[str, tuple[float, str]] = {}
        self.sync_lock = asyncio.Lock()

    def lock_for(self, conv_id: str) -> asyncio.Lock:
        with self._lock:
            return self.turn_locks.setdefault(conv_id, asyncio.Lock())

    def remember_key(self, scope: str, key: str) -> None:
        now = time.monotonic()
        self.eval_keys = {k: v for k, v in self.eval_keys.items() if v[0] > now}
        self.eval_keys[scope] = (now + 3600, key)

    def eval_key(self, scope: str) -> str:
        expires, key = self.eval_keys.get(scope, (0, ""))
        if expires > time.monotonic():
            return key
        self.eval_keys.pop(scope, None)
        return ""

    def snapshot(self, conv: dict) -> Optional[NDREvent]:
        if conv["snapshot"]:
            return NDREvent.model_validate_json(conv["snapshot"])
        return self.get_ndr(conv["awb"])

    def find_case(self, scope: str, awb: str, event_id: str | None = None) -> Optional[dict]:
        sql = "SELECT * FROM conversations WHERE scope=? AND awb=?"
        args = [scope, awb]
        if event_id is not None:
            sql += " AND event_id=?"
            args.append(event_id)
        row = self.conn.execute(sql + " ORDER BY rowid DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None

    def issue_chat_token(self, conv_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock, self.conn:
            self.conn.execute("UPDATE conversations SET chat_token_hash=? WHERE id=?",
                              (hashlib.sha256(token.encode()).hexdigest(), conv_id))
        return token

    def cursor(self, scope: str) -> tuple[int, int]:
        row = self.conn.execute("SELECT page, offset FROM feed_cursor WHERE scope=?", (scope,)).fetchone()
        return tuple(row) if row else (1, 0)

    def set_cursor(self, scope: str, page: int, offset: int) -> None:
        with self._lock, self.conn:
            self.conn.execute("INSERT OR REPLACE INTO feed_cursor VALUES (?, ?, ?)", (scope, page, offset))

    def update_feed_health(self, scope: str, *, remaining: int = 0, oldest: str | None = None,
                           complete: bool = False, degraded: bool = False) -> None:
        with self._lock, self.conn:
            self.conn.execute("""
                INSERT INTO feed_health(scope,last_complete_at,degraded,remaining,oldest_pending_at)
                VALUES (?,CASE WHEN ? THEN datetime('now') END,?,?,?)
                ON CONFLICT(scope) DO UPDATE SET
                    last_complete_at=COALESCE(excluded.last_complete_at,feed_health.last_complete_at),
                    degraded=excluded.degraded,
                    remaining=CASE WHEN excluded.degraded THEN feed_health.remaining ELSE excluded.remaining END,
                    oldest_pending_at=CASE WHEN excluded.degraded THEN feed_health.oldest_pending_at
                                          ELSE excluded.oldest_pending_at END
            """, (scope, complete, degraded, remaining, oldest))

    def feed_status(self) -> dict:
        health = self.conn.execute("""
            SELECT last_complete_at, degraded, remaining,
                   ROUND((julianday('now')-julianday(oldest_pending_at))*1440,1) AS oldest
            FROM feed_health ORDER BY rowid DESC LIMIT 1
        """).fetchone()
        counts = self.conn.execute("""
            SELECT COUNT(*) AS enrolled, COUNT(accepted_at) AS accepted, COUNT(delivered_at) AS delivered,
                   COUNT(CASE WHEN julianday(accepted_at) BETWEEN julianday(json_extract(snapshot,'$.ndr_at'))
                         AND julianday(json_extract(snapshot,'$.ndr_at'),'+30 minutes') THEN 1 END) AS on_time,
                   MIN(CASE WHEN accepted_at IS NULL THEN json_extract(snapshot,'$.ndr_at') END) AS oldest
            FROM conversations WHERE source='tms'
        """).fetchone()
        oldest = self.conn.execute("SELECT ROUND((julianday('now')-julianday(?))*1440,1)", (counts["oldest"],)).fetchone()[0]
        ages = [age for age in (oldest, health["oldest"] if health else None) if age is not None]
        return {
            "last_complete_at": health["last_complete_at"] if health else None,
            "degraded": bool(health and health["degraded"]),
            "oldest_uncontacted_minutes": max(ages, default=None),
            "uncontacted": counts["enrolled"] - counts["accepted"] + (health["remaining"] if health else 0),
            "accepted_within_30_min": counts["on_time"], "accepted": counts["accepted"],
            "enrolled": counts["enrolled"], "delivered": counts["delivered"],
        }

    def mark_inbox_read(self, conv_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE conversations SET delivered_at=datetime('now') WHERE id=? AND delivered_at IS NULL",
                (conv_id,),
            )

    def ping(self) -> bool:
        with self._lock:
            row = self.conn.execute("SELECT 1").fetchone()
            return row is not None

    def upsert_ndr(self, ndr: NDREvent) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO ndr_events (awb, brand, reason_code, attempt_number, cod_amount, is_cod, preferred_language, payload_json, status, ndr_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(awb) DO UPDATE SET
                    reason_code=excluded.reason_code,
                    attempt_number=excluded.attempt_number,
                    cod_amount=excluded.cod_amount,
                    payload_json=excluded.payload_json,
                    status=excluded.status
                """,
                (
                    ndr.awb,
                    ndr.brand,
                    ndr.reason_code.value,
                    ndr.attempt_number,
                    ndr.cod_amount,
                    1 if ndr.is_cod else 0,
                    ndr.customer.language.value if ndr.customer.language else None,
                    ndr.model_dump_json(),
                    ndr.status,
                    ndr.ndr_at,
                ),
            )
            self.conn.commit()

    def get_ndr(self, awb: str) -> Optional[NDREvent]:
        row = self.conn.execute("SELECT payload_json FROM ndr_events WHERE awb = ?", (awb,)).fetchone()
        if not row:
            return None
        return NDREvent.model_validate_json(row["payload_json"])

    def create_conversation(
        self,
        ndr: NDREvent,
        state: ConvState = ConvState.CONTACTED,
        *,
        scope: str = "local",
        source: str = "legacy",
        event_id: str | None = None,
    ) -> str:
        conv_id = f"conv_{uuid.uuid4().hex[:12]}"
        lang = ndr.customer.language.value if ndr.customer.language else Language.EN.value
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO conversations (id, awb, brand, reason_code, language, state, scope, source, event_id, snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (conv_id, ndr.awb, ndr.brand, ndr.reason_code.value, lang, state.value, scope, source, event_id, ndr.model_dump_json()),
            )
            self.conn.commit()
        return conv_id

    def get_conversation(self, conv_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        return dict(row) if row else None

    def has_conversation_for_awb(self, awb: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM conversations WHERE awb = ? LIMIT 1", (awb,)).fetchone()
        return row is not None

    def list_stale_no_reply_conversations(self, timeout_minutes: int = 15) -> list[dict[str, Any]]:
        modifier = f"-{max(0, int(timeout_minutes))} minutes"
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT c.*
                FROM conversations c
                LEFT JOIN (
                    SELECT conversation_id, MAX(created_at) AS last_msg_at
                    FROM messages
                    GROUP BY conversation_id
                ) m ON c.id = m.conversation_id
                WHERE c.human_takeover = 0
                  AND c.state IN ('CONTACTED', 'REMINDER_SENT')
                  AND COALESCE(m.last_msg_at, c.created_at) <= datetime('now', ?)
                """,
                (modifier,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_conversation_state(
        self,
        conv_id: str,
        state: ConvState,
        collected: Optional[ExtractedOutcome] = None,
        turn_count: Optional[int] = None,
        outcome_action: Optional[str] = None,
        handoff_reason: Optional[str] = None,
        handoff_summary: Optional[str] = None,
    ) -> None:
        resolved_at = (
            datetime.now(timezone.utc).isoformat()
            if state in (ConvState.RESOLVED, ConvState.OPTED_OUT, ConvState.CLOSED_POLITELY)
            else None
        )
        with self._lock:
            self.conn.execute(
                """
                UPDATE conversations
                SET state = ?,
                    collected_json = COALESCE(?, collected_json),
                    turn_count = COALESCE(?, turn_count),
                    outcome_action = COALESCE(?, outcome_action),
                    handoff_reason = COALESCE(?, handoff_reason),
                    handoff_summary = COALESCE(?, handoff_summary),
                    resolved_at = COALESCE(resolved_at, ?)
                WHERE id = ?
                """,
                (
                    state.value,
                    collected.model_dump_json() if collected else None,
                    turn_count,
                    outcome_action,
                    handoff_reason,
                    handoff_summary,
                    resolved_at,
                    conv_id,
                ),
            )
            self.conn.commit()

    def set_human_takeover(self, conv_id: str, active: bool = True) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE conversations SET human_takeover = ?, owner_id=NULL WHERE id = ?",
                (1 if active else 0, conv_id),
            )
            self.conn.commit()

    def add_message(self, conv_id: str, sender: str, text_masked: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO messages (conversation_id, sender, text_masked) VALUES (?, ?, ?)",
                (conv_id, sender, text_masked),
            )
            if sender == "agent":
                self.conn.execute("UPDATE conversations SET accepted_at=datetime('now') WHERE id=? AND accepted_at IS NULL",
                                  (conv_id,))
            self.conn.commit()

    def get_messages(self, conv_id: str, after: int = 0) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, sender, text_masked, created_at FROM messages WHERE conversation_id = ? AND id > ? ORDER BY id ASC",
            (conv_id, after),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_shipment_event(self, awb: str, event_type: str, detail: str, scope: str = "local") -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO shipment_events (awb, event_type, detail, scope) VALUES (?, ?, ?, ?)",
                (awb, event_type, detail, scope),
            )
            self.conn.commit()

    def get_timeline(self, awb: str, scope: str = "local") -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, awb, event_type, detail, created_at FROM shipment_events WHERE awb = ? AND scope = ? ORDER BY id ASC",
            (awb, scope),
        ).fetchall()
        return [dict(r) for r in rows]

    def begin_write(self, conv: dict, outcome: ExtractedOutcome, key: str, operation_id: str) -> bool:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """UPDATE conversations SET state='WRITING', write_key=?, proposal_id=?, collected_json=?
                   WHERE id=? AND state=? AND human_takeover=? AND owner_id IS ? AND verified_at IS NULL
                     AND (write_key IS NULL OR write_key=?)""",
                (key, operation_id, outcome.model_dump_json(), conv["id"], conv["state"], conv["human_takeover"], conv["owner_id"], key),
            )
            return cursor.rowcount == 1

    def finish_write(self, conv: dict, outcome: ExtractedOutcome, reply: str, status: str,
                     *, verified: bool, turn_count: int) -> bool:
        """Commit the receipt, workflow state and customer-visible reply as one transaction."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self.conn:
            current = self.get_conversation(conv["id"])
            suppressed = self.suppressed(current, self.snapshot(current))
            if current["verified_at"] or current["state"] not in ("WRITING", "OPTED_OUT", "HANDED_TO_OPS"):
                return False
            state = "OPTED_OUT" if suppressed else "RESOLVED"
            self.conn.execute(
                """UPDATE conversations SET state=?, outcome_action=?, collected_json=?, turn_count=?,
                   human_takeover=0, owner_id=NULL, resolved_at=COALESCE(resolved_at,?), verified_at=?, handoff_reason=NULL,
                   handoff_summary=NULL WHERE id=?""",
                (state, outcome.action.value, outcome.model_dump_json(), turn_count, now, now if verified else None, conv["id"]),
            )
            event = "TMS_WRITE" if verified else "LOCAL_SIM_WRITE"
            self.conn.execute(
                "INSERT INTO shipment_events (awb,event_type,detail,scope) VALUES (?,?,?,?)",
                (conv["awb"], f"{event}_{outcome.action.value.upper()}", status, conv["scope"]),
            )
            if reply and not suppressed:
                self.conn.execute("INSERT INTO messages (conversation_id,sender,text_masked) VALUES (?,'agent',?)",
                                  (conv["id"], reply))
            return not suppressed

    def record_delivery(self, conv: dict, status: str) -> None:
        if status not in ("delivered", "rto"):
            return
        with self._lock, self.conn:
            result = self.conn.execute(
                "UPDATE conversations SET delivery_status=? WHERE scope=? AND awb=? AND delivery_status IS NULL",
                (status, conv["scope"], conv["awb"]),
            )
            if result.rowcount:
                self.conn.execute("INSERT INTO shipment_events (awb,event_type,detail,scope) VALUES (?,?,?,?)",
                                  (conv["awb"], "DELIVERY_OUTCOME", status, conv["scope"]))

    def pending_writes(self, scope: str) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT * FROM conversations WHERE scope=? AND write_key IS NOT NULL AND verified_at IS NULL
               AND state IN ('WRITING','HANDED_TO_OPS','OPTED_OUT')""", (scope,)
        )]

    def pending_opt_outs(self, scope: str) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT c.* FROM conversations c JOIN suppressions s ON s.awb=c.awb AND s.scope=c.scope
               WHERE c.scope=? AND c.state='OPTED_OUT' AND NOT EXISTS (
                   SELECT 1 FROM shipment_events e WHERE e.awb=c.awb AND e.scope=c.scope
                       AND e.event_type='TMS_WRITE_OPT_OUT')""", (scope,)
        )]

    def awaiting_delivery(self, scope: str, limit: int = 5) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT * FROM conversations WHERE scope=? AND verified_at IS NOT NULL
               AND delivery_status IS NULL AND outcome_action IN ('reattempt','prepaid','address_update')
               ORDER BY COALESCE(last_checked, verified_at), id LIMIT ?""", (scope, limit)
        )]

    def get_idempotency_record(self, key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM idempotency_records WHERE idempotency_key = ?", (key,)
        ).fetchone()
        return dict(row) if row else None

    def save_idempotency_record(self, key: str, awb: str, action: str, payload_json: str) -> bool:
        with self._lock:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_records (idempotency_key, awb, action, payload_json, status)
                VALUES (?, ?, ?, ?, 'pending')
                """,
                (key, awb, action, payload_json),
            )
            self.conn.commit()
            return cursor.rowcount == 1

    def mark_idempotency_failed(self, key: str, status_code: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE idempotency_records SET status='failed', response_json=? WHERE idempotency_key=?",
                (json.dumps({"status_code": status_code}), key),
            )

    def mark_idempotency_done(self, key: str, response_json: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE idempotency_records SET status = 'done', response_json = ? WHERE idempotency_key = ?",
                (response_json, key),
            )
            self.conn.commit()

    @staticmethod
    def contact_hash(phone: str) -> str:
        digits = re.sub(r"[^0-9]", "", phone)
        if (len(digits) == 12 and digits.startswith("91")) or (len(digits) == 11 and digits.startswith("0")):
            digits = digits[-10:]
        return hashlib.sha256(digits.encode()).hexdigest() if digits else ""

    def set_opt_out(self, awb: str, phone: str = "", scope: str = "local") -> bool:
        with self._lock, self.conn:
            if self.is_opted_out(awb, phone, scope):
                return False
            contact = self.contact_hash(phone)
            self.conn.execute("INSERT INTO suppressions VALUES (?, ?, ?)", (scope, awb, contact))
            if contact:
                for row in self.conn.execute(
                    "SELECT id, snapshot FROM conversations WHERE scope=? AND snapshot IS NOT NULL", (scope,)
                ):
                    if self.contact_hash(json.loads(row["snapshot"])["customer"]["phone"]) == contact:
                        self.conn.execute("UPDATE conversations SET state='OPTED_OUT', human_takeover=0, owner_id=NULL WHERE id=?",
                                          (row["id"],))
            return True

    def is_opted_out(self, awb: str, phone: str = "", scope: str = "local") -> bool:
        contact = self.contact_hash(phone)
        row = self.conn.execute(
            "SELECT 1 FROM suppressions WHERE scope=? AND (awb=? OR (contact_hash<>'' AND contact_hash=?))",
            (scope, awb, contact),
        ).fetchone()
        if row or scope != "local":
            return bool(row)
        return bool(self.conn.execute(
            "SELECT 1 FROM opt_outs WHERE awb=? OR (phone_hash<>'' AND phone_hash=?)", (awb, contact)
        ).fetchone())

    def suppressed(self, conv: dict, ndr: NDREvent) -> bool:
        return conv["state"] == ConvState.OPTED_OUT.value or self.is_opted_out(
            ndr.awb, ndr.customer.phone, conv["scope"]
        )

    def record_llm_cost(self, conv_id: str, prompt_tokens: int, completion_tokens: int, cost_inr: float) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO llm_usage_costs (conversation_id, prompt_tokens, completion_tokens, cost_inr)
                VALUES (?, ?, ?, ?)
                """,
                (conv_id, prompt_tokens, completion_tokens, cost_inr),
            )
            self.conn.commit()

    def list_conversations(
        self,
        status: Optional[str] = None,
        reason_code: Optional[str] = None,
        language: Optional[str] = None,
        brand: Optional[str] = None,
        awb: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
        cursor: str | None = None,
        current_only: bool = True,
        sort: str = "urgency",
    ) -> list[dict[str, Any]]:
        query = """
            WITH queue AS (
                SELECT c.*, COALESCE(json_extract(c.snapshot,'$.attempt_number'),n.attempt_number) AS attempt_number,
                    COALESCE(json_extract(c.snapshot,'$.cod_amount'),n.cod_amount,0) AS cod_amount,
                    COALESCE(json_extract(c.snapshot,'$.ndr_at'),n.ndr_at) AS ndr_at,
                    datetime(COALESCE(json_extract(c.snapshot,'$.ndr_at'),n.ndr_at),'+30 minutes') AS deadline_at,
                    c.write_key IS NOT NULL AND c.verified_at IS NULL AS write_pending,
                    CASE WHEN c.state='AWAITING_CONFIRM' THEN json_extract(c.collected_json,'$.action') END AS proposed_action,
                    m.text_masked AS last_customer_message, m.id AS last_customer_id,
                    COALESCE((SELECT MAX(id) FROM messages WHERE conversation_id=c.id), 0) AS last_msg_id,
                    COALESCE(c.resolved_at, (SELECT MAX(created_at) FROM messages WHERE conversation_id=c.id), c.created_at) AS last_activity_at,
                    CASE WHEN c.write_key IS NOT NULL AND c.verified_at IS NULL THEN 4
                         WHEN c.state='HANDED_TO_OPS' THEN 3
                         WHEN c.state IN ('CONTACTED','COLLECTING','AWAITING_CONFIRM','REMINDER_SENT')
                              AND COALESCE(json_extract(c.snapshot,'$.attempt_number'),n.attempt_number)>=2 THEN 2
                         WHEN c.state IN ('CONTACTED','COLLECTING','AWAITING_CONFIRM','REMINDER_SENT') THEN 1
                         ELSE 0 END AS urgency_score
                FROM conversations c
                LEFT JOIN ndr_events n ON c.awb=n.awb
                LEFT JOIN messages m ON m.id=(SELECT MAX(id) FROM messages WHERE conversation_id=c.id AND sender='customer')
                WHERE 1=1
        """
        if current_only:
            query += """ AND c.rowid=(SELECT MAX(newer.rowid) FROM conversations newer
                                       WHERE newer.scope=c.scope AND newer.awb=c.awb)"""
        query += ") SELECT * FROM queue c WHERE 1=1"
        params: list[Any] = []
        if status:
            query += " AND c.state = ?"
            params.append(status)
        if reason_code:
            query += " AND c.reason_code = ?"
            params.append(reason_code)
        if language:
            query += " AND COALESCE(c.detected_language, c.last_language, c.language) = ?"
            params.append(language)
        if brand:
            query += " AND LOWER(c.brand) LIKE ?"
            params.append(f"%{brand.lower()}%")
        if awb:
            query += " AND instr(upper(c.awb), upper(?)) > 0"
            params.append(awb)
        if cursor:
            try:
                values = json.loads(base64.urlsafe_b64decode(cursor))
                if not isinstance(values, list) or len(values) != 4 or not all(isinstance(value, (int, float, str)) for value in values):
                    raise ValueError
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ValueError("Invalid queue cursor") from exc
            query += " AND (urgency_score, cod_amount, created_at, id) < (?,?,?,?)"
            params.extend(values)
            offset = 0
        if sort == "recent":
            query += " ORDER BY last_activity_at DESC, last_msg_id DESC, c.created_at DESC, c.id DESC LIMIT ? OFFSET ?"
        else:
            query += " ORDER BY urgency_score DESC, cod_amount DESC, created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self.conn.execute(query, params).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["language"] = d["last_language"] or d["language"]
            d["write_pending"] = bool(d["write_pending"])
            d["cursor"] = base64.urlsafe_b64encode(json.dumps(
                [d["urgency_score"], d["cod_amount"], d["created_at"], d["id"]]
            ).encode()).decode()
            for field in ("tms_api_key_ref", "snapshot", "chat_token_hash", "write_key", "scope", "collected_json"):
                d.pop(field, None)
            items.append(d)
        return items

    def count_slot_bookings(self, pincode: str, date_str: str, slot: str, scope: str = "local") -> int:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT c.collected_json, COALESCE(c.snapshot, n.payload_json) AS payload_json
                FROM conversations c
                LEFT JOIN ndr_events n ON c.awb = n.awb
                WHERE c.scope=? AND c.delivery_status IS NULL AND (
                    (c.verified_at IS NOT NULL AND c.outcome_action = 'reattempt')
                    OR (c.write_key IS NOT NULL AND c.verified_at IS NULL
                        AND json_extract(c.collected_json, '$.action')='reattempt')
                )
                """, (scope,)
            ).fetchall()
        count = 0
        for r in rows:
            try:
                out = ExtractedOutcome.model_validate_json(r["collected_json"])
                ndr = NDREvent.model_validate_json(r["payload_json"])
                eff_pin = out.pincode or ndr.address.pincode
                if eff_pin == pincode and out.date_str == date_str and out.slot and out.slot.value == slot:
                    count += 1
            except Exception:
                continue
        return count

    def get_dispatch_plan(self, pincode: Optional[str] = None, slot: Optional[str] = None,
                          scope: str | None = None) -> dict[str, Any]:
        """Group verified, actionable courier instructions by pin, slot and priority."""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT c.id AS conversation_id, c.awb, c.brand, c.outcome_action, c.collected_json, COALESCE(c.snapshot, n.payload_json) AS payload_json
                FROM conversations c
                LEFT JOIN ndr_events n ON c.awb = n.awb
                WHERE c.verified_at IS NOT NULL AND c.delivery_status IS NULL AND (? IS NULL OR c.scope = ?)
                  AND c.outcome_action IN ('reattempt', 'address_update')
                  AND c.rowid = (SELECT MAX(newer.rowid) FROM conversations newer
                                 WHERE newer.scope=c.scope AND newer.awb=c.awb)
                """, (scope, scope)
            ).fetchall()

        slot_order = {"morning": 0, "afternoon": 1, "evening": 2, "unscheduled": 3}
        tier_order = {"P0": 0, "P1": 1, "P2": 2}
        items: list[dict[str, Any]] = []

        for r in rows:
            try:
                out = ExtractedOutcome.model_validate_json(r["collected_json"])
                ndr = NDREvent.model_validate_json(r["payload_json"])
            except Exception:
                continue
            eff_pin = (out.pincode or ndr.address.pincode or "").strip()
            eff_slot = out.slot.value if out.slot else "unscheduled"
            if pincode and pincode.strip() and eff_pin != pincode.strip():
                continue
            if slot and slot.strip() and eff_slot != slot.strip().lower():
                continue

            prio = compute_dispatch_priority(ndr, out)
            landmark = (out.landmark or ndr.address.landmark or "").strip()
            items.append(
                {
                    "conversation_id": r["conversation_id"],
                    "awb": ndr.awb,
                    "brand": ndr.brand,
                    "customer_name": ndr.customer.name,
                    "pincode": eff_pin or "UNKNOWN",
                    "city": out.city or ndr.address.city,
                    "address": out.line1 or ndr.address.line1,
                    "landmark": landmark,
                    "date": out.date_str or "Next Run",
                    "slot": eff_slot,
                    "action": r["outcome_action"],
                    "attempt_number": ndr.attempt_number,
                    "cod_amount": 0.0 if out.action == GoldAction.PREPAID else ndr.cod_amount,
                    "priority_tier": prio["tier"],
                    "priority_score": prio["score"],
                    "priority_reasons": prio["reasons"],
                    "dispatch_tag": format_dispatch_note(ndr, out),
                }
            )

        items.sort(
            key=lambda x: (
                x["pincode"],
                slot_order.get(x["slot"], 9),
                tier_order.get(x["priority_tier"], 9),
                -x["priority_score"],
                x["landmark"],
            )
        )

        pincodes = sorted({it["pincode"] for it in items})
        return {
            "summary": {
                "total_rescued": len(items),
                "p0_count": sum(1 for it in items if it["priority_tier"] == "P0"),
                "p1_count": sum(1 for it in items if it["priority_tier"] == "P1"),
                "p2_count": sum(1 for it in items if it["priority_tier"] == "P2"),
                "pincodes": pincodes,
            },
            "items": items,
        }

    def get_metrics(self) -> dict[str, Any]:
        # Only real feed cases contribute to pilot metrics. Keep one row per enrolled shipment.
        rows = self.conn.execute("""
            SELECT scope, awb, MIN(COALESCE(datetime(json_extract(snapshot, '$.ndr_at')), created_at)) AS started,
                   MIN(verified_at) AS ended,
                   MAX(verified_at IS NOT NULL AND outcome_action IN ('reattempt','address_update','prepaid')) AS changed,
                   MAX(delivery_status='delivered') AS delivered,
                   MAX(delivery_status='rto') AS returned,
                   MAX(EXISTS(SELECT 1 FROM messages m WHERE m.conversation_id=c.id AND sender='customer')) AS replied
            FROM conversations c WHERE source='tms' GROUP BY scope, awb
        """).fetchall()
        total = len(rows)
        verified = sum(r["changed"] for r in rows)
        rescued = sum(bool(r["changed"] and r["delivered"]) for r in rows)
        mature = sum(bool(r["delivered"] or r["returned"]) for r in rows)
        times = [(datetime.fromisoformat(r["ended"]) - datetime.fromisoformat(r["started"]).replace(
            tzinfo=timezone.utc)).total_seconds() / 60 for r in rows if r["ended"]]
        cost = self.conn.execute("""
            SELECT COALESCE(SUM(l.cost_inr),0) FROM llm_usage_costs l
            JOIN conversations c ON c.id=l.conversation_id WHERE c.source='tms'
        """).fetchone()[0]
        return {
            "enrolled": total, "contacted": sum(r["replied"] for r in rows),
            "resolved": len(times), "verified_actions": verified, "pending_delivery": total - mature,
            "rescued": rescued, "rescued_pct": round(100 * rescued / mature, 1) if mature else None,
            "median_ttr_minutes": round(statistics.median(times), 2) if times else None,
            "rto_saved_inr": None, "total_cost_inr": round(cost, 2),
            "cost_per_rescue_inr": None,
            "model_cost_per_rescue_inr": round(cost / rescued, 2) if rescued else None,
        }

    def get_brand_config(self, brand: str) -> BrandConfig:
        row = self.conn.execute("SELECT * FROM brand_configs WHERE brand = ?", (brand,)).fetchone()
        if not row:
            return BrandConfig(brand=brand)
        extra = json.loads(row["languages_json"])
        rto_cost = 175.0
        if isinstance(extra, dict):
            langs = extra.get("languages", ["en", "hi", "hinglish", "ta"])
            rto_cost = float(extra.get("rto_freight_cost_inr", 175.0))
        else:
            langs = extra
        return BrandConfig(
            brand=row["brand"],
            tone=row["tone"],
            rto_freight_cost_inr=rto_cost,
            allowed_actions=json.loads(row["allowed_actions_json"]),
            languages=langs,
        )

    def upsert_brand_config(self, cfg: BrandConfig) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO brand_configs (brand, tone, allowed_actions_json, languages_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(brand) DO UPDATE SET
                    tone=excluded.tone,
                    allowed_actions_json=excluded.allowed_actions_json,
                    languages_json=excluded.languages_json,
                    updated_at=datetime('now')
                """,
                (
                    cfg.brand,
                    cfg.tone,
                    json.dumps([a.value for a in cfg.allowed_actions]),
                    json.dumps(
                        {
                            "languages": [l.value for l in cfg.languages],
                            "rto_freight_cost_inr": cfg.rto_freight_cost_inr,
                        }
                    ),
                ),
            )
            self.conn.commit()
