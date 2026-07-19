"""Stage 7 — Validation and confidence (design §6–§7).

Deterministic checks over LLM extractions:
- owner resolution: Turkish-morphology-tolerant match against the roster
- date resolution: relative Turkish expressions -> absolute ISO dates,
  anchored to the meeting date
- contradiction check: against open entries in the cross-meeting ledger
- composite confidence: w1*asr + w2*extraction + w3*owner + w4*due
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from . import config
from .evidence import evidence_mentions
from .models import ActionItem, TranscriptUnit

# ------------------------------------------------------------- owner matching
_TR_MAP = str.maketrans("İIÇĞÖŞÜ", "iıçğöşü")


def _tr_fold(s: str) -> str:
    return s.translate(_TR_MAP).lower()


def _strip_suffix(token: str) -> str:
    """Strip apostrophe suffixes ("Burak'a" -> "burak") and trailing
    case endings well enough for roster matching. Not full morphology —
    roster names are short and distinctive, prefix matching suffices."""
    token = _tr_fold(token.strip(".,!?;:"))
    return token.split("'")[0]


def resolve_owner(owner_raw: str, roster: list[str]) -> str | None:
    """Match a spoken owner string against the participant roster.

    A roster name matches if it equals the stripped token or is a prefix of it
    (agglutination: "Burak'a", "Burakların"). First unambiguous hit wins."""
    if not owner_raw:
        return None
    candidates = {_strip_suffix(t) for t in owner_raw.split()}
    hits = []
    for name in roster:
        folded = _tr_fold(name)
        first = folded.split()[0]
        for c in candidates:
            if c == folded or c == first or (len(first) >= 3 and c.startswith(first)):
                hits.append(name)
                break
    return hits[0] if len(hits) == 1 else None


# --------------------------------------------------------------- date parsing
_WEEKDAYS = ["pazartesi", "salı", "çarşamba", "perşembe", "cuma",
             "cumartesi", "pazar"]


def resolve_due(due_raw: str, meeting_date: date) -> str | None:
    """Resolve common relative Turkish due expressions to an ISO date.

    Handles: bugün, yarın, weekday names ("Cuma", "Cuma'ya kadar"),
    "önümüzdeki hafta", "hafta sonu", "ay sonu", "N gün içinde",
    and explicit dd.mm(.yyyy). Returns None when ambiguous — the composite
    confidence then routes the item to mandatory human review."""
    if not due_raw:
        return None
    s = _tr_fold(due_raw)

    if "bugün" in s:
        return meeting_date.isoformat()
    if "yarın" in s:
        return (meeting_date + timedelta(days=1)).isoformat()

    m = re.search(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", s)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else meeting_date.year
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None

    m = re.search(r"(\d+)\s*gün", s)
    if m:
        return (meeting_date + timedelta(days=int(m.group(1)))).isoformat()

    for i, wd in enumerate(_WEEKDAYS):
        if wd in s:
            delta = (i - meeting_date.weekday()) % 7
            delta = 7 if delta == 0 else delta          # "Cuma" on a Friday = next Friday
            if "önümüzdeki" in s and delta < 7:
                delta += 7
            return (meeting_date + timedelta(days=delta)).isoformat()

    if "hafta sonu" in s:
        delta = (5 - meeting_date.weekday()) % 7 or 7   # Saturday
        return (meeting_date + timedelta(days=delta)).isoformat()
    if "önümüzdeki hafta" in s or "haftaya" in s:
        delta = 7 - meeting_date.weekday()              # next Monday
        return (meeting_date + timedelta(days=delta + 7 if delta <= 0 else delta)).isoformat()
    if "ay sonu" in s:
        nxt = (meeting_date.replace(day=28) + timedelta(days=4)).replace(day=1)
        return (nxt - timedelta(days=1)).isoformat()

    return None


# --------------------------------------------------------------- contradiction
def check_contradiction(decision_text: str, open_ledger: list[dict]) -> str | None:
    """Flag a likely reversal: token-overlap against open ledger decisions.

    MVP heuristic — in the full product this is LLM call #3 with both texts.
    Returns the conflicting ledger entry id, or None."""
    d = set(re.findall(r"\w+", _tr_fold(decision_text)))
    for entry in open_ledger:
        e = set(re.findall(r"\w+", _tr_fold(entry["text"])))
        overlap = d & e - {"ve", "bir", "için", "ile", "bu", "da", "de"}
        if len(overlap) >= 2:
            return entry["id"]
    return None


# ----------------------------------------------------------------- confidence
def score(item: ActionItem, asr_conf: float,
          units_by_id: dict[int, TranscriptUnit]) -> ActionItem:
    """Composite confidence (design §6) + flags for the review screen."""
    owner_ok = 1.0 if item.owner_resolved else 0.0
    due_ok = 1.0 if item.due_resolved else (0.5 if not item.due_raw else 0.0)

    # Verify the citation: does the evidence actually mention the owner?
    if item.owner_resolved and not evidence_mentions(
            item.evidence_ids, units_by_id, item.owner_resolved.split()[0]):
        owner_ok = 0.5
        item.flags.append("owner_not_in_evidence")

    if not item.owner_resolved and item.owner_raw:
        item.flags.append("owner_unresolved")
    if item.due_raw and not item.due_resolved:
        item.flags.append("due_unresolved")

    item.confidence = round(
        config.W_ASR * asr_conf
        + config.W_EXTRACTION * item.extraction_conf
        + config.W_OWNER * owner_ok
        + config.W_DUE * due_ok, 3)
    return item
