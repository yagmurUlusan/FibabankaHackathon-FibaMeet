"""Draft handoffs created after an action passes the approval gate."""
from urllib.parse import parse_qs, urlsplit

from app import execution
from app.models import ActionItem


def _item(kind: str, fields: dict[str, str], **overrides) -> ActionItem:
    values = {
        "id": "item-1",
        "meeting_id": "meeting-1",
        "text": "Follow up",
        "evidence_ids": [1],
        "extraction_conf": 0.9,
        "kind": kind,
        "content_fields": fields,
        "idempotency_key": f"meeting-1:{kind}:follow-up",
    }
    values.update(overrides)
    return ActionItem(**values)


def test_email_handoff_prefills_default_mail_application():
    item = _item("email", {
        "to": "team@example.com",
        "cc": "owner@example.com",
        "subject": "Risk review & next steps",
        "message": "Hello team,\n\nPlease review before Friday.",
    })

    payload = execution._build_payload(item)
    handoff = execution._build_handoff(item, payload)
    parsed = urlsplit(handoff["uri"])
    query = parse_qs(parsed.query)

    assert handoff["method"] == "uri"
    assert parsed.scheme == "mailto"
    assert parsed.path == "team@example.com"
    assert query == {
        "cc": ["owner@example.com"],
        "subject": ["Risk review & next steps"],
        "body": ["Hello team,\n\nPlease review before Friday."],
    }


def test_calendar_handoff_builds_importable_all_day_event():
    item = _item("calendar_event", {
        "title": "Credit committee, Q3",
        "when": "2026-07-24",
        "guests": "owner@example.com, committee@example.com",
        "location": "Board room; floor 4",
        "description": "Review risks\nand vote.",
    })

    payload = execution._build_payload(item)
    handoff = execution._build_handoff(item, payload)
    content = handoff["content"]

    assert handoff["method"] == "calendar_file"
    assert handoff["filename"].endswith(".ics")
    assert "BEGIN:VCALENDAR\r\n" in content
    assert "DTSTART;VALUE=DATE:20260724\r\n" in content
    assert "DTEND;VALUE=DATE:20260725\r\n" in content
    assert "SUMMARY:Credit committee\\, Q3\r\n" in content
    assert "LOCATION:Board room\\; floor 4\r\n" in content
    assert "DESCRIPTION:Review risks\\nand vote.\r\n" in content
    assert "ATTENDEE:mailto:owner@example.com\r\n" in content
    assert content.endswith("END:VCALENDAR\r\n")


def test_calendar_handoff_normalizes_offset_datetimes_to_utc():
    item = _item("calendar_event", {
        "title": "Vote",
        "start": "2026-07-24T15:30:00+03:00",
        "end": "2026-07-24T16:15:00+03:00",
    })

    payload = execution._build_payload(item)
    content = execution._build_handoff(item, payload)["content"]

    assert "DTSTART:20260724T123000Z" in content
    assert "DTEND:20260724T131500Z" in content


def test_calendar_handoff_requires_machine_readable_date():
    item = _item("calendar_event", {"title": "Vote", "when": "next Friday"})
    payload = execution._build_payload(item)

    handoff = execution._build_handoff(item, payload)

    assert handoff["method"] == "unavailable"
    assert "ISO date" in handoff["reason"]


def test_calendar_uses_resolved_due_date_when_template_date_is_natural_language():
    item = _item(
        "calendar_event",
        {"title": "Vote", "when": "next Friday"},
        due_resolved="2026-07-24",
    )

    payload = execution._build_payload(item)
    handoff = execution._build_handoff(item, payload)

    assert payload["date"] == "2026-07-24"
    assert "DTSTART;VALUE=DATE:20260724" in handoff["content"]
