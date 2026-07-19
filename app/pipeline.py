"""Pipeline orchestrator: runs a meeting through stages 2 -> 7.

transcribe -> build evidence units -> (speaker map applied at read time)
-> LLM extraction chain -> deterministic validation -> confidence scoring
-> items land in PENDING_REVIEW for the human gate.

In production this runs on a GPU worker pulled from a queue; for the MVP a
FastAPI background task is the queue.
"""
from __future__ import annotations

import json
from datetime import date

from . import config, db, evidence, intelligence, transcription, validation
from .models import (ActionItem, ExtractedDecision, ItemState,
                     MeetingMemoryItem)


def process_meeting(meeting_id: str) -> None:
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        return
    try:
        meeting.status = "processing"
        db.save_meeting(meeting)

        # Stage 2: audio is transcribed; uploaded text bypasses ASR entirely.
        if meeting.source_kind == "text":
            if not meeting.transcript_path:
                raise ValueError("Text source is missing.")
            segments = transcription.transcript_file(meeting.transcript_path)
        else:
            if not meeting.audio_path and meeting.source_kind == "audio":
                raise ValueError("Audio source is missing.")
            segments = transcription.transcribe(meeting.audio_path or "")

        # Stage 3: evidence-ID map
        units = evidence.build_units(segments)
        db.save_units(meeting_id, units)
        meeting.status = "transcribed"
        db.save_meeting(meeting)

        _analyze_units(meeting, units)
    except Exception as exc:  # surface failures on the meeting record
        has_transcript = bool(db.get_units(meeting_id))
        prefix = "analysis_failed" if has_transcript else "failed"
        meeting.status = f"{prefix}: {exc}"
        db.save_meeting(meeting)
        raise


def retry_meeting(meeting_id: str, repair_speakers_only: bool = False) -> None:
    """Repair a saved transcript without uploading or repeating Whisper ASR."""
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        return
    units = db.get_units(meeting_id)
    if not units:
        process_meeting(meeting_id)
        return
    try:
        meeting.status = "processing"
        db.save_meeting(meeting)
        if meeting.source_kind == "audio" and config_requires_diarization():
            if not meeting.audio_path:
                raise ValueError("Audio source is missing.")
            units = transcription.diarize_units(meeting.audio_path, units)
            db.save_units(meeting_id, units)
        if repair_speakers_only:
            # Speaker labels are resolved at read time, so repairing an already
            # extracted meeting must not delete its approved actions or audit log.
            meeting.status = "extracted"
            db.save_meeting(meeting)
            return
        meeting.status = "transcribed"
        db.save_meeting(meeting)
        db.clear_analysis(meeting_id)
        _analyze_units(meeting, units)
    except Exception as exc:
        meeting.status = f"analysis_failed: {exc}"
        db.save_meeting(meeting)
        raise


def config_requires_diarization() -> bool:
    return (
        config.TRANSCRIBER == "whisperx"
        and config.REQUIRE_DIARIZATION
    )


def _analyze_units(meeting, units) -> None:
    """Run only the LLM/validation stages over an already saved transcript."""
    meeting_id = meeting.id
    view = evidence.llm_view(units, meeting.speaker_map)
    # Persist the summary first so extraction errors never hide it or the transcript.
    meeting.status = "summarizing"
    db.save_meeting(meeting)
    meeting.meeting_summary = intelligence.summarize_transcript(view)
    db.save_meeting(meeting)

    meeting.status = "creating_actions"
    db.save_meeting(meeting)
    chain = intelligence.run_chain(view)
    extraction = chain["extraction"]

    units_by_id = {u.id: u for u in units}
    meeting_day = date.fromisoformat(meeting.meeting_date)
    open_ledger = db.ledger_open_entries()
    memory_items: list[MeetingMemoryItem] = []

    def add_memory(category: str, text: str, evidence_ids: list[int],
                   owner: str | None = None) -> None:
        if category not in {"commitment", "decision", "risk", "recurring", "completed"}:
            return
        valid_ids = [item_id for item_id in evidence_ids if item_id in units_by_id]
        if not text.strip() or not valid_ids:
            return
        if any(
            item.category == category
            and set(item.evidence_ids).intersection(valid_ids)
            for item in memory_items
        ):
            return
        item = MeetingMemoryItem(
            id=db.new_id(), meeting_id=meeting_id, category=category,
            text=text.strip(), evidence_ids=valid_ids,
            owner=(validation.resolve_owner(owner or "", meeting.participants)
                   or owner or None),
            status="done" if category == "completed" else "active",
        )
        db.save_memory_item(item)
        memory_items.append(item)

    for memory in extraction.get("memory_items", []):
        add_memory(
            str(memory.get("category", "")), str(memory.get("text", "")),
            memory.get("evidence_ids", []), memory.get("owner_raw") or None,
        )

    for d in extraction.get("decisions", []):
        dec = ExtractedDecision(
            id=db.new_id(), meeting_id=meeting_id, text=d["text"],
            evidence_ids=d["evidence_ids"],
            extraction_conf=d.get("extraction_conf", 0.5),
        )
        dec.contradicts = validation.check_contradiction(dec.text, open_ledger)
        db.save_decision(dec)
        db.ledger_add(meeting_id, meeting.meeting_date, dec.text)
        add_memory("decision", dec.text, dec.evidence_ids)

    for a in extraction.get("actions", []):
        item = ActionItem(
            id=db.new_id(), meeting_id=meeting_id, text=a["text"],
            evidence_ids=a["evidence_ids"],
            extraction_conf=a.get("extraction_conf", 0.5),
            owner_raw=a.get("owner_raw", ""),
            due_raw=a.get("due_raw", ""),
            kind=a.get("kind", "task"),
            title=a.get("title", a["text"]),
            content_fields=a.get("content_fields", {}),
            rationale=a.get("rationale", "Toplantıdaki kaynak ifadeden çıkarıldı."),
        )
        item.idempotency_key = f"{meeting_id}:{item.kind}:{item.text[:40]}"
        db.audit(item.id, "pipeline", "-", ItemState.EXTRACTED.value,
                 {"evidence_ids": item.evidence_ids})
        item.owner_resolved = validation.resolve_owner(
            item.owner_raw, meeting.participants)
        item.due_resolved = validation.resolve_due(item.due_raw, meeting_day)
        if not item.content_fields:
            item.content_fields = _default_content_fields(item)
        span = evidence.resolve_span(item.evidence_ids, units_by_id,
                                     meeting.speaker_map)
        item = validation.score(item, span.asr_conf, units_by_id)
        db.audit(item.id, "pipeline", ItemState.EXTRACTED.value,
                 ItemState.VALIDATED.value,
                 {"owner": item.owner_resolved, "due": item.due_resolved,
                  "confidence": item.confidence, "flags": item.flags})
        item.state = ItemState.PENDING_REVIEW
        db.audit(item.id, "pipeline", ItemState.VALIDATED.value,
                 ItemState.PENDING_REVIEW.value, {})
        db.save_action(item)
        add_memory(
            "commitment", item.title or item.text, item.evidence_ids,
            item.owner_resolved or item.owner_raw or None,
        )

    meeting.memory_extracted = True
    meeting.status = "extracted"
    db.save_meeting(meeting)


def backfill_memory(meeting_id: str) -> list[MeetingMemoryItem]:
    """Populate memory for meetings extracted before memory persistence existed."""
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        return []
    units = db.get_units(meeting_id)
    units_by_id = {unit.id: unit for unit in units}
    existing = db.get_memory_items(meeting_id)
    if not meeting.memory_extracted and units:
        try:
            candidates = intelligence.extract_memory(
                evidence.llm_view(units, meeting.speaker_map)
            )
        except Exception:
            candidates = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            category = str(candidate.get("category", ""))
            evidence_ids = [
                item_id for item_id in candidate.get("evidence_ids", [])
                if item_id in units_by_id
            ]
            text = str(candidate.get("text", "")).strip()
            if category not in {"commitment", "decision", "risk", "recurring", "completed"}:
                continue
            if not text or not evidence_ids:
                continue
            if any(
                item.category == category
                and set(item.evidence_ids).intersection(evidence_ids)
                for item in existing
            ):
                continue
            owner_raw = str(candidate.get("owner_raw", "")).strip()
            item = MeetingMemoryItem(
                id=db.new_id(), meeting_id=meeting_id, category=category,
                text=text, evidence_ids=evidence_ids,
                owner=(validation.resolve_owner(owner_raw, meeting.participants)
                       or owner_raw or None),
                status="done" if category == "completed" else "active",
            )
            db.save_memory_item(item)
            existing.append(item)
        meeting.memory_extracted = True
        db.save_meeting(meeting)
    for decision in db.get_decisions(meeting_id):
        if any(
            item.category == "decision"
            and set(item.evidence_ids).intersection(decision.evidence_ids)
            for item in existing
        ):
            continue
        db.save_memory_item(MeetingMemoryItem(
            id=db.new_id(), meeting_id=meeting_id, category="decision",
            text=decision.text, evidence_ids=decision.evidence_ids,
        ))
        existing = db.get_memory_items(meeting_id)
    for action in db.get_actions(meeting_id):
        if any(
            item.category == "commitment"
            and set(item.evidence_ids).intersection(action.evidence_ids)
            for item in existing
        ):
            continue
        db.save_memory_item(MeetingMemoryItem(
            id=db.new_id(), meeting_id=meeting_id, category="commitment",
            text=action.title or action.text, evidence_ids=action.evidence_ids,
            owner=action.owner_resolved or action.owner_raw or None,
            status="done" if action.state == ItemState.EXECUTED else "active",
        ))
        existing = db.get_memory_items(meeting_id)
    return db.get_memory_items(meeting_id)


def build_summary(meeting_id: str) -> dict:
    """Return the persisted summary, lazily filling older meeting records."""
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        raise ValueError("Unknown meeting.")
    if meeting.meeting_summary is not None:
        return meeting.meeting_summary
    units = db.get_units(meeting_id)
    view = evidence.llm_view(units, meeting.speaker_map)
    meeting.meeting_summary = intelligence.summarize_transcript(view)
    db.save_meeting(meeting)
    return meeting.meeting_summary


def _default_content_fields(item: ActionItem) -> dict[str, str]:
    """Create editable, UI-ready fields without inventing recipients/content."""
    if item.kind == "email":
        return {
            "to": item.owner_resolved or item.owner_raw,
            "subject": item.text,
            "message": "",
        }
    if item.kind == "calendar_event":
        return {
            "title": item.text,
            "when": item.due_resolved or item.due_raw,
            "guests": item.owner_resolved or item.owner_raw,
        }
    if item.kind == "memory":
        return {"note": item.text, "resurface_in": item.due_resolved or item.due_raw}
    return {
        "title": item.text,
        "owner": item.owner_resolved or item.owner_raw,
        "due": item.due_resolved or item.due_raw,
    }
