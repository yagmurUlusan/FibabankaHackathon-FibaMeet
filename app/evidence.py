"""Stage 3 — Evidence-ID map, and the evidence-grounding contract (design §5).

The single most important invariant in the system:

    The LLM never sees or emits timestamps. It cites unit IDs.
    Timestamps shown to users are *computed* here, from the map,
    so they cannot be hallucinated.

`build_units` decomposes WhisperX segments into atomic word units with stable
integer IDs. Words that WhisperX could not align (dates, money — common in
Turkish business speech) fall back to the enclosing segment's span so every
unit remains locatable.
"""
from __future__ import annotations

from .models import EvidenceSpan, TranscriptUnit


def build_units(segments: list[dict]) -> list[TranscriptUnit]:
    units: list[TranscriptUnit] = []
    uid = 0
    for seg in segments:
        seg_speaker = seg.get("speaker", "SPEAKER_UNK")
        for w in seg.get("words", []):
            units.append(TranscriptUnit(
                id=uid,
                text=w["word"].strip(),
                # segment-span fallback for unalignable tokens
                start=w.get("start", seg["start"]),
                end=w.get("end", seg["end"]),
                speaker=w.get("speaker", seg_speaker),
                align_score=w.get("score"),
            ))
            uid += 1
    return units


def llm_view(units: list[TranscriptUnit],
             speaker_map: dict[str, str] | None = None) -> str:
    """The transcript as the LLM sees it: IDs + speaker + text. No timestamps.

    One line per speaker turn keeps the prompt compact while preserving
    word-level citability: `[SPEAKER] id:word id:word ...`
    """
    speaker_map = speaker_map or {}
    lines: list[str] = []
    current_speaker, buf = None, []
    for u in units:
        name = speaker_map.get(u.speaker, u.speaker)
        if name != current_speaker:
            if buf:
                lines.append(f"[{current_speaker}] " + " ".join(buf))
            current_speaker, buf = name, []
        buf.append(f"{u.id}:{u.text}")
    if buf:
        lines.append(f"[{current_speaker}] " + " ".join(buf))
    return "\n".join(lines)


def resolve_span(evidence_ids: list[int],
                 units_by_id: dict[int, TranscriptUnit],
                 speaker_map: dict[str, str] | None = None) -> EvidenceSpan:
    """Deterministically compute the span for a set of cited unit IDs."""
    speaker_map = speaker_map or {}
    cited = [units_by_id[i] for i in evidence_ids if i in units_by_id]
    if not cited:
        raise ValueError("no valid evidence ids cited")
    scores = [u.align_score for u in cited if u.align_score is not None]
    label = cited[0].speaker
    return EvidenceSpan(
        start=min(u.start for u in cited),
        end=max(u.end for u in cited),
        speaker=speaker_map.get(label, label),
        text=" ".join(u.text for u in sorted(cited, key=lambda u: u.id)),
        asr_conf=(sum(scores) / len(scores)) if scores else 0.5,
    )


def evidence_mentions(evidence_ids: list[int],
                      units_by_id: dict[int, TranscriptUnit],
                      needle: str) -> bool:
    """Does any cited unit contain `needle`? Used to verify owner claims
    against the citation itself (the citation is validated, not just shown).
    Turkish-aware lowercase: İ->i, I->ı before casefold."""
    n = _tr_lower(needle)
    return any(n in _tr_lower(units_by_id[i].text)
               for i in evidence_ids if i in units_by_id)


def _tr_lower(s: str) -> str:
    return s.replace("İ", "i").replace("I", "ı").lower()
