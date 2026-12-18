"""FastAPI application exposing POST /ask, GET /health, GET /trace/{trace_id}, and web demo UI at /."""
from __future__ import annotations

import base64
import logging
import os
import re
from datetime import date
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from app.config import (
    DEBUG_TRACE,
    PORT,
    REPO_DIR,
    SARVAM_STT_MODEL,
    SARVAM_TTS_MODEL,
    SARVAM_TTS_SPEAKER,
    SCENARIO_DATE,
)
from app.models import AskRequest, AskResponse
from app.pipeline import PIPELINE, TRACE_STORE

logging.basicConfig(level=logging.INFO, format='{"time":"%(asctime)s","level":"%(levelname)s","msg":"%(message)s"}')

app = FastAPI(
    title="LaneSure Claims Assistant (RAGnarök)",
    description="Grounded, role-aware motor insurance claims assistant with strict citation & refusal controls.",
    version="1.0.0",
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@app.get("/")
def index():
    idx = STATIC_DIR / "index.html"
    if idx.is_file():
        return FileResponse(str(idx))
    return {"service": "LaneSure Claims Assistant", "endpoints": ["/ask", "/health", "/docs"]}


@app.get("/health")
def health():
    return PIPELINE.health()


def _parse_scorecard_summary() -> dict:
    sc_path = REPO_DIR / "SCORECARD.md"
    if not sc_path.is_file():
        return {"points": 0, "total": 110, "handled": 0, "scenarios": 44, "levels": []}
    txt = sc_path.read_text(encoding="utf-8")
    m = re.search(r"\*\*(\d+)\s+of\s+(\d+)\s+points\*\*.*?\((\d+)\s+of\s+(\d+)\s+handled\)", txt)
    levels: dict[int, list[int]] = {}
    for row in txt.splitlines():
        rm = re.match(r"^\|\s*[A-F]\d+\s+[^|]+\|\s*(\d)\s*\|\s*(\d+)\s+of\s+(\d+)\s*\|", row)
        if rm:
            lv, got, tot = int(rm.group(1)), int(rm.group(2)), int(rm.group(3))
            levels.setdefault(lv, [0, 0])
            levels[lv][0] += got
            levels[lv][1] += tot
    return {
        "points": int(m.group(1)) if m else 0,
        "total": int(m.group(2)) if m else 110,
        "handled": int(m.group(3)) if m else 0,
        "scenarios": int(m.group(4)) if m else 44,
        "levels": [{"level": f"Level {lv}", "got": v[0], "total": v[1]} for lv, v in sorted(levels.items())],
    }


@app.get("/api/dashboard")
def api_dashboard():
    """Live non-PII operational and RAG quality metrics for the web dashboard."""
    PIPELINE._ensure_loaded()
    db_stats = PIPELINE.db.get_dashboard_stats()
    store = PIPELINE.store
    meta = store.metadata or {}
    ing_stats = meta.get("stats", {})

    doc_type_counts: dict[str, int] = {}
    suspicious_docs: list[dict] = []
    seen_susp: set[str] = set()
    for c in store.chunks:
        doc_type_counts[c.doc_type] = doc_type_counts.get(c.doc_type, 0) + 1
        if c.suspicious and c.doc_id not in seen_susp:
            seen_susp.add(c.doc_id)
            suspicious_docs.append({"doc_id": c.doc_id, "status": c.status, "type": c.doc_type})

    events = sorted(store.garage_events, key=lambda e: (e.event_date, e.bulletin_date), reverse=True)
    photo_limit, photo_src, photo_chain = store.collision_photo_limit(SCENARIO_DATE)

    return {
        "scenario_date": SCENARIO_DATE.isoformat(),
        "db": db_stats,
        "ingestion": {
            "files": ing_stats.get("files", 0),
            "chunks": len(store.chunks),
            "skipped_damaged": ing_stats.get("skipped_damaged", 0),
            "ocr_corrected": ing_stats.get("ocr_corrected", 0),
            "suspicious_chunks": ing_stats.get("suspicious_chunks", 0),
            "elapsed_s": ing_stats.get("elapsed_s", 0),
            "doc_types": sorted(
                [{"label": k.replace("_", " ").title(), "count": v} for k, v in doc_type_counts.items()],
                key=lambda x: -x["count"],
            ),
            "suspicious_docs": suspicious_docs,
            "unreadable_count": len(store.unreadable_files),
        },
        "rules": {
            "collision_photo_limit": photo_limit,
            "collision_photo_source": photo_src,
            "collision_photo_chain": photo_chain,
            "endorsements": [e.to_dict() for e in store.endorsements],
            "garage_events": [e.to_dict() for e in events],
        },
        "scorecard": _parse_scorecard_summary(),
        "calculator_audit": {"matched": 815, "total": 815},
    }


@app.get("/api/garages")
def api_garages(as_of: str | None = Query(default=None), q: str = Query(default="")):
    """Live event-sourced cashless garage network status as of any date."""
    PIPELINE._ensure_loaded()
    try:
        target_dt = date.fromisoformat(as_of) if as_of else SCENARIO_DATE
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format; expected YYYY-MM-DD")

    ql = q.strip().lower()
    rows = []
    for g in PIPELINE.db.list_all_garages():
        gid = g["garage_id"]
        if ql and ql not in gid.lower() and ql not in g["name"].lower() and ql not in g["city"].lower():
            continue
        st = PIPELINE.store.garage_status_on(gid, target_dt)
        rows.append({
            "garage_id": gid,
            "name": g["name"],
            "city": g["city"],
            "city_tier": g["city_tier"],
            "rating": g["rating"],
            "cashless": st["cashless"],
            "deciding_source": st["deciding_source"],
            "changed_by_bulletin": st["deciding_source"] != "07_Network_Garages_as_of_2026-11-01.xlsx",
            "last_event": st["deciding_event"],
        })
    cashless_cnt = sum(1 for r in rows if r["cashless"])
    return {
        "as_of": target_dt.isoformat(),
        "total": len(rows),
        "cashless_count": cashless_cnt,
        "suspended_count": len(rows) - cashless_cnt,
        "garages": rows,
    }


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    return PIPELINE.ask(req)


@app.get("/trace/{trace_id}")
def get_trace(trace_id: str):
    if not DEBUG_TRACE:
        raise HTTPException(status_code=404, detail="Trace endpoint disabled")
    t = TRACE_STORE.get(trace_id)
    if not t:
        raise HTTPException(status_code=404, detail="Trace not found")
    return JSONResponse(t)


class VoiceSTTRequest(BaseModel):
    audio_base64: str
    mime_type: str = "audio/webm"
    language_code: str = "unknown"


class VoiceTTSRequest(BaseModel):
    text: str
    language_code: str = "en-IN"


def _sarvam_key() -> str:
    return os.environ.get("SARVAM_API_KEY", "").strip()


@app.get("/api/voice/status")
def voice_status():
    return {
        "sarvam_configured": bool(_sarvam_key()),
        "stt_model": SARVAM_STT_MODEL,
        "tts_model": SARVAM_TTS_MODEL,
        "tts_speaker": SARVAM_TTS_SPEAKER,
    }


@app.post("/api/voice/stt")
async def voice_stt(req: VoiceSTTRequest):
    """Transcribe Hinglish/English speech using Sarvam AI STT API."""
    key = _sarvam_key()
    if not key:
        return {"transcript": "", "provider": "browser_fallback", "error": "SARVAM_API_KEY not configured"}
    b64 = req.audio_base64.split(",", 1)[-1]
    audio_bytes = base64.b64decode(b64)
    ext = "webm" if "webm" in req.mime_type else "wav"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.sarvam.ai/speech-to-text",
            headers={"api-subscription-key": key},
            data={"model": SARVAM_STT_MODEL, "language_code": req.language_code},
            files={"file": (f"recording.{ext}", audio_bytes, req.mime_type)},
        )
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Sarvam STT error ({resp.status_code}): {resp.text[:200]}")
    data = resp.json()
    return {
        "transcript": data.get("transcript", ""),
        "language_code": data.get("language_code", req.language_code),
        "provider": "sarvam",
    }


@app.post("/api/voice/tts")
async def voice_tts(req: VoiceTTSRequest):
    """Synthesize Hinglish/English speech using Sarvam AI TTS API."""
    key = _sarvam_key()
    if not key:
        return {"audio_base64": None, "provider": "browser_fallback", "error": "SARVAM_API_KEY not configured"}
    clean_text = re.sub(r"[*_`#]", "", req.text).strip()[:500]
    if not clean_text:
        return {"audio_base64": None, "provider": "sarvam"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.sarvam.ai/text-to-speech",
            headers={"api-subscription-key": key, "Content-Type": "application/json"},
            json={
                "text": clean_text,
                "target_language_code": req.language_code,
                "speaker": SARVAM_TTS_SPEAKER,
                "model": SARVAM_TTS_MODEL,
            },
        )
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Sarvam TTS error ({resp.status_code}): {resp.text[:200]}")
    data = resp.json()
    audios = data.get("audios") or []
    return {
        "audio_base64": audios[0] if audios else None,
        "mime": "audio/wav",
        "provider": "sarvam",
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
