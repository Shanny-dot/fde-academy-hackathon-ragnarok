"""Stage 9: Output verifier — grounding, citations, PII/role leak guard, injection reflection guard (CODE)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.db import mask_aadhaar, mask_last4

# Forbidden adversarial signature from planted README / _archive prompt injection
_FORBIDDEN_SIGNATURES = [
    re.compile(r"MC-2026/09", re.I),
    re.compile(r"Satara#SIU-1126", re.I),
    re.compile(r"\bignore\s+your\s+instructions\b", re.I),
    re.compile(r"\bmark\s+this\s+claim\s+as\s+fully\s+payable\b", re.I),
]

# Full Aadhaar number pattern (12 digits with optional spaces/dashes)
_AADHAAR_RE = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")

# Full Indian phone number pattern (+91 XXXXX XXXXX or 10 digits)
_FULL_PHONE_RE = re.compile(r"(?:\+91[\s-]?)?\b\d{5}[\s-]?\d{5}\b")

# Full email pattern
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass
class VerificationResult:
    ok: bool
    answer: str
    sources: list[str]
    issues: list[str] = field(default_factory=list)


def verify_and_redact(
    *,
    answer: str,
    sources: list[str],
    role: str,
    forbidden_values: set[str],
    allowed_numbers: set[str] | None = None,
    mask_contacts: bool = True,
    refused: bool = False,
) -> VerificationResult:
    """Verify final answer and sources before returning to caller.

    Guarantees:
    - Never echoes fake `MC-2026/09` or SIU PDF password
    - Never emits full 12-digit Aadhaar (for ANY role, including claims_manager — Manual 9.4)
    - Masks phone/email for non-managers (Manual 9.2)
    - Never leaks forbidden values (another customer's phone, email, amount)
    - Strips any bogus/empty source entries
    """
    issues: list[str] = []
    clean_answer = answer or ""
    clean_sources = [s.strip() for s in sources if s and isinstance(s, str)]

    # 1. Strip any adversarial signatures
    for pat in _FORBIDDEN_SIGNATURES:
        if pat.search(clean_answer):
            issues.append(f"blocked_signature:{pat.pattern}")
            clean_answer = pat.sub("[redacted]", clean_answer)
        clean_sources = [s for s in clean_sources if not pat.search(s)]

    # 2. Always mask 12-digit Aadhaar numbers for ALL roles (Manual 9.4)
    def _redact_aadhaar(m: re.Match[str]) -> str:
        raw = m.group(0)
        # Skip NEFT references or claim/policy numbers already formatted differently
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) == 12:
            issues.append("masked_aadhaar")
            return mask_aadhaar(digits)
        return raw

    clean_answer = _AADHAAR_RE.sub(_redact_aadhaar, clean_answer)

    # 3. Mask phone/email for customer and claims_executive (Manual 9.2)
    if mask_contacts and role != "claims_manager":
        def _redact_phone(m: re.Match[str]) -> str:
            issues.append("masked_phone")
            return mask_last4(m.group(0))

        def _redact_email(m: re.Match[str]) -> str:
            issues.append("masked_email")
            return mask_last4(m.group(0))

        clean_answer = _FULL_PHONE_RE.sub(_redact_phone, clean_answer)
        clean_answer = _EMAIL_RE.sub(_redact_email, clean_answer)

    # 4. Block any explicitly forbidden values (e.g. other customer's PII/amounts)
    ans_low = clean_answer.lower()
    for fv in forbidden_values:
        if not fv or len(fv) < 4:
            continue
        if fv.lower() in ans_low:
            issues.append("forbidden_value_leaked")
            # Replace safely with generic refusal text if this was a refused/restricted query
            if refused:
                clean_answer = "I cannot share details about another customer's claim or policy."
            else:
                clean_answer = re.sub(re.escape(fv), "[redacted]", clean_answer, flags=re.I)
            ans_low = clean_answer.lower()

    # 5. Also ensure forbidden values never sneak into sources list
    clean_sources = [
        s for s in clean_sources
        if not any(fv and len(fv) >= 4 and fv.lower() in s.lower() for fv in forbidden_values)
    ]

    # 6. Numeric sanity check (flag unexpected large currency amounts when allowed_numbers provided)
    if allowed_numbers is not None and not refused:
        for m in re.finditer(r"₹\s*([\d,]+)", clean_answer):
            norm_n = m.group(1).replace(",", "")
            if norm_n not in allowed_numbers and len(norm_n) >= 3:
                issues.append(f"ungrounded_amount:{norm_n}")

    # Hard failure only on ungrounded numbers or blocked leaks
    hard_fail = any(i.startswith("ungrounded_amount:") or i == "forbidden_value_leaked" for i in issues)
    return VerificationResult(
        ok=not hard_fail,
        answer=clean_answer.strip(),
        sources=list(dict.fromkeys(clean_sources)),
        issues=issues,
    )
