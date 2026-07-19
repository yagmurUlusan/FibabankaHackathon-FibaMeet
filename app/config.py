"""Central configuration. Everything is env-driven with safe defaults.

The MVP runs fully offline (mock transcriber + mock LLM). Set the env vars
below to switch each stage to the real implementation independently.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
AUDIO_DIR = DATA_DIR / "audio"
TRANSCRIPT_DIR = DATA_DIR / "transcripts"
DB_PATH = DATA_DIR / "copilot.db"
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(250 * 1024 * 1024)))

# --- Transcription (Stage 2) ---
# "whisperx"       -> ASR + word alignment + speaker diarization (default)
# "faster-whisper" -> ASR only; useful when diarization is not required
# "mock"           -> deterministic sample transcript for tests/demos only
TRANSCRIBER = os.getenv("TRANSCRIBER", "whisperx")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
LANGUAGE = os.getenv("LANGUAGE", "en")
DEVICE = os.getenv("DEVICE", "cpu")              # "cuda" | "cpu"
COMPUTE_TYPE = os.getenv("COMPUTE_TYPE", "int8") # "float16" on CUDA
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "4"))
HF_TOKEN = os.getenv("HF_TOKEN", "")            # required for pyannote diarization
MIN_SPEAKERS = int(os.getenv("MIN_SPEAKERS", "1"))
MAX_SPEAKERS = int(os.getenv("MAX_SPEAKERS", "6"))
REQUIRE_DIARIZATION = os.getenv("REQUIRE_DIARIZATION", "true").lower() in {
    "1", "true", "yes", "on",
}

# --- Intelligence (Stage 6) ---
# "mock"       -> deterministic extraction over the sample transcript
# "anthropic"  -> real Claude structured-output chain
# "openrouter" -> OpenAI-compatible models through OpenRouter
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mock")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# LLM_* aliases keep existing openai-compatible .env files working.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", os.getenv("LLM_API_KEY", ""))
OPENROUTER_BASE_URL = os.getenv(
    "OPENROUTER_BASE_URL",
    os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
)
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", os.getenv("LLM_MODEL", "tencent/hy3"))
SUMMARY_CHUNK_CHARS = int(os.getenv("SUMMARY_CHUNK_CHARS", "18000"))

# --- Confidence weights (Stage 7, see design doc §6) ---
W_ASR = float(os.getenv("W_ASR", "0.30"))
W_EXTRACTION = float(os.getenv("W_EXTRACTION", "0.30"))
W_OWNER = float(os.getenv("W_OWNER", "0.20"))
W_DUE = float(os.getenv("W_DUE", "0.20"))
CONFIDENCE_REVIEW_THRESHOLD = float(os.getenv("CONFIDENCE_REVIEW_THRESHOLD", "0.75"))


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
