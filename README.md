# Decision-to-Action Copilot

Converts Turkish meeting recordings into traceable decisions, assigned actions,
deadlines and human-approved follow-up operations. Built on WhisperX for
word-level, speaker-attributed transcription.

Design doc: `decision-to-action-copilot-pipeline-design.md` (module names map
1:1 to its stages).

## The core invariant

The LLM never sees or emits timestamps. It cites transcript unit IDs; the
system computes evidence spans from those IDs (`app/evidence.py`). Every
timestamp a user sees is derived, so it cannot be hallucinated.

## Run it locally (no GPU or API key required for transcription)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. The FibaMeet interface provides Dashboard,
Meetings, Approvals, History, and Profile views. Select **Add meeting**, enter the
meeting metadata, and upload either:

- a voice recording (`mp3`, `wav`, `m4a`, `mp4`, `webm`, `ogg`, `flac`, `aac`),
  which enters the configured transcription pipeline; or
- a transcript (`txt`, `md`, `vtt`, `srt`), which bypasses speech recognition
  and is stored directly as the evidence-addressable transcript.

In **Approvals**, email and calendar actions use **Approve & open**. An approved
email opens the computer's default mail composer with its editable recipients,
subject, and body filled in; the user still clicks Send. An approved calendar
action downloads a standard `.ics` draft containing its date/time, location,
description, and email attendees. Open that file to review and add it with the
default calendar application. Browsers do not allow a web page to silently add
an event, so the final import remains a user action.

Each meeting detail also contains an evidence-grounded **Toplantı Hafızası**
box. Commitments, decisions, risks, recurring topics, and completed items are
carried into the global memory view with their source meeting, recording time,
file, and participants. Reviewers can keep each record active, suspend it, or
mark it done; those status changes are persisted and audited.

Audio and MP4 files are transcribed locally with WhisperX, then word-aligned and
speaker-diarized with pyannote. The first real upload downloads the selected
models, so it takes longer than later uploads. The default `small` model with
`DEVICE=cpu`, `COMPUTE_TYPE=int8`, and `BATCH_SIZE=4` is practical on a Mac;
long recordings can still take time. Text uploads do not use speech recognition.
If an older audio transcript contains only `SPEAKER_UNK`, the Meetings view now
shows **Diarize speakers**. It reuses the saved transcript and recording, assigns
speaker labels, and preserves existing actions and audit history.

## Switch on the real components

Each stage flips independently via env vars. WhisperX is the default and runs
on CPU/Mac; CUDA is optional. Before diarization, create a free Hugging Face read
token and accept the agreement at
https://huggingface.co/pyannote/speaker-diarization-community-1. Then put this in
`.env`:

```bash
TRANSCRIBER=whisperx
HF_TOKEN=hf_...
REQUIRE_DIARIZATION=true
DEVICE=cpu
COMPUTE_TYPE=int8
BATCH_SIZE=4
# optional on a suitable NVIDIA machine:
# WHISPER_MODEL=large-v3 DEVICE=cuda COMPUTE_TYPE=float16

# Real Claude extraction chain
pip install anthropic
export LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=sk-ant-...

# OpenRouter / Tencent Hy3 settings in .env
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-v1-...
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
OPENROUTER_MODEL=tencent/hy3
```

Then upload real audio or an existing text transcript to a meeting:

```bash
curl -X POST http://127.0.0.1:8000/meetings \
  -H 'Content-Type: application/json' \
  -d '{"title":"Sprint planlama","meeting_date":"2026-07-15",
       "participants":["Burak Yılmaz","Ayşe Demir"],"consent_recorded":true}'
curl -X POST http://127.0.0.1:8000/meetings/<ID>/source -F file=@meeting.mp3
# or: -F file=@meeting.txt (text goes directly to the transcript stage)
```

## Project layout

```
app/
  config.py         env-driven settings, confidence weights
  models.py         entities + item state machine (execution unreachable without approval)
  db.py             SQLite persistence, append-only audit log, decision ledger
  transcription.py  Stage 2 — WhisperX pipeline (mock fallback)
  evidence.py       Stage 3 + §5 — evidence-ID map, deterministic span resolution
  intelligence.py   Stage 6 — deterministic LLM chain (Anthropic / mock)
  validation.py     Stage 7 — owner + Turkish date resolution, contradiction, confidence
  pipeline.py       orchestrator: transcribe → extract → validate → pending review
  execution.py      Stage 9 — draft-only, idempotent executor
  main.py           FastAPI: source routing, consent/review gates, UI APIs, audit
static/
  FibaMeet/         supplied FibaMeet design, now used as the live product shell
  meeting-agent-prototype.html
                    previous interface retained as a reference
  app.js            behavior for the previous interface
sample_data/        WhisperX-shaped Turkish sample meeting (drives mock mode)
```

## Safety properties (enforced in code, not convention)

- Consent gate: processing refuses to start without `consent_recorded` (403).
- Human gate: the state machine makes execution unreachable without `approved`;
  there is no bulk approval route or control.
- Draft-only: email opens through `mailto:` and calendar through an RFC 5545
  `.ics` file; nothing sends or imports autonomously.
- Idempotency: re-running a meeting cannot double-create an action.
- Audit: every transition writes an append-only event (actor, before/after).
- Upload boundary: extensions are allow-listed, filenames are stripped to their
  basename, uploads are size-limited, and a meeting accepts only one source.

## Tests

```bash
python -m pytest tests/ -q
```
