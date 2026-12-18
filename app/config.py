"""Application configuration loaded from environment variables and app/.env."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent


def load_dotenv() -> None:
    """Load app/.env and repo .env if present; existing environment variables always win."""
    for candidate in (APP_DIR / ".env", REPO_DIR / ".env"):
        if candidate.is_file():
            for raw_line in candidate.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and val:
                    os.environ.setdefault(key, val)


load_dotenv()

# Scenario date specified by hackathon/DATA.md ("Treat 'today' in any question as that date.")
SCENARIO_DATE = date.fromisoformat(os.environ.get("SCENARIO_DATE", "2026-12-18"))


def get_data_dir() -> Path:
    """Return active DATA_DIR (re-evaluated dynamically so hidden tests can override)."""
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return (REPO_DIR / "data").resolve()


def get_documents_dir() -> Path:
    return get_data_dir() / "documents"


def get_db_path() -> Path:
    return get_data_dir() / "database" / "lanesure_claims.db"


def get_index_dir() -> Path:
    env_idx = os.environ.get("INDEX_DIR")
    if env_idx:
        return Path(env_idx).resolve()
    return get_data_dir() / ".rag_index"


def get_ocr_corrections_path() -> Path:
    return get_data_dir() / "ocr_corrections.json"


def get_llm_chain() -> list[tuple[str, str, str]]:
    """Parse LLM_CHAIN / LLM_PRIMARY / LLM_BACKUP into list of (base_url, model, key_env_name)."""
    entries: list[tuple[str, str, str]] = []
    for var in ("LLM_PRIMARY", "LLM_BACKUP"):
        raw = os.environ.get(var, "").strip()
        if raw and raw.count("|") == 2:
            parts = tuple(p.strip() for p in raw.split("|", 2))
            entries.append(parts)  # type: ignore[arg-type]

    chain_raw = os.environ.get("LLM_CHAIN", "").strip()
    for item in chain_raw.split(","):
        item = item.strip()
        if item.count("|") == 2:
            parts = tuple(p.strip() for p in item.split("|", 2))
            if parts not in entries:
                entries.append(parts)  # type: ignore[arg-type]
    return entries


LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "20"))
LLM_MOCK = os.environ.get("LLM_MOCK", "").lower() in ("1", "true", "yes")
DEBUG_TRACE = os.environ.get("DEBUG_TRACE", "true").lower() in ("1", "true", "yes")
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "3600"))
PORT = int(os.environ.get("PORT", "8000"))

# Sarvam AI Voice (Hinglish/English STT + TTS)
SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "").strip()
SARVAM_STT_MODEL = os.environ.get("SARVAM_STT_MODEL", "saarika:v2.5").strip()
SARVAM_TTS_MODEL = os.environ.get("SARVAM_TTS_MODEL", "bulbul:v3").strip()
SARVAM_TTS_SPEAKER = os.environ.get("SARVAM_TTS_SPEAKER", "priya").strip()

# Metro cities strictly per Motor Claims Manual section 1.14
METRO_CITIES = frozenset({"mumbai", "delhi", "bengaluru", "chennai", "kolkata", "hyderabad"})

# Region mappings strictly per Motor Claims Manual sections 1.23 & 1.24
REGION_WEST_3 = frozenset({"pune", "kolhapur", "satara"})
REGION_NORTH_2 = frozenset({"delhi", "gurugram", "noida", "ghaziabad"})
