from io import BytesIO
from pathlib import Path

import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile

from app import config, db, intelligence, pipeline, transcription
from app.models import ActionItem, ItemState, TranscriptUnit
from app.main import (MeetingIn, MemoryStatusIn, ReviewIn, approval_queue,
                      create_meeting, meeting_memory, review,
                      delete_meeting, retry_meeting as retry_meeting_route,
                      review_ui, summary, transcript, update_memory_status,
                      upload_source)


@pytest.fixture(autouse=True)
def _keep_unit_tests_offline(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")


def _isolated_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "TRANSCRIPT_DIR", tmp_path / "transcripts")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "copilot.db")


def _meeting():
    response = create_meeting(MeetingIn(
        title="Metin toplantısı",
        meeting_date="2026-07-18",
        participants=["Ayşe Demir", "Burak Yılmaz"],
        consent_recorded=True,
        series="Risk görüşmeleri",
    ))
    return response["meeting_id"]


def _upload(meeting_id, filename, content, content_type):
    file = UploadFile(file=BytesIO(content), filename=filename,
                      headers={"content-type": content_type})
    result = upload_source(meeting_id, BackgroundTasks(), file)
    pipeline.process_meeting(meeting_id)
    return result


def test_supplied_fibameet_design_is_the_primary_ui():
    response = review_ui()
    assert response.path.name == "Meeting Agent.dc.html"
    assert response.path.parent.name == "FibaMeet"
    html = response.path.read_text()
    assert "Toplantıyı sil" in html
    assert "this.deleteMeeting(meeting.id,meeting.label)" in html


def test_fibameet_upload_does_not_reset_a_cleared_react_event_target():
    html = review_ui().path.read_text()
    assert "new FormData(event.target)" in html
    assert ".reset()" not in html


def test_fibameet_ui_is_not_browser_cached():
    assert review_ui().headers["cache-control"] == "no-store"


def test_pipeline_extracts_and_persists_all_memory_categories(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    meeting = db.get_meeting(meeting_id)
    units = [TranscriptUnit(
        id=index, text=f"kanıt-{index}", start=float(index), end=index + 0.5,
        speaker="Ayşe", align_score=0.95,
    ) for index in range(5)]
    db.save_units(meeting_id, units)
    monkeypatch.setattr(
        intelligence, "summarize_transcript",
        lambda _view: {"summary": "Özet", "topics": ["Konu"]},
    )
    monkeypatch.setattr(
        intelligence, "run_chain",
        lambda _view: {"extraction": {"decisions": [], "actions": [], "memory_items": [
            {"category": category, "text": f"{category} kaydı",
             "owner_raw": "Ayşe", "evidence_ids": [index]}
            for index, category in enumerate(
                ["commitment", "decision", "risk", "recurring", "completed"]
            )
        ]}},
    )

    pipeline._analyze_units(meeting, units)

    result = meeting_memory(meeting_id)
    assert {item["category"] for item in result["items"]} == {
        "commitment", "decision", "risk", "recurring", "completed"
    }
    completed = next(item for item in result["items"] if item["category"] == "completed")
    assert completed["status"] == "done"
    assert completed["evidence"]["text"] == "kanıt-4"
    assert completed["meeting"]["title"] == "Metin toplantısı"


def test_existing_meeting_gets_one_time_grounded_memory_migration(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    meeting = db.get_meeting(meeting_id)
    meeting.status = "extracted"
    db.save_meeting(meeting)
    db.save_units(meeting_id, [TranscriptUnit(
        id=0, text="risk", start=4, end=5, speaker="Ayşe"
    )])
    calls = []

    def extract(_view):
        calls.append(True)
        return [{"category": "risk", "text": "Bütçe riski var",
                 "owner_raw": "Ayşe", "evidence_ids": [0]}]

    monkeypatch.setattr(intelligence, "extract_memory", extract)

    first = meeting_memory(meeting_id)
    second = meeting_memory(meeting_id)

    assert [item["text"] for item in first["items"]] == ["Bütçe riski var"]
    assert second["count"] == 1
    assert len(calls) == 1
    assert db.get_meeting(meeting_id).memory_extracted is True


def test_memory_status_can_be_suspended_and_completed(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    db.save_units(meeting_id, [TranscriptUnit(
        id=0, text="takip", start=12, end=13, speaker="Ayşe"
    )])
    from app.models import MeetingMemoryItem
    item = MeetingMemoryItem(
        id="memory-1", meeting_id=meeting_id, category="commitment",
        text="Takip edilecek", evidence_ids=[0],
    )
    db.save_memory_item(item)

    suspended = update_memory_status(
        item.id, MemoryStatusIn(status="suspended", actor="Selin")
    )
    assert suspended["status"] == "suspended"
    done = update_memory_status(
        item.id, MemoryStatusIn(status="done", actor="Selin")
    )
    assert done["status"] == "done"
    assert done["display_category"] == "completed"
    assert [event.to_state for event in db.get_audit(item.id)] == ["suspended", "done"]


def test_executed_action_moves_its_commitment_to_completed(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    action = ActionItem(
        id="action-1", meeting_id=meeting_id, text="Raporu tamamla",
        title="Raporu tamamla", evidence_ids=[0], extraction_conf=0.9,
        confidence=0.9, state=ItemState.PENDING_REVIEW,
        idempotency_key="memory-sync-action", content_fields={"title": "Raporu tamamla"},
    )
    db.save_action(action)
    from app.models import MeetingMemoryItem
    memory = MeetingMemoryItem(
        id="memory-action-1", meeting_id=meeting_id, category="commitment",
        text="Raporu tamamla", evidence_ids=[0],
    )
    db.save_memory_item(memory)

    review(action.id, ReviewIn(verdict="approve", actor="Selin"))

    updated = db.get_memory_item(memory.id)
    assert updated.status == "done"


def test_text_upload_bypasses_asr_and_populates_transcript(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()

    response = _upload(
        meeting_id, "notes.txt",
        "Ayşe: Bütçe bugün netleşti.\nBurak: Takibi ben yapacağım.".encode(),
        "text/plain",
    )

    assert response["source_kind"] == "text"
    meeting = db.get_meeting(meeting_id)
    assert meeting.status == "extracted"
    assert meeting.audio_path is None
    assert meeting.transcript_path.endswith(".txt")
    result = transcript(meeting_id)
    assert result["audio_url"] is None
    assert " ".join(unit["text"] for unit in result["units"]) == (
        "Bütçe bugün netleşti. Takibi ben yapacağım."
    )
    assert {unit["speaker"] for unit in result["units"]} == {"Ayşe", "Burak"}
    meeting_summary = summary(meeting_id)
    assert "Bütçe bugün netleşti" in meeting_summary["summary"]
    assert meeting_summary["topics"]


def test_upload_rejects_unknown_file_type(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()

    file = UploadFile(file=BytesIO(b"not a transcript"), filename="meeting.pdf")
    with pytest.raises(HTTPException) as exc:
        upload_source(meeting_id, BackgroundTasks(), file)

    assert exc.value.status_code == 415
    assert db.get_meeting(meeting_id).status == "created"


def test_audio_upload_uses_audio_pipeline(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "TRANSCRIBER", "mock")
    meeting_id = _meeting()

    response = _upload(meeting_id, "recording.mp3", b"mock audio bytes", "audio/mpeg")

    assert response["source_kind"] == "audio"
    meeting = db.get_meeting(meeting_id)
    assert meeting.status == "extracted"
    assert meeting.audio_path.endswith(".mp3")
    assert len(db.get_units(meeting_id)) > 0


def test_faster_whisper_consumes_all_segments(monkeypatch):
    class Word:
        def __init__(self, text, start):
            self.word = text
            self.start = start
            self.end = start + 0.4
            self.probability = 0.95

    class Segment:
        def __init__(self, index):
            self.start = float(index)
            self.end = float(index + 1)
            self.text = f"segment {index}"
            self.words = [Word(f"word-{index}", float(index))]

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, *args, **kwargs):
            return (Segment(i) for i in range(250)), object()

    import sys
    import types
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))

    result = transcription._faster_whisper_transcribe("long-meeting.mp4")

    assert len(result) == 250
    assert result[-1]["text"] == "segment 249"


def test_openrouter_provider_is_used_for_meeting_summary(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(
        "app.intelligence._call_openrouter",
        lambda system, user: {"summary": "AI summary", "topics": ["Budget"]},
    )

    result = intelligence.summarize_transcript("[Ayşe] 0:Bütçe 1:konuşuldu.")

    assert result == {"summary": "AI summary", "topics": ["Budget"]}


def test_long_meeting_summary_is_chunked_then_combined(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(config, "SUMMARY_CHUNK_CHARS", 1000)
    calls = []

    def fake_call(system, user):
        calls.append((system, user))
        if system == intelligence._MEETING_FINAL_SUMMARY_SYSTEM:
            return {"summary": "Combined summary", "topics": ["Budget", "Risk"]}
        return {"summary": "Part summary", "topics": ["Budget"]}

    monkeypatch.setattr(intelligence, "_call_openrouter", fake_call)
    transcript = "\n".join(
        f"[Speaker] {index}:word " + "discussion " * 80
        for index in range(30)
    )

    result = intelligence.summarize_transcript(transcript)

    assert result == {"summary": "Combined summary", "topics": ["Budget", "Risk"]}
    assert len(calls) > 2
    assert calls[-1][0] == intelligence._MEETING_FINAL_SUMMARY_SYSTEM


def test_summary_uses_grounded_fallback_when_provider_fails(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")

    def fail_call(system, user):
        raise RuntimeError("provider failed")

    monkeypatch.setattr(intelligence, "_call_openrouter", fail_call)
    result = intelligence.summarize_transcript(
        "[Ayşe] 0:Bütçe 1:bugün 2:netleşti.\n[Burak] 3:Takibi 4:ben 5:yapacağım."
    )

    assert "Bütçe bugün netleşti" in result["summary"]
    assert result["warning"].startswith("AI summary was unavailable")


def test_meeting_summary_is_persisted_and_not_regenerated(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    _upload(
        meeting_id,
        "notes.txt",
        "Ayşe: Bütçe bugün netleşti.\nBurak: Takibi ben yapacağım.".encode(),
        "text/plain",
    )
    first = summary(meeting_id)

    def should_not_run(_view):
        raise AssertionError("summary model was called again")

    monkeypatch.setattr(intelligence, "summarize_transcript", should_not_run)
    second = summary(meeting_id)

    assert second == first
    assert db.get_meeting(meeting_id).meeting_summary == first


def test_transcript_survives_llm_extraction_failure(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    file = UploadFile(
        file=BytesIO("Ayşe: Transkript kaybolmamalı.".encode()),
        filename="notes.txt",
        headers={"content-type": "text/plain"},
    )
    upload_source(meeting_id, BackgroundTasks(), file)
    monkeypatch.setattr(config, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(
        intelligence,
        "_call_openrouter",
        lambda system, user: (
            {"summary": "Özet", "topics": ["Konu"]}
            if system == intelligence._MEETING_SUMMARY_SYSTEM
            else (_ for _ in ()).throw(ValueError("malformed model JSON"))
        ),
    )

    with pytest.raises(ValueError, match="malformed model JSON"):
        pipeline.process_meeting(meeting_id)

    meeting = db.get_meeting(meeting_id)
    assert meeting.status.startswith("analysis_failed:")
    assert meeting.meeting_summary == {"summary": "Özet", "topics": ["Konu"]}
    assert "Transkript kaybolmamalı" in " ".join(
        unit.text for unit in db.get_units(meeting_id)
    )


def test_retry_reuses_saved_transcript_without_repeating_asr(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    _upload(
        meeting_id,
        "notes.txt",
        "Ayşe: Kaydedilmiş transkript yeniden kullanılmalı.".encode(),
        "text/plain",
    )
    meeting = db.get_meeting(meeting_id)
    meeting.status = "analysis_failed: test"
    db.save_meeting(meeting)
    monkeypatch.setattr(
        transcription,
        "transcribe",
        lambda _path: (_ for _ in ()).throw(AssertionError("ASR repeated")),
    )

    pipeline.retry_meeting(meeting_id)

    assert db.get_meeting(meeting_id).status == "extracted"
    assert db.get_units(meeting_id)


def test_audio_retry_explains_missing_diarization_token(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    meeting = db.get_meeting(meeting_id)
    meeting.source_kind = "audio"
    meeting.audio_path = str(tmp_path / "meeting.mp4")
    meeting.status = "analysis_failed: test"
    db.save_meeting(meeting)
    monkeypatch.setattr(config, "TRANSCRIBER", "whisperx")
    monkeypatch.setattr(config, "REQUIRE_DIARIZATION", True)
    monkeypatch.setattr(config, "HF_TOKEN", "")

    with pytest.raises(HTTPException) as exc:
        retry_meeting_route(meeting_id, BackgroundTasks())

    assert exc.value.status_code == 409
    assert "HF_TOKEN" in str(exc.value.detail)


def test_speaker_only_repair_preserves_extracted_actions(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    meeting_id = _meeting()
    meeting = db.get_meeting(meeting_id)
    meeting.source_kind = "audio"
    meeting.audio_path = str(tmp_path / "meeting.mp4")
    meeting.status = "extracted"
    db.save_meeting(meeting)
    units = [
        TranscriptUnit(id=0, text="Merhaba", start=0, end=0.5,
                       speaker="SPEAKER_UNK"),
        TranscriptUnit(id=1, text="Burak", start=0.6, end=1,
                       speaker="SPEAKER_UNK"),
    ]
    db.save_units(meeting_id, units)
    action = ActionItem(
        id="existing-action", meeting_id=meeting_id, text="Raporu hazırla",
        evidence_ids=[1], extraction_conf=0.9,
        state=ItemState.PENDING_REVIEW,
    )
    db.save_action(action)
    monkeypatch.setattr(config, "TRANSCRIBER", "whisperx")
    monkeypatch.setattr(config, "REQUIRE_DIARIZATION", True)
    monkeypatch.setattr(
        transcription,
        "diarize_units",
        lambda _path, saved: [
            unit.model_copy(update={"speaker": f"SPEAKER_0{index}"})
            for index, unit in enumerate(saved)
        ],
    )
    monkeypatch.setattr(
        pipeline,
        "_analyze_units",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("speaker-only repair repeated analysis")),
    )

    pipeline.retry_meeting(meeting_id, repair_speakers_only=True)

    assert db.get_meeting(meeting_id).status == "extracted"
    assert [unit.speaker for unit in db.get_units(meeting_id)] == [
        "SPEAKER_00", "SPEAKER_01"]
    assert db.get_action(action.id) is not None


def test_required_diarization_rejects_empty_speaker_assignment():
    with pytest.raises(RuntimeError, match="assigned no speaker labels"):
        transcription._require_speaker_assignments([
            {"words": [{"word": "hello", "speaker": "SPEAKER_UNK"}]}
        ])


def test_whisperx_requires_token_when_diarization_is_enabled(monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_DIARIZATION", True)
    monkeypatch.setattr(config, "HF_TOKEN", "")

    with pytest.raises(RuntimeError, match="HF_TOKEN"):
        transcription._whisperx_transcribe("meeting.mp4")


def test_delete_meeting_removes_source_and_related_rows(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "TRANSCRIBER", "mock")
    meeting_id = _meeting()
    _upload(meeting_id, "recording.mp3", b"mock audio bytes", "audio/mpeg")
    action = db.get_actions(meeting_id)[0]
    source = Path(db.get_meeting(meeting_id).audio_path)

    result = delete_meeting(meeting_id)

    assert result["deleted"] is True
    assert not source.exists()
    assert db.get_meeting(meeting_id) is None
    assert db.get_units(meeting_id) == []
    assert db.get_actions(meeting_id) == []
    assert db.get_decisions(meeting_id) == []
    assert db.get_memory_items(meeting_id) == []
    assert db.get_action(action.id) is None


def test_edit_stays_reviewable_and_approve_executes_one_item(monkeypatch, tmp_path):
    _isolated_data(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "TRANSCRIBER", "mock")
    meeting_id = _meeting()
    _upload(meeting_id, "recording.wav", b"mock", "audio/wav")
    action = db.get_actions(meeting_id)[0]

    edited = review(action.id, ReviewIn(
        verdict="edit", actor="test reviewer",
        edits={"content_fields": {"title": "İnsan tarafından düzenlendi"}},
    ))
    assert edited["state"] == "edited"
    assert approval_queue()["count"] == 2

    approved = review(action.id, ReviewIn(
        verdict="approve", actor="test reviewer",
    ))
    assert approved["state"] == "executed"
    assert approved["execution"]["payload"]["title"] == "İnsan tarafından düzenlendi"
    assert approval_queue()["count"] == 1
