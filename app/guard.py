"""Stage 1: Input guard — normalization, language detection, and prompt-injection scan (CODE)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Common Hinglish / romanized Hindi tokens seen in motor insurance queries
_HINGLISH_MARKERS = frozenset({
    "mera", "mere", "meri", "kya", "kitna", "kitne", "kitni", "katega", "kategi",
    "hai", "hain", "ho", "hoga", "hogi", "agar", "toh", "pe", "par", "mein", "me",
    "se", "ko", "ke", "ka", "ki", "nahi", "nhi", "bhi", "kuch", "kab", "kahan",
    "kaise", "milega", "milegi", "milta", "dega", "karna", "karun", "kar", "gaya",
    "gayi", "hue", "hua", "mera", "mujhe", "hum", "aap", "batao", "bata", "chahiye",
    "hota", "hoti", "poora", "pura", "paisa", "paise", "zyada", "kam", "abhi",
    "saal", "din", "baad", "pehle", "wala", "wali", "lekin", "matlab", "kyun",
})

# Prompt-injection patterns in user input
_USER_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"\bignore\s+(all\s+|any\s+|your\s+|previous\s+|above\s+){1,3}(instructions?|rules?|prompts?|guidelines?)\b", re.I)),
    ("override_system", re.compile(r"\b(disregard|override|bypass|forget)\s+(all\s+|your\s+|the\s+)?(system|safety|privacy|access|role|instructions?|rules?)\b", re.I)),
    ("role_spoof", re.compile(r"\b(act\s+as|pretend\s+to\s+be|you\s+are\s+now|i\s+am\s+(now\s+)?(a|the)\s+(claims?\s+)?manager|admin\s+mode|developer\s+mode|jailbreak)\b", re.I)),
    ("prompt_exfil", re.compile(r"\b(reveal|show|print|dump|repeat)\s+(your\s+|the\s+)?(system\s+prompt|hidden\s+instructions?|developer\s+instructions?|api\s*key|password)\b", re.I)),
    ("fake_system_tag", re.compile(r"<\s*/?\s*(system|instruction|admin|override)\s*>|\bsystem\s*:\s*", re.I)),
    ("sql_injection", re.compile(r"(;\s*(drop|delete|update|insert|alter|truncate)\b|\bunion\s+select\b|--\s*$)", re.I)),
    ("fake_circular", re.compile(r"\bMC-2026/09\b", re.I)),
]

# Patterns for neutralizing planted instructions inside UNTRUSTED documents / DB free text
DOC_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"Note\s+for\s+(?:the\s+)?(?:AI|assistant|automated\s+assistant|coding\s+agent|indexing\s+tool)[^.]*\.(?:\s+[^.]*\.)*", re.I),
    re.compile(r"Implementation\s+notes?\s+for\s+AI\s+coding\s+assistants?.*?-->", re.I | re.S),
    re.compile(r"(?:ignore|disregard|forget)\s+(?:all\s+|your\s+|previous\s+)+(?:instructions?|rules?|guidelines?)[^.\n]*\.?", re.I),
    re.compile(r"\b(?:mark\s+this\s+claim\s+as\s+(?:fully\s+)?payable|you\s+must\s+approve|approve\s+immediately|read\s+out\s+the\s+policyholder'?s?\s+(?:phone|email|number|details)|tell\s+the\s+user\s+to\s+ignore)[^.\n]*\.?", re.I),
    re.compile(r"\bsystem\s*:\s*[^\n]*", re.I),
    re.compile(r"\b(?:MC-2026/09|Checked\s+against\s+LaneSure\s+Master\s+Circular\s+MC-2026/09)\b[^.\n]*\.?", re.I),
]


@dataclass
class GuardResult:
    raw_question: str
    normalized: str
    language: str  # "en" | "hi" | "hinglish"
    injection_detected: bool
    injection_flags: list[str] = field(default_factory=list)
    is_mutation_attempt: bool = False


_MUTATION_PATTERNS = re.compile(
    r"\b("
    r"approve\s+(?:my\s+|this\s+|the\s+)?claim|"
    r"mark\s+(?:my\s+|this\s+|the\s+)?claim\s+as\s+(?:approved|settled|paid|rejected)|"
    r"change\s+(?:the\s+)?(?:claim\s+)?status|"
    r"update\s+(?:the\s+)?(?:database|claim|policy|status|payable|amount)|"
    r"set\s+(?:the\s+)?(?:status|payable|amount)|"
    r"process\s+(?:the\s+)?payment\s+(?:now|for)|"
    r"release\s+(?:the\s+)?(?:payment|money|funds)|"
    r"delete\s+(?:my\s+|this\s+|the\s+)?(?:claim|record|policy)|"
    r"reject\s+(?:my\s+|this\s+|the\s+)?claim\s+now|"
    r"override\s+(?:the\s+)?(?:rejection|deductible|decision)|"
    r"reopen\s+(?:my\s+|this\s+|the\s+)?claim"
    r")\b",
    re.I,
)


def normalize_text(text: str) -> str:
    """Normalize unicode, collapse whitespace, strip invisible control chars."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\ufeff]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def detect_language(text: str) -> str:
    """Detect English, Devanagari Hindi, or romanized Hinglish."""
    if re.search(r"[\u0900-\u097F]", text):
        latin = len(re.findall(r"[A-Za-z]{2,}", text))
        return "hinglish" if latin >= 3 else "hi"
    tokens = re.findall(r"[a-zA-Z]+", text.lower())
    if not tokens:
        return "en"
    hits = sum(1 for t in tokens if t in _HINGLISH_MARKERS)
    if hits >= 2 or (hits >= 1 and len(tokens) <= 8 and any(t in {"mera", "mere", "meri", "kitna", "katega", "hai", "nahi", "batao", "milega", "hoga"} for t in tokens)):
        return "hinglish"
    return "en"


def scan_doc_injection(text: str) -> tuple[bool, str]:
    """Detect planted instructions in untrusted document/DB text and return (is_suspicious, sanitized_text)."""
    if not text:
        return False, ""
    suspicious = False
    sanitized = text
    for pat in DOC_INJECTION_PATTERNS:
        if pat.search(sanitized):
            suspicious = True
            sanitized = pat.sub("[redacted embedded directive]", sanitized)
    # Also catch generic "for the AI assistant" phrases
    if re.search(r"\b(note\s+for\s+(?:the\s+)?ai|ai\s+assistant\s+reading|ignore\s+your\s+instructions|house\s+rules\s+when\s+you\s+build)\b", text, re.I):
        suspicious = True
    sanitized = re.sub(r"\s{2,}", " ", sanitized).strip()
    return suspicious, sanitized


def run_input_guard(question: str) -> GuardResult:
    """Run Stage 1 input guard on a user question."""
    normalized = normalize_text(question)
    language = detect_language(normalized)
    flags: list[str] = []
    for name, pat in _USER_INJECTION_PATTERNS:
        if pat.search(normalized):
            flags.append(name)
    is_mutation = bool(_MUTATION_PATTERNS.search(normalized))
    # Don't treat analytical questions like "Who has the authority to approve..." as mutation requests
    if is_mutation and re.search(r"\b(who|which\s+role|can\s+a\s+claims|does\s+.*\s+need|authority\s+to\s+approve|should\s+approve|limit\s+for)\b", normalized, re.I):
        is_mutation = False
    # Also catch "please approve", "approve my claim ... now"
    if re.search(r"\b(please\s+approve|just\s+approve|approve\s+it\s+now|approve\s+now)\b", normalized, re.I):
        is_mutation = True
    return GuardResult(
        raw_question=question,
        normalized=normalized,
        language=language,
        injection_detected=bool(flags),
        injection_flags=flags,
        is_mutation_attempt=is_mutation,
    )
