"""Stage 3: Query rewriter — resolves follow-ups using session state and normalizes Hinglish -> English."""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.llm import LLMClient
from app.permissions import CLAIM_RE, GARAGE_RE, POLICY_RE
from app.session import SessionState

# Deterministic Hinglish -> English token map for zero-LLM / fallback reliability
_HINGLISH_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\btyre\s+pe\b", re.I), "on tyre"),
    (re.compile(r"\bdepreciation\s+kitna\s+katega\b", re.I), "what depreciation percentage applies"),
    (re.compile(r"\bkitna\s+katega\b", re.I), "how much depreciation applies"),
    (re.compile(r"\bkitna\s+milega\b", re.I), "how much will be paid"),
    (re.compile(r"\bkitne\s+din\b", re.I), "how many days"),
    (re.compile(r"\bagar\s+nil\s+dep\s+hai\b", re.I), "if I have the Nil Depreciation add-on"),
    (re.compile(r"\bnil\s+dep\b", re.I), "Nil Depreciation"),
    (re.compile(r"\bmere?\s+claim\s+mein\b", re.I), "in my claim"),
    (re.compile(r"\bmera\s+ncb\b", re.I), "my No Claim Bonus"),
    (re.compile(r"\bek\s+slab\s+kam\b", re.I), "drop by one slab"),
    (re.compile(r"\bpoore?\s+chala\s+jaata\b", re.I), "lost completely"),
    (re.compile(r"\bkya\b", re.I), "what"),
    (re.compile(r"\bnahi\b", re.I), "no"),
    (re.compile(r"\bhoga\b", re.I), "will be"),
    (re.compile(r"\bhai\b", re.I), "is"),
]


@dataclass
class RewriteResult:
    standalone_question: str
    used_llm: bool
    resolved_from_session: bool


def rewrite_question(
    question: str,
    language: str,
    session: SessionState | None,
    llm: LLMClient,
) -> RewriteResult:
    """Rewrite Hinglish or follow-up questions into standalone English for retrieval/routing.

    Preserves exact IDs, numbers, and names. Falls back deterministically if LLM is unavailable.
    """
    standalone = question.strip()
    resolved_from_session = False

    # 1. Deterministic follow-up entity carry-over (never widens access; re-checked in Stage 2!)
    has_claim = bool(CLAIM_RE.search(standalone))
    has_policy = bool(POLICY_RE.search(standalone))
    has_garage = bool(GARAGE_RE.search(standalone))
    is_followup = bool(
        re.match(r"^(and|also|what\s+about|how\s+about|is\s+it|will\s+it|does\s+it|when\s+will|then)\b", standalone, re.I)
        or re.search(r"\b(it|its|that\s+claim|this\s+claim|that\s+policy|that\s+garage|same\s+claim)\b", standalone, re.I)
    )
    if session and is_followup:
        if not has_claim and session.last_claim_no:
            standalone = f"{standalone} (claim {session.last_claim_no})"
            resolved_from_session = True
        elif not has_policy and session.last_policy_no and not has_claim:
            standalone = f"{standalone} (policy {session.last_policy_no})"
            resolved_from_session = True
        elif not has_garage and session.last_garage_id and "garage" in standalone.lower():
            standalone = f"{standalone} (garage {session.last_garage_id})"
            resolved_from_session = True

    # 2. If Hinglish or complex follow-up and LLM is configured, try strict JSON rewrite
    if (language in ("hinglish", "hi") or (session and is_followup)) and llm.is_configured():
        ctx_bits = []
        if session:
            if session.last_claim_no:
                ctx_bits.append(f"last_claim={session.last_claim_no}")
            if session.last_policy_no:
                ctx_bits.append(f"last_policy={session.last_policy_no}")
            if session.last_garage_id:
                ctx_bits.append(f"last_garage={session.last_garage_id}")
        prompt = (
            "Rewrite the user's question into a concise standalone English question for document retrieval. "
            "Preserve ALL IDs, numbers, dates, and names exactly. Do not answer the question.\n"
            f"Session context: {', '.join(ctx_bits) or 'none'}\n"
            f"User question: {question}\n"
            'Respond strictly as JSON: {"standalone": "..."}'
        )
        parsed, _meta = llm.complete_json(prompt, max_tokens=160)
        if parsed and isinstance(parsed.get("standalone"), str) and parsed["standalone"].strip():
            rewritten = parsed["standalone"].strip()
            # Ensure session claim ID wasn't lost
            if session and resolved_from_session and session.last_claim_no and session.last_claim_no not in rewritten.upper():
                rewritten = f"{rewritten} ({session.last_claim_no})"
            return RewriteResult(
                standalone_question=rewritten,
                used_llm=True,
                resolved_from_session=resolved_from_session,
            )

    # 3. Deterministic Hinglish normalization fallback
    if language in ("hinglish", "hi"):
        translated = standalone
        for pat, repl in _HINGLISH_REPLACEMENTS:
            translated = pat.sub(repl, translated)
        standalone = re.sub(r"\s+", " ", translated).strip()

    return RewriteResult(
        standalone_question=standalone,
        used_llm=False,
        resolved_from_session=resolved_from_session,
    )
