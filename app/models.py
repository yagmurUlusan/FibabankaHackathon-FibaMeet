"""Domain models (design doc §4) and the human-in-the-loop state machine (§7).

Pydantic models double as API schemas. TranscriptUnit is the atomic evidence
unit; EvidenceSpan is always *computed* from unit IDs, never stored.
"""
from __future__ import annotations

from enum import Enum
from datetime import datetime, timezone
from typing import Optional
from pydantic import BaseModel, Field


# ---------------------------------------------------------------- state machine
class ItemState(str, Enum):
    EXTRACTED = "extracted"
    VALIDATED = "validated"
    PENDING_REVIEW = "pending_review"
    EDITED = "edited"
    APPROVED = "approved"
    REJECTED = "rejected"
    QUEUED = "queued"
    EXECUTED = "executed"


# Allowed transitions — execution is unreachable without APPROVED (design §7).
TRANSITIONS: dict[ItemState, set[ItemState]] = {
    ItemState.EXTRACTED: {ItemState.VALIDATED},
    ItemState.VALIDATED: {ItemState.PENDING_REVIEW},
    ItemState.PENDING_REVIEW: {ItemState.EDITED, ItemState.APPROVED, ItemState.REJECTED},
    ItemState.EDITED: {ItemState.APPROVED, ItemState.REJECTED},
    # An approved integration can still need a human correction (for example,
    # a calendar event without a machine-readable date) before it is queued.
    ItemState.APPROVED: {ItemState.EDITED, ItemState.QUEUED},
    ItemState.QUEUED: {ItemState.EXECUTED},
    ItemState.REJECTED: set(),   # terminal, but audited
    ItemState.EXECUTED: set(),   # terminal for the MVP (full product adds "confirmed")
}


def assert_transition(current: ItemState, target: ItemState) -> None:
    if target not in TRANSITIONS[current]:
        raise ValueError(f"illegal transition {current.value} -> {target.value}")


# ---------------------------------------------------------------- core entities
class TranscriptUnit(BaseModel):
    """Atomic evidence unit: one word (with segment-span fallback timing)."""
    id: int
    text: str
    start: float
    end: float
    speaker: str                       # diarization label, later mapped to a name
    align_score: Optional[float] = None


class EvidenceSpan(BaseModel):
    """Derived at read time from cited unit IDs — never persisted (design §5)."""
    start: float
    end: float
    speaker: str
    text: str
    asr_conf: float


class Meeting(BaseModel):
    id: str
    title: str
    meeting_date: str                  # ISO date; anchors relative-date resolution
    participants: list[str]
    series: Optional[str] = None
    consent_recorded: bool = False
    status: str = "created"            # created|queued|processing|transcribed|summarizing|creating_actions|extracted|failed
    audio_path: Optional[str] = None
    transcript_path: Optional[str] = None
    source_kind: Optional[str] = None   # audio|text
    source_filename: Optional[str] = None
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat())
    speaker_map: dict[str, str] = Field(default_factory=dict)  # SPEAKER_00 -> name
    meeting_summary: Optional[dict] = None  # generated once, then reused on reads
    memory_extracted: bool = False           # one-time migration/extraction marker


class ExtractedDecision(BaseModel):
    id: str
    meeting_id: str
    text: str
    evidence_ids: list[int]
    extraction_conf: float
    ledger_status: str = "open"        # open|completed|superseded|reversed
    contradicts: Optional[str] = None  # ledger entry id it conflicts with


class MeetingMemoryItem(BaseModel):
    """Evidence-grounded, user-manageable knowledge carried across meetings."""
    id: str
    meeting_id: str
    category: str                       # commitment|decision|risk|recurring|completed
    text: str
    evidence_ids: list[int]
    owner: Optional[str] = None
    status: str = "active"              # active|suspended|done|archived
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ActionItem(BaseModel):
    id: str
    meeting_id: str
    text: str
    evidence_ids: list[int]
    extraction_conf: float
    owner_raw: str = ""                # as spoken (may be suffixed Turkish)
    owner_resolved: Optional[str] = None
    due_raw: str = ""                  # e.g. "Cuma'ya kadar"
    due_resolved: Optional[str] = None # ISO date
    confidence: float = 0.0
    state: ItemState = ItemState.EXTRACTED
    kind: str = "task"                 # task|calendar_event|email|memory
    title: str = ""
    content_fields: dict[str, str] = Field(default_factory=dict)
    rationale: str = ""
    idempotency_key: str = ""
    flags: list[str] = Field(default_factory=list)
    edited_by: Optional[str] = None
    rejection_reason: Optional[str] = None


class AuditEvent(BaseModel):
    id: str
    item_id: str
    actor: str
    from_state: str
    to_state: str
    payload: dict
    ts: str
