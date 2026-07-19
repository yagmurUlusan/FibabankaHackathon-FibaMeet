"""Persistence (SQLite) + append-only audit log + cross-meeting decision ledger.

SQLite keeps the MVP dependency-free. JSON columns hold nested structures;
the audit table is insert-only by convention (no update/delete paths exist).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from . import config
from .models import (ActionItem, AuditEvent, ExtractedDecision, Meeting,
                     MeetingMemoryItem, TranscriptUnit)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings   (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS units      (meeting_id TEXT, id INTEGER, data TEXT NOT NULL,
                                       PRIMARY KEY (meeting_id, id));
CREATE TABLE IF NOT EXISTS decisions  (id TEXT PRIMARY KEY, meeting_id TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actions    (id TEXT PRIMARY KEY, meeting_id TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_items (id TEXT PRIMARY KEY, meeting_id TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_log  (id TEXT PRIMARY KEY, item_id TEXT, ts TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger     (id TEXT PRIMARY KEY, meeting_id TEXT, decided_on TEXT,
                                       status TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS executions (idempotency_key TEXT PRIMARY KEY, item_id TEXT,
                                       ts TEXT, payload TEXT);
"""


def _conn() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH)
    conn.executescript(_SCHEMA)
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# ------------------------------------------------------------------- meetings
def save_meeting(m: Meeting) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO meetings VALUES (?,?)",
                  (m.id, m.model_dump_json()))


def get_meeting(meeting_id: str) -> Meeting | None:
    with _conn() as c:
        row = c.execute("SELECT data FROM meetings WHERE id=?", (meeting_id,)).fetchone()
    return Meeting.model_validate_json(row[0]) if row else None


def get_meetings() -> list[Meeting]:
    with _conn() as c:
        rows = c.execute("SELECT data FROM meetings").fetchall()
    meetings = [Meeting.model_validate_json(r[0]) for r in rows]
    return sorted(meetings, key=lambda m: (m.meeting_date, m.created_at), reverse=True)


def delete_meeting(meeting_id: str) -> None:
    with _conn() as c:
        action_rows = c.execute(
            "SELECT id FROM actions WHERE meeting_id=?", (meeting_id,)
        ).fetchall()
        action_ids = [row[0] for row in action_rows]
        memory_ids = [row[0] for row in c.execute(
            "SELECT id FROM memory_items WHERE meeting_id=?", (meeting_id,)
        ).fetchall()]
        audited_ids = action_ids + memory_ids
        if audited_ids:
            placeholders = ",".join("?" for _ in audited_ids)
            c.execute(
                f"DELETE FROM audit_log WHERE item_id IN ({placeholders})",
                audited_ids,
            )
        if action_ids:
            placeholders = ",".join("?" for _ in action_ids)
            c.execute(
                f"DELETE FROM executions WHERE item_id IN ({placeholders})",
                action_ids,
            )
        c.execute("DELETE FROM units WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM decisions WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM actions WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM memory_items WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM ledger WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))


# ---------------------------------------------------------------------- units
def save_units(meeting_id: str, units: list[TranscriptUnit]) -> None:
    with _conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO units VALUES (?,?,?)",
            [(meeting_id, u.id, u.model_dump_json()) for u in units],
        )


def get_units(meeting_id: str) -> list[TranscriptUnit]:
    with _conn() as c:
        rows = c.execute(
            "SELECT data FROM units WHERE meeting_id=? ORDER BY id", (meeting_id,)
        ).fetchall()
    return [TranscriptUnit.model_validate_json(r[0]) for r in rows]


# --------------------------------------------------------- decisions / actions
def save_decision(d: ExtractedDecision) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO decisions VALUES (?,?,?)",
                  (d.id, d.meeting_id, d.model_dump_json()))


def get_decisions(meeting_id: str) -> list[ExtractedDecision]:
    with _conn() as c:
        rows = c.execute("SELECT data FROM decisions WHERE meeting_id=?",
                         (meeting_id,)).fetchall()
    return [ExtractedDecision.model_validate_json(r[0]) for r in rows]


def save_action(a: ActionItem) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO actions VALUES (?,?,?)",
                  (a.id, a.meeting_id, a.model_dump_json()))


def get_action(action_id: str) -> ActionItem | None:
    with _conn() as c:
        row = c.execute("SELECT data FROM actions WHERE id=?", (action_id,)).fetchone()
    return ActionItem.model_validate_json(row[0]) if row else None


def get_actions(meeting_id: str) -> list[ActionItem]:
    with _conn() as c:
        rows = c.execute("SELECT data FROM actions WHERE meeting_id=?",
                         (meeting_id,)).fetchall()
    return [ActionItem.model_validate_json(r[0]) for r in rows]


def get_all_actions() -> list[ActionItem]:
    with _conn() as c:
        rows = c.execute("SELECT data FROM actions").fetchall()
    return [ActionItem.model_validate_json(r[0]) for r in rows]


# ------------------------------------------------------------ meeting memory
def save_memory_item(item: MeetingMemoryItem) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO memory_items VALUES (?,?,?)",
                  (item.id, item.meeting_id, item.model_dump_json()))


def get_memory_item(item_id: str) -> MeetingMemoryItem | None:
    with _conn() as c:
        row = c.execute(
            "SELECT data FROM memory_items WHERE id=?", (item_id,)
        ).fetchone()
    return MeetingMemoryItem.model_validate_json(row[0]) if row else None


def get_memory_items(meeting_id: str | None = None) -> list[MeetingMemoryItem]:
    query, args = "SELECT data FROM memory_items", ()
    if meeting_id:
        query, args = query + " WHERE meeting_id=?", (meeting_id,)
    with _conn() as c:
        rows = c.execute(query, args).fetchall()
    items = [MeetingMemoryItem.model_validate_json(row[0]) for row in rows]
    return sorted(items, key=lambda item: (item.updated_at, item.created_at), reverse=True)


def clear_analysis(meeting_id: str) -> None:
    """Remove derived decisions/actions before retrying a failed analysis."""
    with _conn() as c:
        action_ids = [
            row[0]
            for row in c.execute(
                "SELECT id FROM actions WHERE meeting_id=?", (meeting_id,)
            ).fetchall()
        ]
        memory_ids = [row[0] for row in c.execute(
            "SELECT id FROM memory_items WHERE meeting_id=?", (meeting_id,)
        ).fetchall()]
        audited_ids = action_ids + memory_ids
        if audited_ids:
            placeholders = ",".join("?" for _ in audited_ids)
            c.execute(f"DELETE FROM audit_log WHERE item_id IN ({placeholders})", audited_ids)
        if action_ids:
            placeholders = ",".join("?" for _ in action_ids)
            c.execute(f"DELETE FROM executions WHERE item_id IN ({placeholders})", action_ids)
        c.execute("DELETE FROM decisions WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM actions WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM memory_items WHERE meeting_id=?", (meeting_id,))
        c.execute("DELETE FROM ledger WHERE meeting_id=?", (meeting_id,))


# ------------------------------------------------------------------ audit log
def audit(item_id: str, actor: str, from_state: str, to_state: str,
          payload: dict | None = None) -> AuditEvent:
    ev = AuditEvent(id=new_id(), item_id=item_id, actor=actor,
                    from_state=from_state, to_state=to_state,
                    payload=payload or {}, ts=now_iso())
    with _conn() as c:
        c.execute("INSERT INTO audit_log VALUES (?,?,?,?)",
                  (ev.id, ev.item_id, ev.ts, ev.model_dump_json()))
    return ev


def get_audit(item_id: str | None = None) -> list[AuditEvent]:
    q, args = "SELECT data FROM audit_log", ()
    if item_id:
        q, args = q + " WHERE item_id=?", (item_id,)
    with _conn() as c:
        rows = c.execute(q + " ORDER BY ts", args).fetchall()
    return [AuditEvent.model_validate_json(r[0]) for r in rows]


# ------------------------------------------------ decision ledger (cross-meeting)
def ledger_add(meeting_id: str, decided_on: str, text: str,
               status: str = "open", entry_id: str | None = None) -> str:
    entry_id = entry_id or new_id()
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO ledger VALUES (?,?,?,?,?)",
                  (entry_id, meeting_id, decided_on, status, text))
    return entry_id


def ledger_open_entries() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, meeting_id, decided_on, status, text FROM ledger "
            "WHERE status='open'"
        ).fetchall()
    return [dict(zip(("id", "meeting_id", "decided_on", "status", "text"), r))
            for r in rows]


# --------------------------------------------------------- idempotent execution
def execution_exists(key: str) -> bool:
    with _conn() as c:
        return c.execute("SELECT 1 FROM executions WHERE idempotency_key=?",
                         (key,)).fetchone() is not None


def record_execution(key: str, item_id: str, payload: dict) -> None:
    with _conn() as c:
        c.execute("INSERT INTO executions VALUES (?,?,?,?)",
                  (key, item_id, now_iso(), json.dumps(payload, ensure_ascii=False)))


def get_executions(limit: int = 20) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT item_id, ts, payload FROM executions ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"item_id": item_id, "ts": ts, "payload": json.loads(payload)}
        for item_id, ts, payload in rows
    ]
