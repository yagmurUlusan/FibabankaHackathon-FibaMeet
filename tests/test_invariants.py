"""Tests for the invariants that must never break:
1. the evidence-grounding contract (spans computed, unalignable-word fallback)
2. Turkish owner + relative-date resolution
3. the state machine (execution unreachable without approval)
"""
import json
from datetime import date
from pathlib import Path

import pytest

from app import evidence, validation
from app.models import ActionItem, ItemState, assert_transition

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data" / "sample_meeting.json"


def _units():
    with open(SAMPLE, encoding="utf-8") as f:
        return evidence.build_units(json.load(f)["segments"])


# ------------------------------------------------------- evidence contract
def test_llm_view_contains_no_timestamps():
    view = evidence.llm_view(_units())
    assert "start" not in view and "2054.0" not in view
    assert "0:Arkadaşlar," in view          # ids + words only


def test_span_is_computed_from_ids():
    units = _units()
    by_id = {u.id: u for u in units}
    # "risk raporunu Cuma'ya kadar Burak" = ids 12..16 in the sample
    ids = [u.id for u in units if u.text in
           {"risk", "raporunu", "Cuma'ya", "kadar", "Burak"}]
    span = evidence.resolve_span(ids, by_id)
    assert span.start == pytest.approx(2059.4)
    assert span.end == pytest.approx(2062.6)
    assert "Burak" in span.text
    assert 0 < span.asr_conf <= 1


def test_unalignable_word_falls_back_to_segment_span():
    units = _units()
    w2014 = next(u for u in units if u.text == "2014.")
    assert w2014.start == 2095.0 and w2014.end == 2099.0   # segment span
    assert w2014.align_score is None


def test_evidence_mentions_verifies_owner_claim():
    units = _units()
    by_id = {u.id: u for u in units}
    burak_ids = [u.id for u in units if u.text == "Burak"]
    assert evidence.evidence_mentions(burak_ids, by_id, "burak")
    assert not evidence.evidence_mentions(burak_ids, by_id, "mehmet")


# ------------------------------------------------- Turkish validation layer
def test_owner_resolution_handles_suffixes():
    roster = ["Burak Yılmaz", "Ayşe Demir"]
    assert validation.resolve_owner("Burak'a", roster) == "Burak Yılmaz"
    assert validation.resolve_owner("Ayşe", roster) == "Ayşe Demir"
    assert validation.resolve_owner("Kemal", roster) is None


def test_relative_dates_resolve_against_meeting_date():
    wed = date(2026, 7, 15)                                # a Wednesday
    assert validation.resolve_due("Cuma'ya kadar", wed) == "2026-07-17"
    assert validation.resolve_due("yarın", wed) == "2026-07-16"
    assert validation.resolve_due("ay sonu", wed) == "2026-07-31"
    assert validation.resolve_due("3 gün içinde", wed) == "2026-07-18"
    assert validation.resolve_due("belirsiz bir zaman", wed) is None


def test_contradiction_detected_on_overlap():
    ledger = [{"id": "L1", "text": "Ürün lansmanı Şubat ortasında yapılacak."}]
    hit = validation.check_contradiction(
        "Ürün lansmanı Mart sonuna ertelendi.", ledger)
    assert hit == "L1"


def test_low_confidence_when_owner_unresolved():
    units = _units()
    by_id = {u.id: u for u in units}
    item = ActionItem(id="x", meeting_id="m", text="t",
                      evidence_ids=[0], extraction_conf=0.9,
                      owner_raw="Kemal", due_raw="")
    scored = validation.score(item, asr_conf=0.9, units_by_id=by_id)
    assert "owner_unresolved" in scored.flags
    assert scored.confidence < 0.75


# ---------------------------------------------------------- state machine
def test_execution_unreachable_without_approval():
    with pytest.raises(ValueError):
        assert_transition(ItemState.PENDING_REVIEW, ItemState.QUEUED)
    with pytest.raises(ValueError):
        assert_transition(ItemState.REJECTED, ItemState.QUEUED)
    assert_transition(ItemState.APPROVED, ItemState.QUEUED)  # only legal path
