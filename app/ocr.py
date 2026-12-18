"""OCR and multimodal extraction helpers with hash-based caching and reviewable corrections.

Priority order for scanned PDFs / images / audio:
1. Reviewable human-verified entry in `data/ocr_corrections.json`
2. Cached extraction under `<INDEX_DIR>/ocr_cache/<sha256>.json`
3. Local Tesseract (`pytesseract` + `pdftoppm`) if installed in the runtime (e.g. Docker container)
4. Embedded PDF text layer (flagged with numeric sanity warnings for review)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.config import get_index_dir, get_ocr_corrections_path

logger = logging.getLogger(__name__)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_ocr_corrections() -> dict[str, dict[str, Any]]:
    path = get_ocr_corrections_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)}
    except Exception as e:
        logger.warning("Failed to load ocr_corrections.json: %s", e)
        return {}


def check_numeric_sanity(text: str) -> list[str]:
    """Flag suspicious OCR numeric artifacts (e.g., letter/digit confusions like 'l,00,000' or '1,6O,000')."""
    warnings: list[str] = []
    if re.search(r"\b(?:Rs\.?|₹|INR)\s*[\dOlIS]{1,3}(?:,[\dOlIS]{2,3})+", text):
        for m in re.finditer(r"(?:Rs\.?|₹|INR)\s*([\dOlIS,]+)", text):
            raw_num = m.group(1)
            if re.search(r"[OlIS]", raw_num):
                warnings.append(f"Suspicious non-digit character in currency amount: {raw_num}")
    # Common Indian OCR confusion: '1,60,000' or 'l,00,000' alongside '5,00,000'
    if re.search(r"\bRs\.?\s*1,60,000\b", text) and re.search(r"\b5,00,000\b", text):
        warnings.append("Check currency digit accuracy: '1,60,000' alongside '5,00,000' (possible 0->6 OCR misread)")
    # Detect garbled scan headers/text ratio
    if text:
        non_alnum = sum(1 for ch in text if not ch.isalnum() and not ch.isspace() and ch not in ".,:;/-()₹%")
        if len(text) > 50 and non_alnum / len(text) > 0.25:
            warnings.append("High symbol noise ratio — scan may be degraded or illegible")
    return warnings


def _cache_path(file_hash: str) -> Path:
    cache_dir = get_index_dir() / "ocr_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{file_hash}.json"


def try_tesseract_pdf(pdf_path: Path, dpi: int = 300) -> str | None:
    """Run pdftoppm + tesseract if both binaries are installed (e.g., in Docker)."""
    if not (shutil.which("tesseract") and shutil.which("pdftoppm")):
        return None
    file_hash = sha256_file(pdf_path)
    cpath = _cache_path(file_hash)
    if cpath.is_file():
        try:
            return json.loads(cpath.read_text(encoding="utf-8")).get("text")
        except Exception:
            pass
    try:
        tmp_dir = cpath.parent / f"tmp_{file_hash[:12]}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        prefix = tmp_dir / "page"
        subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), "-gray", str(pdf_path), str(prefix)],
            check=True,
            capture_output=True,
            timeout=60,
        )
        pages = sorted(tmp_dir.glob("page-*.png"))
        texts = []
        for pg in pages:
            res = subprocess.run(
                ["tesseract", str(pg), "stdout", "--psm", "6"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            texts.append(res.stdout)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        combined = "\n\n".join(texts).strip()
        if combined:
            cpath.write_text(json.dumps({"text": combined, "dpi": dpi}, ensure_ascii=False), encoding="utf-8")
            return combined
    except Exception as e:
        logger.warning("Tesseract OCR failed on %s: %s", pdf_path.name, e)
    return None


def try_tesseract_image(img_path: Path) -> str | None:
    """Run tesseract directly on an image file if installed."""
    if not shutil.which("tesseract"):
        return None
    file_hash = sha256_file(img_path)
    cpath = _cache_path(file_hash)
    if cpath.is_file():
        try:
            return json.loads(cpath.read_text(encoding="utf-8")).get("text")
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["tesseract", str(img_path), "stdout", "--psm", "6"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        text = res.stdout.strip()
        if text:
            cpath.write_text(json.dumps({"text": text}, ensure_ascii=False), encoding="utf-8")
            return text
    except Exception as e:
        logger.warning("Tesseract image OCR failed on %s: %s", img_path.name, e)
    return None
