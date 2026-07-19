"""API layer (design §3 stages 0, 4, 8, 9, 10).

Endpoints follow the pipeline order:
  POST /meetings                      create + consent gate
  POST /meetings/{id}/audio           upload recording -> background pipeline
  GET  /meetings/{id}                 status
  GET  /meetings/{id}/transcript      units (for the review UI)
  POST /meetings/{id}/speakers        manual speaker -> name mapping (stage 4)
  GET  /meetings/{id}/items           actions + decisions, evidence resolved,
                                      sorted by risk (low confidence first)
  POST /items/{id}/review             approve | reject | edit (human gate)
  POST /items/{id}/execute            draft-only, idempotent execution
  GET  /meetings/{id}/summary         summary over validated items
  GET  /memory                        categorized, evidence-grounded meeting memory
  PATCH /memory/{id}/status           active | suspended | done | archived
  GET  /audit                         append-only log
  POST /demo/seed-ledger              seed one prior decision (contradiction demo)
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, evidence, execution, pipeline
from .models import ItemState, Meeting, assert_transition

app = FastAPI(title="Decision-to-Action Copilot")

_static = Path(__file__).resolve().parent.parent / "static"
_static.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=_static), name="static")

_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".mp4", ".mpeg", ".webm",
                     ".ogg", ".flac", ".aac"}
_TEXT_EXTENSIONS = {".txt", ".md", ".vtt", ".srt"}


@app.get("/")
def review_ui() -> FileResponse:
    return FileResponse(
        _static / "FibaMeet" / "Meeting Agent.dc.html",
        headers={"Cache-Control": "no-store"},
    )


# ------------------------------------------------------------------ stage 0
class MeetingIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    meeting_date: date                # ISO date — anchors due-date resolution
    participants: list[str]
    consent_recorded: bool
    series: str | None = None


@app.post("/meetings")
def create_meeting(body: MeetingIn) -> dict:
    if not body.consent_recorded:
        raise HTTPException(403, "Recording consent must be recorded before processing.")
    m = Meeting(id=db.new_id(), **body.model_dump(mode="json"))
    db.save_meeting(m)
    return {"meeting_id": m.id}


@app.post("/meetings/{meeting_id}/audio")
def upload_audio(meeting_id: str, background: BackgroundTasks,
                 file: UploadFile = File(...)) -> dict:
    """Backward-compatible upload route; accepts audio or a text transcript."""
    return _store_source(meeting_id, background, file)


@app.post("/meetings/{meeting_id}/source")
def upload_source(meeting_id: str, background: BackgroundTasks,
                  file: UploadFile = File(...)) -> dict:
    """Primary ingestion route: recordings use ASR, text bypasses it."""
    return _store_source(meeting_id, background, file)


@app.get("/meetings")
def list_meetings() -> dict:
    meetings = []
    for meeting in db.get_meetings():
        actions = db.get_actions(meeting.id)
        units = db.get_units(meeting.id)
        speaker_labels = {u.speaker for u in units
                          if u.speaker and u.speaker != "SPEAKER_UNK"}
        needs_diarization = (
            meeting.source_kind == "audio"
            and bool(units)
            and not speaker_labels
        )
        meetings.append({
            **meeting.model_dump(),
            "duration": max((u.end for u in units), default=0),
            "action_count": len(actions),
            "pending_count": sum(a.state in {ItemState.PENDING_REVIEW, ItemState.EDITED,
                                              ItemState.APPROVED} for a in actions),
            "speaker_count": len(speaker_labels),
            "needs_diarization": needs_diarization,
        })
    return {"meetings": meetings}


@app.get("/meetings/{meeting_id}")
def meeting_status(meeting_id: str) -> Meeting:
    return _meeting(meeting_id)


@app.delete("/meetings/{meeting_id}")
def delete_meeting(meeting_id: str) -> dict:
    meeting = _meeting(meeting_id)
    source_paths = [meeting.audio_path, meeting.transcript_path]
    db.delete_meeting(meeting_id)
    removed_files = []
    for raw_path in source_paths:
        if not raw_path:
            continue
        path = Path(raw_path)
        if _is_managed_source_path(path):
            path.unlink(missing_ok=True)
            removed_files.append(path.name)
    return {"deleted": True, "meeting_id": meeting_id, "removed_files": removed_files}


@app.post("/meetings/{meeting_id}/retry")
def retry_meeting(meeting_id: str, background: BackgroundTasks) -> dict:
    """Retry diarization/analysis from the saved source and transcript."""
    meeting = _meeting(meeting_id)
    repair_speakers_only = (
        meeting.status == "extracted" and _needs_diarization(meeting_id))
    retryable = (
        meeting.status.startswith("failed")
        or meeting.status.startswith("analysis_failed")
        or meeting.status == "transcribed"
        or repair_speakers_only
    )
    if not retryable:
        raise HTTPException(409, "Only failed or transcribed meetings can be retried.")
    if (
        meeting.source_kind == "audio"
        and config.TRANSCRIBER == "whisperx"
        and config.REQUIRE_DIARIZATION
        and not config.HF_TOKEN
    ):
        raise HTTPException(
            409,
            "Diarization needs HF_TOKEN in .env and acceptance of the pyannote "
            "speaker-diarization-community-1 terms.",
        )
    meeting.status = "queued"
    db.save_meeting(meeting)
    background.add_task(pipeline.retry_meeting, meeting_id, repair_speakers_only)
    return {"status": "queued", "meeting_id": meeting_id}


# ------------------------------------------------------------------ stage 4
@app.post("/meetings/{meeting_id}/speakers")
def map_speakers(meeting_id: str, mapping: dict[str, str]) -> dict:
    m = _meeting(meeting_id)
    m.speaker_map.update(mapping)
    db.save_meeting(m)
    return {"speaker_map": m.speaker_map}


@app.get("/meetings/{meeting_id}/transcript")
def transcript(meeting_id: str) -> dict:
    m = _meeting(meeting_id)
    units = db.get_units(meeting_id)
    return {
        "audio_url": f"/meetings/{meeting_id}/audio-file" if m.audio_path else None,
        "speaker_map": m.speaker_map,
        "units": [u.model_dump() for u in units],
    }


@app.get("/meetings/{meeting_id}/audio-file")
def audio_file(meeting_id: str) -> FileResponse:
    m = _meeting(meeting_id)
    if not m.audio_path:
        raise HTTPException(404, "No audio uploaded for this meeting.")
    return FileResponse(m.audio_path)


# ------------------------------------------------------------- stage 8 (gate)
@app.get("/meetings/{meeting_id}/items")
def items(meeting_id: str) -> dict:
    m = _meeting(meeting_id)
    units_by_id = {u.id: u for u in db.get_units(meeting_id)}

    def with_span(obj: dict, evidence_ids: list[int]) -> dict:
        try:
            span = evidence.resolve_span(evidence_ids, units_by_id, m.speaker_map)
            obj["evidence"] = span.model_dump()      # computed, never generated
        except ValueError:
            obj["evidence"] = None
        return obj

    actions = sorted(
        (with_span(a.model_dump(), a.evidence_ids) for a in db.get_actions(meeting_id)),
        key=lambda x: x["confidence"])               # risk-sorted: lowest first
    decisions = [with_span(d.model_dump(), d.evidence_ids)
                 for d in db.get_decisions(meeting_id)]
    return {"actions": actions, "decisions": decisions,
            "review_threshold": config.CONFIDENCE_REVIEW_THRESHOLD}


class ReviewIn(BaseModel):
    verdict: str                       # "approve" | "reject" | "edit"
    actor: str = Field(default="reviewer", min_length=1, max_length=200)
    edits: dict = Field(default_factory=dict)
    rejection_reason: str | None = Field(default=None, max_length=1000)
    execute_after_approval: bool = True


class MemoryStatusIn(BaseModel):
    status: str
    actor: str = Field(default="reviewer", min_length=1, max_length=200)


@app.post("/items/{item_id}/review")
def review(item_id: str, body: ReviewIn) -> dict:
    item = db.get_action(item_id)
    if item is None:
        raise HTTPException(404, "Unknown item.")

    if body.verdict == "edit":
        _assert_transition(item.state, ItemState.EDITED)
        allowed_edits = {"owner_resolved", "due_resolved", "text", "kind", "title",
                         "content_fields", "rationale"}
        unknown = set(body.edits) - allowed_edits
        if unknown:
            raise HTTPException(422, f"Fields cannot be edited: {', '.join(sorted(unknown))}")
        before = {k: getattr(item, k) for k in body.edits}
        for k, v in body.edits.items():
            if k == "content_fields" and (
                    not isinstance(v, dict)
                    or any(not isinstance(key, str) or not isinstance(value, str)
                           for key, value in v.items())):
                raise HTTPException(422, "content_fields must contain text keys and values.")
            setattr(item, k, v)
        db.audit(item.id, body.actor, item.state.value, ItemState.EDITED.value,
                 {"before": before, "after": body.edits})
        item.state = ItemState.EDITED
        item.edited_by = body.actor
    elif body.verdict == "approve":
        if item.state == ItemState.APPROVED:
            try:
                result = execution.execute(item, body.actor)
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            _sync_action_memory(item, "done")
            return {"state": ItemState.EXECUTED, "execution": result}
        _assert_transition(item.state, ItemState.APPROVED)
        db.audit(item.id, body.actor, item.state.value, ItemState.APPROVED.value, {})
        item.state = ItemState.APPROVED
        db.save_action(item)
        if body.execute_after_approval:
            try:
                result = execution.execute(item, body.actor)
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            _sync_action_memory(item, "done")
            return {"state": ItemState.EXECUTED, "execution": result}
    elif body.verdict == "reject":
        _assert_transition(item.state, ItemState.REJECTED)
        db.audit(item.id, body.actor, item.state.value, ItemState.REJECTED.value,
                 {"reason": body.rejection_reason})
        item.state = ItemState.REJECTED
        item.rejection_reason = body.rejection_reason
    else:
        raise HTTPException(422, "verdict must be approve | reject | edit")

    db.save_action(item)
    if body.verdict == "reject":
        _sync_action_memory(item, "archived")
    return {"state": item.state}


# ----------------------------------------------------------- meeting memory
@app.get("/memory")
def meeting_memory(meeting_id: str | None = None) -> dict:
    if meeting_id:
        meetings = [_meeting(meeting_id)]
    else:
        meetings = db.get_meetings()
    for meeting in meetings:
        if meeting.status == "extracted":
            pipeline.backfill_memory(meeting.id)
    meeting_map = {meeting.id: meeting for meeting in meetings}
    records = [
        _memory_payload(item, meeting_map.get(item.meeting_id))
        for item in db.get_memory_items(meeting_id)
        if item.meeting_id in meeting_map
    ]
    return {"items": records, "count": len(records)}


@app.patch("/memory/{memory_id}/status")
def update_memory_status(memory_id: str, body: MemoryStatusIn) -> dict:
    if body.status not in {"active", "suspended", "done", "archived"}:
        raise HTTPException(422, "status must be active | suspended | done | archived")
    item = db.get_memory_item(memory_id)
    if item is None:
        raise HTTPException(404, "Unknown memory item.")
    before = item.status
    item.status = body.status
    item.updated_at = datetime.now(timezone.utc).isoformat()
    db.save_memory_item(item)
    db.audit(item.id, body.actor, before, body.status, {"kind": "memory_status"})
    return _memory_payload(item, _meeting(item.meeting_id))


# ------------------------------------------------------------------ stage 9
@app.post("/items/{item_id}/execute")
def execute_item(item_id: str, actor: str = "reviewer") -> dict:
    item = db.get_action(item_id)
    if item is None:
        raise HTTPException(404, "Unknown item.")
    try:
        result = execution.execute(item, actor)
        _sync_action_memory(item, "done")
        return result
    except ValueError as exc:          # illegal transition = not approved
        raise HTTPException(409, str(exc))


# ----------------------------------------------------------------- stage 10
@app.get("/meetings/{meeting_id}/summary")
def summary(meeting_id: str) -> dict:
    _meeting(meeting_id)
    return pipeline.build_summary(meeting_id)


@app.get("/audit")
def audit_log(item_id: str | None = None) -> list:
    return [e.model_dump() for e in db.get_audit(item_id)]


@app.get("/approvals")
def approval_queue() -> dict:
    pending = {ItemState.PENDING_REVIEW, ItemState.EDITED, ItemState.APPROVED}
    actions = [a for a in db.get_all_actions() if a.state in pending]
    meetings = {m.id: m for m in db.get_meetings()}
    queue = []
    for action in sorted(actions, key=lambda a: a.confidence):
        meeting = meetings.get(action.meeting_id)
        payload = _action_with_evidence(action, meeting)
        payload["meeting"] = ({"id": meeting.id, "title": meeting.title,
                               "meeting_date": meeting.meeting_date}
                              if meeting else None)
        queue.append(payload)
    return {"actions": queue, "count": len(queue)}


@app.get("/dashboard")
def dashboard() -> dict:
    meetings = db.get_meetings()
    actions = db.get_all_actions()
    pending = [a for a in actions if a.state in {ItemState.PENDING_REVIEW, ItemState.EDITED,
                                                 ItemState.APPROVED}]
    return {
        "meetings_summarized": sum(m.status == "extracted" for m in meetings),
        "suggested_actions": len(actions),
        "awaiting_approval": len(pending),
        "recent_activity": db.get_executions(8),
    }


# --------------------------------------------------------------------- demo
@app.post("/demo/seed-ledger")
def seed_ledger() -> dict:
    """Seed one prior decision so the contradiction banner fires in the demo."""
    entry_id = db.ledger_add(
        meeting_id="demo-prior", decided_on="2026-07-01",
        text="Ürün lansmanı Şubat ortasında yapılacak.")
    return {"ledger_entry": entry_id}


def _meeting(meeting_id: str) -> Meeting:
    m = db.get_meeting(meeting_id)
    if m is None:
        raise HTTPException(404, "Unknown meeting.")
    return m


def _needs_diarization(meeting_id: str) -> bool:
    units = db.get_units(meeting_id)
    return bool(units) and not any(
        unit.speaker and unit.speaker != "SPEAKER_UNK" for unit in units)


def _store_source(meeting_id: str, background: BackgroundTasks,
                  file: UploadFile) -> dict:
    meeting = _meeting(meeting_id)
    if meeting.status in {"processing", "summarizing", "creating_actions"}:
        raise HTTPException(409, "This meeting is already processing.")
    if meeting.source_kind:
        raise HTTPException(409, "This meeting already has an uploaded source.")

    filename = Path(file.filename or "").name
    extension = Path(filename).suffix.lower()
    if extension in _TEXT_EXTENSIONS:
        source_kind, directory = "text", config.TRANSCRIPT_DIR
    elif extension in _AUDIO_EXTENSIONS:
        source_kind, directory = "audio", config.AUDIO_DIR
    else:
        allowed = ", ".join(sorted(_AUDIO_EXTENSIONS | _TEXT_EXTENSIONS))
        raise HTTPException(415, f"Unsupported file type. Allowed: {allowed}")

    config.ensure_dirs()
    dest = directory / f"{meeting_id}{extension}"
    size = 0
    try:
        with dest.open("wb") as output:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > config.MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Upload exceeds the configured size limit.")
                output.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    finally:
        file.file.close()

    if size == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(422, "Uploaded file is empty.")

    meeting.source_kind = source_kind
    meeting.source_filename = filename
    meeting.audio_path = str(dest) if source_kind == "audio" else None
    meeting.transcript_path = str(dest) if source_kind == "text" else None
    meeting.status = "queued"
    db.save_meeting(meeting)
    background.add_task(pipeline.process_meeting, meeting_id)
    return {"status": "queued", "source_kind": source_kind, "filename": filename}


def _is_managed_source_path(path: Path) -> bool:
    try:
        resolved = path.resolve()
        roots = (config.AUDIO_DIR.resolve(), config.TRANSCRIPT_DIR.resolve())
        return any(resolved == root or root in resolved.parents for root in roots)
    except OSError:
        return False


def _action_with_evidence(action, meeting: Meeting | None) -> dict:
    payload = action.model_dump()
    if meeting is None:
        payload["evidence"] = None
        return payload
    units = {u.id: u for u in db.get_units(meeting.id)}
    try:
        payload["evidence"] = evidence.resolve_span(
            action.evidence_ids, units, meeting.speaker_map).model_dump()
    except ValueError:
        payload["evidence"] = None
    return payload


def _memory_payload(item, meeting: Meeting | None) -> dict:
    payload = item.model_dump()
    payload["display_category"] = "completed" if item.status == "done" else item.category
    payload["meeting"] = None
    payload["evidence"] = None
    if meeting is None:
        return payload
    units = {unit.id: unit for unit in db.get_units(meeting.id)}
    try:
        payload["evidence"] = evidence.resolve_span(
            item.evidence_ids, units, meeting.speaker_map
        ).model_dump()
    except ValueError:
        pass
    payload["meeting"] = {
        "id": meeting.id,
        "title": meeting.title,
        "series": meeting.series,
        "meeting_date": meeting.meeting_date,
        "created_at": meeting.created_at,
        "participants": meeting.participants,
        "source_filename": meeting.source_filename,
        "duration": max((unit.end for unit in units.values()), default=0),
    }
    return payload


def _sync_action_memory(action, status: str) -> None:
    """Keep a commitment's memory lifecycle aligned with its source action."""
    evidence_ids = set(action.evidence_ids)
    for memory in db.get_memory_items(action.meeting_id):
        if memory.category != "commitment":
            continue
        if not evidence_ids.intersection(memory.evidence_ids):
            continue
        before = memory.status
        memory.status = status
        memory.updated_at = datetime.now(timezone.utc).isoformat()
        db.save_memory_item(memory)
        db.audit(memory.id, "action-sync", before, status,
                 {"action_id": action.id})


def _assert_transition(current: ItemState, target: ItemState) -> None:
    try:
        assert_transition(current, target)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
