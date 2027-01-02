"""Lightweight SQLite store for WhatsApp conversations, transcripts, deduplication, and leads."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    wa_id TEXT PRIMARY KEY,
                    profile_name TEXT,
                    previous_interaction_id TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    language TEXT NOT NULL DEFAULT '',
                    service_type TEXT NOT NULL DEFAULT '',
                    q_index INTEGER NOT NULL DEFAULT 0,
                    answers_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    wa_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wa_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wa_id TEXT NOT NULL,
                    profile_name TEXT,
                    summary_json TEXT NOT NULL,
                    transcript TEXT NOT NULL DEFAULT '',
                    sheet_sent INTEGER NOT NULL DEFAULT 0,
                    email_sent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS suppressions (
                    phone TEXT PRIMARY KEY,
                    reason TEXT NOT NULL DEFAULT 'user_stop',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    template_name TEXT NOT NULL,
                    language_code TEXT NOT NULL,
                    total_contacts INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS campaign_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    meta_message_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            # Migrate older leads table if created before Google Sheets support.
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(leads)").fetchall()
            }
            if "transcript" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN transcript TEXT NOT NULL DEFAULT ''")
            if "sheet_sent" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN sheet_sent INTEGER NOT NULL DEFAULT 0")
            scols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "language" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN language TEXT NOT NULL DEFAULT ''")
            if "service_type" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN service_type TEXT NOT NULL DEFAULT ''")
            if "q_index" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN q_index INTEGER NOT NULL DEFAULT 0")
            if "answers_json" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN answers_json TEXT NOT NULL DEFAULT '{}'")

    def mark_message_seen(self, message_id: str, wa_id: str) -> bool:
        """Return True if this message_id is new, False if already processed."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages (message_id, wa_id, created_at)
                VALUES (?, ?, ?)
                """,
                (message_id, wa_id, _utc_now()),
            )
            return cur.rowcount == 1

    def append_message(self, wa_id: str, role: str, content: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (wa_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (wa_id, role, content, _utc_now()),
            )

    def get_transcript(self, wa_id: str, limit: int = 100) -> str:
        """Return a readable conversation transcript for the current session."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at
                FROM (
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE wa_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (wa_id, limit),
            ).fetchall()
        lines: list[str] = []
        for row in rows:
            speaker = "Client" if row["role"] == "user" else "Solvr Tech Bot"
            lines.append(f"{speaker}: {row['content']}")
        return "\n".join(lines)

    def clear_messages(self, wa_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE wa_id = ?", (wa_id,))

    def get_session(self, wa_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE wa_id = ?", (wa_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_session(
        self,
        wa_id: str,
        profile_name: str | None,
        previous_interaction_id: str | None,
        status: str = "active",
        language: str | None = None,
        service_type: str | None = None,
        q_index: int | None = None,
        answers_json: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    wa_id, profile_name, previous_interaction_id, status,
                    language, service_type, q_index, answers_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(wa_id) DO UPDATE SET
                    profile_name = COALESCE(excluded.profile_name, sessions.profile_name),
                    previous_interaction_id = excluded.previous_interaction_id,
                    status = excluded.status,
                    language = CASE WHEN ? IS NOT NULL THEN excluded.language ELSE sessions.language END,
                    service_type = CASE WHEN ? IS NOT NULL THEN excluded.service_type ELSE sessions.service_type END,
                    q_index = CASE WHEN ? IS NOT NULL THEN excluded.q_index ELSE sessions.q_index END,
                    answers_json = CASE WHEN ? IS NOT NULL THEN excluded.answers_json ELSE sessions.answers_json END,
                    updated_at = excluded.updated_at
                """,
                (
                    wa_id,
                    profile_name,
                    previous_interaction_id,
                    status,
                    language or "",
                    service_type or "",
                    q_index if q_index is not None else 0,
                    answers_json if answers_json is not None else "{}",
                    _utc_now(),
                    language,
                    service_type,
                    q_index,
                    answers_json,
                ),
            )

    def reset_session(self, wa_id: str, profile_name: str | None = None) -> None:
        self.clear_messages(wa_id)
        self.upsert_session(
            wa_id=wa_id,
            profile_name=profile_name,
            previous_interaction_id=None,
            status="active",
            language="",
            service_type="",
            q_index=0,
            answers_json="{}",
        )

    def save_lead(
        self,
        wa_id: str,
        profile_name: str | None,
        summary: dict[str, Any],
        transcript: str = "",
        sheet_sent: bool = False,
        email_sent: bool = False,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO leads (wa_id, profile_name, summary_json, transcript, sheet_sent, email_sent, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wa_id,
                    profile_name,
                    json.dumps(summary, ensure_ascii=False),
                    transcript,
                    1 if sheet_sent else 0,
                    1 if email_sent else 0,
                    _utc_now(),
                ),
            )
            return int(cur.lastrowid)

    def update_lead_delivery(
        self, lead_id: int, sheet_sent: bool, email_sent: bool
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE leads SET sheet_sent = ?, email_sent = ? WHERE id = ?",
                (1 if sheet_sent else 0, 1 if email_sent else 0, lead_id),
            )

    def list_leads(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["summary"] = json.loads(item.pop("summary_json"))
                item["sheet_sent"] = bool(item["sheet_sent"])
                item["email_sent"] = bool(item["email_sent"])
                out.append(item)
            return out

    # --- Marketing suppressions (STOP / opt-out) & campaign tracking ---

    @staticmethod
    def _norm_phone(phone: str) -> str:
        return "".join(ch for ch in str(phone or "") if ch.isdigit())

    def add_suppression(self, phone: str, reason: str = "user_stop") -> None:
        digits = self._norm_phone(phone)
        if not digits:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO suppressions (phone, reason, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (digits, reason, _utc_now()),
            )

    def remove_suppression(self, phone: str) -> None:
        digits = self._norm_phone(phone)
        with self._connect() as conn:
            conn.execute("DELETE FROM suppressions WHERE phone = ?", (digits,))

    def is_suppressed(self, phone: str) -> bool:
        digits = self._norm_phone(phone)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM suppressions WHERE phone = ?", (digits,)
            ).fetchone()
            return row is not None

    def list_suppressions(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM suppressions ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def create_campaign(
        self,
        campaign_id: str,
        name: str,
        template_name: str,
        language_code: str,
        total_contacts: int,
        status: str = "running",
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO campaigns (
                    id, name, template_name, language_code,
                    total_contacts, sent_count, failed_count, skipped_count,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?)
                """,
                (campaign_id, name, template_name, language_code, total_contacts, status, now, now),
            )

    def log_campaign_message(
        self,
        campaign_id: str,
        phone: str,
        name: str,
        status: str,
        meta_message_id: str = "",
        error: str = "",
    ) -> None:
        digits = self._norm_phone(phone)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO campaign_messages (
                    campaign_id, phone, name, status, meta_message_id, error, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (campaign_id, digits, name, status, meta_message_id, error, _utc_now()),
            )
            if status == "sent":
                conn.execute(
                    "UPDATE campaigns SET sent_count = sent_count + 1, updated_at = ? WHERE id = ?",
                    (_utc_now(), campaign_id),
                )
            elif status == "failed":
                conn.execute(
                    "UPDATE campaigns SET failed_count = failed_count + 1, updated_at = ? WHERE id = ?",
                    (_utc_now(), campaign_id),
                )
            elif status.startswith("skipped"):
                conn.execute(
                    "UPDATE campaigns SET skipped_count = skipped_count + 1, updated_at = ? WHERE id = ?",
                    (_utc_now(), campaign_id),
                )

    def finish_campaign(self, campaign_id: str, status: str = "completed") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (status, _utc_now(), campaign_id),
            )

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            msgs = conn.execute(
                "SELECT phone, name, status, meta_message_id, error, created_at "
                "FROM campaign_messages WHERE campaign_id = ? ORDER BY id DESC LIMIT 200",
                (campaign_id,),
            ).fetchall()
            item["recent_messages"] = [dict(m) for m in msgs]
            return item

    def list_campaigns(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaigns ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def count_marketing_sent_last_24h(self) -> int:
        from datetime import timedelta

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM campaign_messages WHERE status = 'sent' AND created_at >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0
