"""Lightweight secret scanner for pre-commit / CI checks.

Exits non-zero if any tracked or staged file appears to contain an API key or private credential.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

SECRET_PATTERNS = [
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),      # Groq API key
    re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}\b"), # OpenRouter API key
    re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),       # OpenAI-style key
    re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),   # Google Gemini API key
    re.compile(r"BEGIN (?:RSA |EC )?PRIVATE KEY"),
]

SKIP_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".wav", ".xlsx", ".docx", ".db"}


def files_to_scan() -> list[Path]:
    try:
        out = subprocess.check_output(["git", "diff", "--cached", "--name-only"], text=True, stderr=subprocess.DEVNULL)
        staged = [Path(line.strip()) for line in out.splitlines() if line.strip()]
        if staged:
            return staged
    except Exception:
        pass
    root = Path(".").resolve()
    return [
        p for p in root.rglob("*")
        if p.is_file()
        and ".git" not in p.parts
        and ".venv" not in p.parts
        and p.name != ".env"
        and p.suffix.lower() not in SKIP_SUFFIXES
    ]


def main() -> int:
    hits: list[str] = []
    for p in files_to_scan():
        if not p.is_file() or p.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for pat in SECRET_PATTERNS:
            if pat.search(text):
                hits.append(f"{p}: matched {pat.pattern}")
    if hits:
        print("SECRET SCAN FAILED:")
        for h in hits:
            print(" ", h)
        return 1
    print("Secret scan passed (0 potential keys found).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
