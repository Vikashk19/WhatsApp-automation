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
