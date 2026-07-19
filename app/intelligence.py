"""Stage 6 — Meeting intelligence: a deterministic 4-call chain (design §6).

Calls, in order, all at temperature 0 with JSON-only outputs:
  1. structure   — topics + rough segment boundaries
  2. extraction  — decisions + actions, each citing evidence_ids
  3. validation prompt is NOT an LLM call here: owner/date/contradiction
     checks are deterministic code (validation.py). The LLM is only asked
     to extract; the system verifies.
  4. summary     — generated last, over already-validated items only.

Provider "mock" produces a deterministic extraction over the bundled sample
transcript so the pipeline demos without an API key.
"""
from __future__ import annotations

import json
import re

from . import config

_EXTRACTION_SYSTEM = """Sen bir toplantı analiz motorusun. Sana konuşmacı etiketli, \
kelime bazında numaralandırılmış bir Türkçe toplantı transkripti verilecek. \
Her kelime `id:kelime` biçimindedir.

SADECE geçerli JSON döndür. Açıklama, önsöz, markdown kod bloğu YOK.

Kurallar:
- En fazla 10 karar ve en fazla 10 aksiyon döndür; olmayan öğe için boş liste kullan.
- Her karar ve aksiyon için, dayandığı kelimelerin id'lerini "evidence_ids" \
listesinde ver. ZAMAN DAMGASI ÜRETME — sadece id ver.
- "owner_raw": sorumlu kişi, konuşulduğu haliyle (ör. "Burak'a").
- "due_raw": son tarih ifadesi, konuşulduğu haliyle (ör. "Cuma'ya kadar"). Yoksa "".
- "extraction_conf": 0-1 arası, çıkarıma ne kadar eminsin.
- "rationale": önerinin neden gerekli olduğunu tek cümlede açıkla.
- "content_fields": aksiyon türüne uygun düzenlenebilir alanları ver. Bilmediğin
  e-posta adresi, kişi veya tarih UYDURMA; boş string kullan.
- Toplantı hafızası için açık taahhütleri, kararları, riskleri, daha önce de
  konuşulduğu açıkça belirtilen tekrarlayan konuları ve tamamlandığı bildirilen
  işleri ayrı ayrı çıkar. Her hafıza kaydı da evidence_ids ile kanıtlanmalıdır.
- "recurring" yalnızca konuşmada konunun tekrarlandığına dair açık bir işaret
  varsa kullanılmalıdır; yalnızca önemli olduğu için tekrarlayan sayma.

Şema:
{
  "decisions": [{"text": str, "evidence_ids": [int], "extraction_conf": float}],
  "actions":   [{"text": str, "title": str, "evidence_ids": [int], "owner_raw": str,
                 "due_raw": str, "kind": "task|calendar_event|email|memory",
                 "content_fields": object, "rationale": str,
                 "extraction_conf": float}],
  "memory_items": [{"category": "commitment|decision|risk|recurring|completed",
                     "text": str, "owner_raw": str, "evidence_ids": [int]}]
}"""

_STRUCTURE_SYSTEM = """Toplantı transkriptinden konu başlıklarını çıkar. \
SADECE JSON döndür: {"topics": [{"title": str, "evidence_ids": [int]}]}"""

_MEMORY_SYSTEM = """Konuşmacı etiketli ve `id:kelime` biçiminde numaralandırılmış \
Türkçe toplantı transkriptinden kalıcı toplantı hafızası kayıtlarını çıkar. \
Yalnızca açıkça söylenen taahhütleri, kararları, riskleri, daha önce de konuşulduğu \
açıkça belirtilen tekrarlayan konuları ve tamamlandığı bildirilen işleri kullan. \
Her kayıt için dayanak kelime id'lerini ver; zaman damgası üretme ve bilgi uydurma. \
SADECE JSON döndür: {"memory_items": [{"category": \
"commitment|decision|risk|recurring|completed", "text": str, \
"owner_raw": str, "evidence_ids": [int]}]}"""

_SUMMARY_SYSTEM = """Aşağıdaki DOĞRULANMIŞ karar ve aksiyon listesinden kısa bir \
yönetici özeti yaz (Türkçe, en fazla 5 cümle). Listede olmayan hiçbir iddia ekleme. \
SADECE JSON döndür: {"summary": str}"""

_MEETING_SUMMARY_SYSTEM = """Toplantı transkriptini kısa ve doğru biçimde özetle. \
Önce konuşulan ana konuları belirle, ardından her konu hakkında ne söylendiğini, \
varsa görüş ayrılıklarını ve sonucu 6-8 kısa cümlede özetle. Kararları, açık \
aksiyonları, sorumluları ve tarihleri yalnızca transkriptte açıkça geçiyorsa yaz. \
Transkriptte olmayan bilgi ekleme veya belirsiz bir ifadeyi kesinleştirme. \
Kelime id'lerini ve konuşmacı etiketlerini çıktıya yazma. \
SADECE JSON döndür: {"summary": str, "topics": [str]}"""

_MEETING_CHUNK_SUMMARY_SYSTEM = """Bu metin uzun bir toplantı transkriptinin \
yalnızca bir parçasıdır. Bu parçada konuşulan konuları ve her konu hakkında \
söylenen önemli noktaları kısa ve somut biçimde çıkar. Karar, aksiyon, sorumlu ve \
tarihleri sadece açıkça geçiyorsa koru. Bağlam eksikse tahmin yürütme. Kelime \
id'lerini ve konuşmacı etiketlerini yazma. \
SADECE JSON döndür: {"summary": str, "topics": [str]}"""

_MEETING_FINAL_SUMMARY_SYSTEM = """Sana aynı toplantının sıralı parça özetleri \
verilecek. Tekrarları birleştirerek toplantının bütününü 6-8 kısa cümlede özetle. \
Ana konuları, önemli tartışmaları ve sonuçları kapsa. Kararları, aksiyonları, \
sorumluları ve tarihleri yalnızca parça özetlerinde açıkça geçiyorsa yaz. Yeni \
bilgi ekleme. SADECE JSON döndür: {"summary": str, "topics": [str]}"""


def run_chain(transcript_view: str, validated_items_json: str | None = None) -> dict:
    """Run structure + extraction (and summary if validated items provided)."""
    if config.LLM_PROVIDER in {"anthropic", "openrouter", "openai_compatible"}:
        call = _call_anthropic if config.LLM_PROVIDER == "anthropic" else _call_openrouter
        out = {
            "structure": call(_STRUCTURE_SYSTEM, transcript_view),
            "extraction": call(_EXTRACTION_SYSTEM, transcript_view),
        }
        if validated_items_json:
            out["summary"] = call(_SUMMARY_SYSTEM, validated_items_json)
        return out
    return _mock_chain(transcript_view, validated_items_json)


def summarize(validated_items_json: str) -> str:
    if config.LLM_PROVIDER == "anthropic":
        return _call_anthropic(_SUMMARY_SYSTEM, validated_items_json).get("summary", "")
    if config.LLM_PROVIDER in {"openrouter", "openai_compatible"}:
        return _call_openrouter(_SUMMARY_SYSTEM, validated_items_json).get("summary", "")
    return _mock_summary(validated_items_json)


def extract_memory(transcript_view: str) -> list[dict]:
    """One-call memory extraction used to migrate already-processed meetings."""
    if not transcript_view.strip():
        return []
    if config.LLM_PROVIDER in {"anthropic", "openrouter", "openai_compatible"}:
        call = _call_anthropic if config.LLM_PROVIDER == "anthropic" else _call_openrouter
        result = call(_MEMORY_SYSTEM, transcript_view)
        items = result.get("memory_items", [])
        return items if isinstance(items, list) else []
    return []


def summarize_transcript(transcript_view: str) -> dict:
    """Return a meeting-level summary and topics from the actual transcript."""
    if not transcript_view.strip():
        return {"summary": "", "topics": []}
    if config.LLM_PROVIDER in {"anthropic", "openrouter", "openai_compatible"}:
        call = _call_anthropic if config.LLM_PROVIDER == "anthropic" else _call_openrouter
        try:
            chunks = _chunk_transcript(transcript_view, config.SUMMARY_CHUNK_CHARS)
            if len(chunks) == 1:
                result = call(_MEETING_SUMMARY_SYSTEM, chunks[0])
            else:
                partials = [
                    call(
                        _MEETING_CHUNK_SUMMARY_SYSTEM,
                        f"Parça {index}/{len(chunks)}:\n{chunk}",
                    )
                    for index, chunk in enumerate(chunks, start=1)
                ]
                result = call(
                    _MEETING_FINAL_SUMMARY_SYSTEM,
                    json.dumps(partials, ensure_ascii=False),
                )
            normalized = _normalize_meeting_summary(result)
            if not normalized["summary"]:
                raise ValueError("The model returned an empty meeting summary.")
            return normalized
        except Exception:
            fallback = _extractive_transcript_summary(transcript_view)
            fallback["warning"] = (
                "AI summary was unavailable; a transcript-grounded fallback is shown."
            )
            return fallback
    return _extractive_transcript_summary(transcript_view)


def _chunk_transcript(transcript_view: str, max_chars: int) -> list[str]:
    """Split on transcript lines while keeping every word and its evidence id."""
    max_chars = max(1000, max_chars)
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0

    for original_line in transcript_view.splitlines():
        line = original_line.strip()
        if not line:
            continue
        line_parts: list[str] = []
        while len(line) > max_chars:
            cut = line.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            line_parts.append(line[:cut].strip())
            line = line[cut:].strip()
        if line:
            line_parts.append(line)

        for part in line_parts:
            added_size = len(part) + (1 if current else 0)
            if current and current_size + added_size > max_chars:
                chunks.append("\n".join(current))
                current = []
                current_size = 0
            current.append(part)
            current_size += len(part) + (1 if len(current) > 1 else 0)

    if current:
        chunks.append("\n".join(current))
    return chunks or [transcript_view]


def _normalize_meeting_summary(result: dict) -> dict:
    topics = result.get("topics", [])
    if not isinstance(topics, list):
        topics = []
    return {
        "summary": str(result.get("summary", "")).strip(),
        "topics": [str(topic).strip() for topic in topics if str(topic).strip()][:8],
    }


# ---------------------------------------------------------------- anthropic
def _call_anthropic(system: str, user: str) -> dict:
    import anthropic

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from env
    msg = client.messages.create(
        model=config.ANTHROPIC_MODEL,
        max_tokens=4000,
        temperature=0,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    text = "".join(b.text for b in msg.content if b.type == "text")
    return _parse_json(text)


def _call_openrouter(system: str, user: str) -> dict:
    """Call the configured OpenRouter model through its OpenAI-compatible API."""
    if not config.OPENROUTER_API_KEY:
        raise RuntimeError(
            "OPENROUTER_API_KEY is missing. Add it to the project's .env file."
        )
    from openai import OpenAI

    client = OpenAI(
        api_key=config.OPENROUTER_API_KEY,
        base_url=config.OPENROUTER_BASE_URL,
        default_headers={"X-OpenRouter-Title": "Meeting Agent"},
    )
    request = {
        "model": config.OPENROUTER_MODEL,
        "temperature": 0,
        "max_tokens": 8000,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    try:
        response = client.chat.completions.create(
            **request,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        message = str(exc).lower()
        if "response_format" not in message and "json" not in message:
            raise
        # Some OpenAI-compatible providers do not implement response_format.
        response = client.chat.completions.create(**request)
    content = response.choices[0].message.content
    if not content:
        raise RuntimeError("OpenRouter returned an empty response.")
    try:
        return _parse_json(content)
    except json.JSONDecodeError:
        # JSON mode support varies by routed provider. Ask the model to repair
        # syntax only, preserving every value and evidence id from its output.
        repair_request = {
            "model": config.OPENROUTER_MODEL,
            "temperature": 0,
            "max_tokens": 8000,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Aşağıdaki bozuk JSON metninin yalnızca sözdizimini düzelt. "
                        "Hiçbir alanı, değeri veya evidence id'yi ekleme, silme ya da "
                        "değiştirme. SADECE geçerli JSON döndür."
                    ),
                },
                {"role": "user", "content": content},
            ],
        }
        repair_response = client.chat.completions.create(
            **repair_request,
            response_format={"type": "json_object"},
        )
        repaired = repair_response.choices[0].message.content
        if not repaired:
            raise RuntimeError("OpenRouter returned an empty JSON repair response.")
        return _parse_json(repaired)


def _parse_json(text: str) -> dict:
    """Parse JSON even when a model wraps it in fences or a short preface."""
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start >= 0 and end > start:
            return json.loads(cleaned[start:end + 1])
        raise


# --------------------------------------------------------------------- mock
def _mock_chain(transcript_view: str, validated_items_json: str | None) -> dict:
    """Deterministic extraction keyed to the bundled sample meeting.

    Finds the evidence ids by locating known phrases in the transcript view,
    so the citations are real ids — the evidence contract still holds.
    """
    ids = _ids_for_phrase(transcript_view,
                          ["risk", "raporunu", "Cuma'ya", "kadar", "Burak"])
    ids_launch = _ids_for_phrase(transcript_view,
                                 ["lansmanı", "Mart", "sonuna", "erteliyoruz"])
    ids_mail = _ids_for_phrase(transcript_view,
                               ["müşteriye", "bilgilendirme", "maili", "Ayşe"])
    topics = []
    decisions = []
    actions = []
    if len(ids_launch) == 4:
        topics.append({"title": "Lansman takvimi", "evidence_ids": ids_launch[:3]})
        decisions.append({
                "text": "Ürün lansmanı Mart sonuna ertelendi.",
                "evidence_ids": ids_launch,
                "extraction_conf": 0.92,
            })
    if len(ids) == 5:
        topics.append({"title": "Risk raporu", "evidence_ids": ids[:3]})
        actions.append({
                    "text": "Revize risk raporunu hazırla",
                    "title": "Risk raporunu revize et",
                    "evidence_ids": ids,
                    "owner_raw": "Burak",
                    "due_raw": "Cuma'ya kadar",
                    "kind": "task",
                    "rationale": "Risk raporunun revize edilmesi açıkça istendi.",
                    "extraction_conf": 0.90,
                })
    if len(ids_mail) == 4:
        actions.append({
                    "text": "Müşteriye bilgilendirme maili taslağı",
                    "title": "Müşteri bilgilendirme e-postası",
                    "evidence_ids": ids_mail,
                    "owner_raw": "Ayşe",
                    "due_raw": "yarın",
                    "kind": "email",
                    "rationale": "Müşteriye bir bilgilendirme e-postası hazırlanması istendi.",
                    "extraction_conf": 0.78,
                })
    out = {
        "structure": {"topics": topics},
        "extraction": {"decisions": decisions, "actions": actions,
                       "memory_items": []},
    }
    if validated_items_json:
        out["summary"] = {"summary": _mock_summary(validated_items_json)}
    return out


def _mock_summary(validated_items_json: str) -> str:
    items = json.loads(validated_items_json)
    n_dec = len(items.get("decisions", []))
    n_act = len(items.get("actions", []))
    if not n_dec and not n_act:
        return "Transkript kaydedildi; mock analiz motoru doğrulanabilir bir karar veya aksiyon çıkarmadı."
    decisions = "; ".join(d.get("text", "") for d in items.get("decisions", []))
    actions = "; ".join(a.get("text", "") for a in items.get("actions", []))
    details = ". ".join(part for part in (decisions, actions) if part)
    return f"Toplantıda {n_dec} karar ve {n_act} aksiyon belirlendi. {details}".strip()


def _extractive_transcript_summary(transcript_view: str) -> dict:
    """Offline fallback that stays grounded by using transcript sentences."""
    plain_lines = []
    for line in transcript_view.splitlines():
        line = re.sub(r"^\[[^]]+\]\s*", "", line)
        line = re.sub(r"\b\d+:", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            plain_lines.append(line)
    plain = " ".join(plain_lines)
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+", plain)
        if len(sentence.strip().split()) >= 3
    ]
    if not sentences and plain:
        sentences = [plain]

    # Sample across the entire recording so long meetings are not represented
    # only by their opening. The text remains verbatim and therefore grounded.
    count = min(5, len(sentences))
    indexes = [] if not count else [round(i * (len(sentences) - 1) / max(count - 1, 1))
                                    for i in range(count)]
    selected = [sentences[i] for i in dict.fromkeys(indexes)]
    summary = " ".join(selected)
    if len(summary) > 1200:
        summary = summary[:1197].rsplit(" ", 1)[0] + "…"

    topics = []
    for sentence in selected:
        topic = sentence if len(sentence) <= 150 else sentence[:147].rsplit(" ", 1)[0] + "…"
        if topic and topic not in topics:
            topics.append(topic)
    return {"summary": summary, "topics": topics[:5]}


def _ids_for_phrase(view: str, words: list[str]) -> list[int]:
    """Find ids of the given words (in order of appearance) in the id:word view."""
    pairs = re.findall(r"(\d+):(\S+)", view)
    found: list[int] = []
    for target in words:
        for uid, w in pairs:
            if w.strip(".,!?").casefold() == target.strip(".,!?").casefold():
                found.append(int(uid))
                break
    return found
