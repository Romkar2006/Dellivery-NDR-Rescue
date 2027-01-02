"""SQLite WAL-mode database connection and schema initialization."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = os.getenv("DATABASE_PATH", "./ndr_rescue.db")


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or os.getenv("DATABASE_PATH", DEFAULT_DB_PATH)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ndr_events (
            awb TEXT PRIMARY KEY,
            brand TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            attempt_number INTEGER NOT NULL DEFAULT 1,
            cod_amount REAL NOT NULL DEFAULT 0.0,
            is_cod INTEGER NOT NULL DEFAULT 1,
            preferred_language TEXT,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            ndr_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            awb TEXT NOT NULL,
            brand TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            language TEXT NOT NULL DEFAULT 'en',
            state TEXT NOT NULL DEFAULT 'NEW',
            human_takeover INTEGER NOT NULL DEFAULT 0,
            turn_count INTEGER NOT NULL DEFAULT 0,
            collected_json TEXT NOT NULL DEFAULT '{}',
            outcome_action TEXT,
            tms_api_key_ref TEXT,
            handoff_reason TEXT,
            handoff_summary TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            resolved_at TEXT
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            text_masked TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (conversation_id) REFERENCES conversations(id)
        );

        CREATE TABLE IF NOT EXISTS shipment_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            awb TEXT NOT NULL,
            event_type TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS idempotency_records (
            idempotency_key TEXT PRIMARY KEY,
            awb TEXT NOT NULL,
            action TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            response_json TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS opt_outs (
            awb TEXT PRIMARY KEY,
            phone_hash TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS brand_configs (
            brand TEXT PRIMARY KEY,
            tone TEXT NOT NULL,
            allowed_actions_json TEXT NOT NULL,
            languages_json TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS llm_usage_costs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cost_inr REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    # Keep existing pilot databases usable across restarts.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
    for name, definition in {
        "scope": "TEXT NOT NULL DEFAULT 'local'",
        "source": "TEXT NOT NULL DEFAULT 'legacy'",
        "event_id": "TEXT",
        "snapshot": "TEXT",
        "proposal_id": "TEXT",
        "write_key": "TEXT",
        "verified_at": "TEXT",
        "delivery_status": "TEXT",
        "last_checked": "TEXT",
        "chat_token_hash": "TEXT",
        "previous_state": "TEXT",
        "last_language": "TEXT",
        "owner_id": "TEXT",
        "reviewed_customer_id": "INTEGER",
        "accepted_at": "TEXT",
        "delivered_at": "TEXT",
        "detected_language": "TEXT",
    }.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE conversations ADD COLUMN {name} {definition}")
    conn.execute("UPDATE conversations SET tms_api_key_ref=NULL WHERE tms_api_key_ref IS NOT NULL")
    if "scope" not in {row[1] for row in conn.execute("PRAGMA table_info(shipment_events)")}:
        conn.execute("ALTER TABLE shipment_events ADD COLUMN scope TEXT NOT NULL DEFAULT 'local'")
    conn.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_case_per_event ON conversations(scope, awb, event_id);
        CREATE INDEX IF NOT EXISTS conversations_by_awb ON conversations(scope, awb);
        CREATE TABLE IF NOT EXISTS suppressions (
            scope TEXT NOT NULL, awb TEXT NOT NULL, contact_hash TEXT NOT NULL,
            PRIMARY KEY(scope, awb)
        );
        CREATE INDEX IF NOT EXISTS suppression_by_contact ON suppressions(scope, contact_hash);
        CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages(conversation_id, sender, id);
        CREATE TABLE IF NOT EXISTS feed_health (
            scope TEXT PRIMARY KEY, last_complete_at TEXT, degraded INTEGER NOT NULL DEFAULT 0,
            remaining INTEGER NOT NULL DEFAULT 0, oldest_pending_at TEXT
        );
        CREATE TABLE IF NOT EXISTS feed_cursor (
            scope TEXT PRIMARY KEY, page INTEGER NOT NULL, offset INTEGER NOT NULL
        );
    """)
    conn.commit()
