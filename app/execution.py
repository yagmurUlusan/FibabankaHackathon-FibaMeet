"""Stage 9 — Approved action execution (design §3, stage 9).

Execution rules:
- draft, don't send: emails are drafted for a human to send; calendar events
  are payloads a human approved. Nothing leaves the system autonomously.
- idempotency: each action's key guarantees re-processing a meeting can
  never double-create.
- every execution is audited.

For the local product the executor also returns a browser handoff. Email uses
the operating system's registered ``mailto`` handler. Calendar uses an RFC
5545 file, which the browser hands to the user's calendar application. The
handoff is returned only after the approval state transition succeeds.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from urllib.parse import quote, urlencode

from . import db
from .models import ActionItem, ItemState, assert_transition


def execute(item: ActionItem, actor: str) -> dict:
    if db.execution_exists(item.idempotency_key):
        return {"status": "skipped", "reason": "already_executed",
                "idempotency_key": item.idempotency_key}

    assert_transition(item.state, ItemState.QUEUED)

    payload = _build_payload(item)
    handoff = _build_handoff(item, payload)
    if handoff and handoff.get("method") == "unavailable":
        raise ValueError(handoff["reason"])
    db.record_execution(item.idempotency_key, item.id, payload)

    db.audit(item.id, actor, item.state.value, ItemState.QUEUED.value, payload)
    item.state = ItemState.QUEUED
    db.audit(item.id, "executor", ItemState.QUEUED.value,
             ItemState.EXECUTED.value, {"draft_only": True})
    item.state = ItemState.EXECUTED
    db.save_action(item)
    return {
        "status": "executed",
        "payload": payload,
        "handoff": handoff,
    }


def _build_payload(item: ActionItem) -> dict:
    fields = item.content_fields
    if item.kind == "calendar_event":
        proposed_date = fields.get("start") or fields.get("when")
        # Prefer the user's richer date-time, but fall back to the deterministic
        # due-date resolver when an LLM supplied natural-language calendar text.
        calendar_date = (proposed_date if _parse_calendar_value(proposed_date)
                         else item.due_resolved or proposed_date)
        return {
            "type": "calendar_event_draft",
            "summary": fields.get("title") or item.text,
            "attendee": fields.get("guests") or item.owner_resolved,
            "date": calendar_date,
            "end": fields.get("end"),
            "location": fields.get("location"),
            "description": fields.get("description") or (
                f"Toplantıdan çıkarılan aksiyon (item {item.id})."),
        }
    if item.kind == "email":
        return {
            "type": "email_draft",          # draft only — a human clicks send
            "to": fields.get("to") or item.owner_resolved,
            "cc": fields.get("cc"),
            "bcc": fields.get("bcc"),
            "subject": fields.get("subject") or f"Aksiyon: {item.text}",
            "body": fields.get("message") or fields.get("body") or (
                f"Merhaba {item.owner_resolved or ''},\n\n"
                f"Toplantıda atanan aksiyon: {item.text}\n"
                f"Son tarih: {item.due_resolved or 'belirtilmedi'}\n\n"
                "Bu taslak onaylanmış bir toplantı aksiyonundan oluşturuldu."),
        }
    if item.kind == "memory":
        return {
            "type": "memory_write_draft",
            "note": fields.get("note") or item.text,
            "resurface_in": fields.get("resurface_in") or item.due_resolved,
        }
    return {
        "type": "task_draft",
        "title": fields.get("title") or item.text,
        "assignee": fields.get("owner") or item.owner_resolved,
        "due": fields.get("due") or item.due_resolved,
    }


def _build_handoff(item: ActionItem, payload: dict) -> dict | None:
    """Build a client-safe OS handoff without performing the action itself."""
    if payload["type"] == "email_draft":
        return {
            "method": "uri",
            "uri": _mailto_uri(payload),
            "label": "Open email draft",
        }
    if payload["type"] == "calendar_event_draft":
        calendar = _calendar_file(item, payload)
        if calendar is None:
            return {
                "method": "unavailable",
                "reason": "Add an ISO date or date-time before opening the calendar draft.",
            }
        return calendar
    return None


def _mailto_uri(payload: dict) -> str:
    recipient = str(payload.get("to") or "").replace("\r", "").replace("\n", "")
    query = {
        key: str(payload.get(key) or "")
        for key in ("cc", "bcc", "subject", "body")
        if payload.get(key)
    }
    encoded_query = urlencode(query, quote_via=quote)
    uri = f"mailto:{quote(recipient, safe='@,;+')}"
    return f"{uri}?{encoded_query}" if encoded_query else uri


def _calendar_file(item: ActionItem, payload: dict) -> dict | None:
    timing = _calendar_timing(payload.get("date"), payload.get("end"))
    if timing is None:
        return None

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    uid = re.sub(r"[^A-Za-z0-9._-]", "-", item.idempotency_key or item.id)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Decision-to-Action Copilot//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid}@decision-to-action-copilot",
        f"DTSTAMP:{stamp}",
        *timing,
        f"SUMMARY:{_ics_text(payload.get('summary'))}",
    ]
    if payload.get("description"):
        lines.append(f"DESCRIPTION:{_ics_text(payload['description'])}")
    if payload.get("location"):
        lines.append(f"LOCATION:{_ics_text(payload['location'])}")
    for email in _email_addresses(payload.get("attendee")):
        lines.append(f"ATTENDEE:mailto:{email}")
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])

    filename_base = re.sub(r"[^\w.-]+", "-", str(payload.get("summary") or "event"),
                           flags=re.UNICODE).strip("-.")[:80] or "event"
    return {
        "method": "calendar_file",
        "mime_type": "text/calendar;charset=utf-8",
        "filename": f"{filename_base}.ics",
        "content": "\r\n".join(lines),
        "label": "Open calendar draft",
    }


def _calendar_timing(start_value: object, end_value: object) -> list[str] | None:
    start = _parse_calendar_value(start_value)
    if start is None:
        return None
    end = _parse_calendar_value(end_value) if end_value else None

    if isinstance(start, date) and not isinstance(start, datetime):
        end_date = end if isinstance(end, date) and not isinstance(end, datetime) else None
        if end_date is None or end_date <= start:
            end_date = start + timedelta(days=1)
        return [
            f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}",
        ]

    if not isinstance(start, datetime):
        return None
    end_time = end if isinstance(end, datetime) else start + timedelta(hours=1)
    if (end_time.tzinfo is None) != (start.tzinfo is None):
        end_time = start + timedelta(hours=1)
    if end_time <= start:
        end_time = start + timedelta(hours=1)
    return [f"DTSTART:{_ics_datetime(start)}", f"DTEND:{_ics_datetime(end_time)}"]


def _parse_calendar_value(value: object) -> date | datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            return date.fromisoformat(raw)
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _ics_datetime(value: datetime) -> str:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return value.strftime("%Y%m%dT%H%M%S")


def _ics_text(value: object) -> str:
    return (str(value or "").replace("\\", "\\\\").replace("\r", "")
            .replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;"))


def _email_addresses(value: object) -> list[str]:
    candidates = re.split(r"[,;\s]+", str(value or ""))
    return [candidate for candidate in candidates
            if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", candidate)]
