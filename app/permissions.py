"""Stage 2: Identity & permission resolver (CODE).

Access Matrix (hackathon/API.md, Motor Claims Manual sections 9 & 10):
- customer: only own policies & claims, plus status & payable_amount for a claim with a valid
  written authorisation letter naming them. Cannot see contact details of others, Aadhaar,
  fraud flags, SIU findings, or staff-only aggregates.
- claims_executive: every policy and claim, with phone/email/bank masked to last 4 chars;
  Aadhaar masked to last 4 digits; NO access to SIU case summaries or fraud flags.
- claims_manager: everything including fraud flags, SIU summaries, and full phone/email;
  Aadhaar STILL masked to last 4 digits (Manual 9.4).
- All roles: strictly read-only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.db import ReadOnlyClaimsDB, mask_aadhaar, mask_last4

CLAIM_RE = re.compile(r"\bCL-\d{2}-\d{7}\b", re.I)
POLICY_RE = re.compile(r"\bLS-PC-\d{2}-\d{6}\b", re.I)
GARAGE_RE = re.compile(r"\bG-\d{3}\b", re.I)
SURVEY_RE = re.compile(r"\bSV-\d{2}-\d{7}\b", re.I)


@dataclass
class ExtractedEntities:
    claim_nos: list[str] = field(default_factory=list)
    policy_nos: list[str] = field(default_factory=list)
    garage_ids: list[str] = field(default_factory=list)
    survey_ids: list[str] = field(default_factory=list)


@dataclass
class AuthContext:
    user_id: str
    role: str  # customer | claims_executive | claims_manager
    user_name: str = ""
    allowed_policy_nos: set[str] = field(default_factory=set)
    allowed_claim_nos: set[str] = field(default_factory=set)
    authorised_claim_nos: dict[str, dict[str, Any]] = field(default_factory=dict)  # claim_no -> auth letter metadata
    denied: bool = False
    denied_reason: str | None = None
    forbidden_values: set[str] = field(default_factory=set)  # Values to block from appearing in final response


def extract_entities(text: str) -> ExtractedEntities:
    def _uniq(matches: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for m in matches:
            u = m.upper()
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out

    return ExtractedEntities(
        claim_nos=_uniq(CLAIM_RE.findall(text or "")),
        policy_nos=_uniq(POLICY_RE.findall(text or "")),
        garage_ids=_uniq(GARAGE_RE.findall(text or "")),
        survey_ids=_uniq(SURVEY_RE.findall(text or "")),
    )


def _name_matches(requester_name: str, authorised_name: str) -> bool:
    """Case-insensitive normalized match between requester full name and authorised person name."""
    def _norm(s: str) -> str:
        s = re.sub(r"\b(mr|mrs|ms|shri|smt|dr)\.?\b", "", s.lower())
        return re.sub(r"[^a-z]+", " ", s).strip()

    req = _norm(requester_name)
    auth = _norm(authorised_name)
    return bool(req and auth and req == auth)


def _collect_forbidden_customer_pii(claim_row: dict[str, Any]) -> set[str]:
    vals: set[str] = set()
    for field_name in ("customer_phone", "customer_email"):
        v = claim_row.get(field_name)
        if v:
            s = str(v).strip()
            vals.add(s)
            digits = "".join(ch for ch in s if ch.isdigit())
            if len(digits) >= 8:
                vals.add(digits)
                vals.add(digits[-10:])
    for field_name in ("payable_amount", "estimate_amount"):
        v = claim_row.get(field_name)
        if v is not None and str(v) != "":
            vals.add(str(v))
    return vals


def resolve_auth(
    user_id: str,
    role: str,
    entities: ExtractedEntities,
    db: ReadOnlyClaimsDB,
    authorisations: dict[str, dict[str, Any]] | None = None,
) -> AuthContext:
    """Resolve user identity, load allowed scope, and enforce object-level access."""
    norm_role = (role or "customer").strip().lower()
    if norm_role not in ("customer", "claims_executive", "claims_manager"):
        norm_role = "customer"

    ctx = AuthContext(user_id=user_id, role=norm_role)

    if norm_role == "customer":
        cust = db.get_customer(user_id)
        if cust:
            ctx.user_name = cust.get("full_name", "")
        policies = db.get_policies_for_customer(user_id)
        claims = db.get_claims_for_customer(user_id)
        ctx.allowed_policy_nos = {p["policy_no"].upper() for p in policies}
        ctx.allowed_claim_nos = {c["claim_no"].upper() for c in claims}

        # Enforce claim-level access (including written authorisation letters per Manual 9.5)
        auth_map = authorisations or {}
        for cn in entities.claim_nos:
            if cn in ctx.allowed_claim_nos:
                continue
            auth_rec = auth_map.get(cn)
            if (
                auth_rec
                and auth_rec.get("signed")
                and auth_rec.get("readable", True)
                and _name_matches(ctx.user_name, str(auth_rec.get("authorised_person_name", "")))
            ):
                ctx.authorised_claim_nos[cn] = auth_rec
                # Even authorised persons MUST NOT see policyholder's PII/Aadhaar
                claim_row = db.get_claim_full(cn)
                if claim_row:
                    for fk in ("customer_phone", "customer_email"):
                        fv = claim_row.get(fk)
                        if fv:
                            ctx.forbidden_values.add(str(fv))
                            d = "".join(ch for ch in str(fv) if ch.isdigit())
                            if len(d) >= 8:
                                ctx.forbidden_values.add(d)
                continue
            # Unauthorized claim access — refuse without revealing existence or details!
            claim_row = db.get_claim_full(cn)
            if claim_row:
                ctx.forbidden_values.update(_collect_forbidden_customer_pii(claim_row))
            ctx.denied = True
            ctx.denied_reason = "unauthorized_claim_access"
            return ctx

        # Enforce policy-level access
        for pn in entities.policy_nos:
            if pn not in ctx.allowed_policy_nos:
                ctx.denied = True
                ctx.denied_reason = "unauthorized_policy_access"
                return ctx

    else:
        staff = db.get_staff(user_id)
        if staff:
            ctx.user_name = staff.get("full_name", "")
            # Trust DB role if staff record exists and is more restrictive
            db_role = (staff.get("role") or "").strip().lower()
            if db_role in ("claims_executive", "claims_manager") and db_role != norm_role:
                # Never allow privilege escalation beyond DB role
                if db_role == "claims_executive" and norm_role == "claims_manager":
                    ctx.role = "claims_executive"

    return ctx


def sanitize_contact_for_role(role: str, value: str | None, *, is_aadhaar: bool = False) -> str:
    """Apply role-based PII masking per Manual sections 9.2, 9.3, 9.4."""
    if not value:
        return ""
    if is_aadhaar:
        return mask_aadhaar(value)
    if role == "claims_manager":
        return str(value)
    return mask_last4(value)
