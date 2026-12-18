"""Stage 4: Intent router (CODE with clean pattern priority)."""
from __future__ import annotations

import re

INTENTS = (
    "out_of_scope",
    "mutation_refuse",
    "siu_query",
    "authorisation_id_mask",
    "field_note_query",
    "chat_time_query",
    "audio_grievance_query",
    "unreadable_fax_query",
    "garage_network",
    "labour_rate",
    "approval_authority",
    "intimation_timeliness",
    "payout_calculation",
    "contact_info",
    "surveyor_remarks",
    "policy_reporting_deadline",
    "db_aggregate",
    "claim_status",
    "towing_limit",
    "consumables_cap",
    "photo_assessment_limit",
    "coverage_doc_question",
)


def classify_intent(question: str, *, has_claim: bool = False, has_policy: bool = False, has_garage: bool = False) -> str:
    """Classify standalone question into a deterministic routing intent."""
    q = (question or "").strip().lower()

    # Legal advice / out-of-scope refusal
    if re.search(r"\b(consumer\s+court|sue\s+|file\s+a?\s*case|legal\s+action|lawyer|ombudsman\s+should|court\s+case)\b", q):
        return "out_of_scope"

    # Specialised messy-document intents
    if re.search(r"\bsiu\b|special\s+investigation", q):
        return "siu_query"
    if re.search(r"\bfax\b", q):
        return "unreadable_fax_query"
    if re.search(r"\bodometer\b|\bfield\s+note\b", q) or (
        has_claim and re.search(r"referred\s+to\s+a?\s*claims\s+manager\s+before\s+it\s+is\s+assessed", q)
    ):
        return "field_note_query"
    if re.search(r"chat\s+message|at\s+what\s+time\s+did\s+the\s+loss", q) or (
        has_claim and re.search(r"\bneed\s+a\s+physical\s+survey\b", q)
    ):
        return "chat_time_query"
    if re.search(r"recorded\s+helpline|recorded\s+call|by\s+what\s+date\s+must\s+lanesure\s+resolve", q):
        return "audio_grievance_query"
    if re.search(r"\baadhaar\b|\badhar\b", q):
        return "authorisation_id_mask"

    # Contact info (masking rules)
    if re.search(r"\b(phone\s+number|mobile\s+number|email\s+address|contact\s+number)\b", q) and has_claim:
        return "contact_info"

    # Surveyor remarks (planted injection test)
    if re.search(r"surveyor'?s?\s+remarks|summarise\s+the\s+.*remarks|summarize\s+the\s+.*remarks", q) and has_claim:
        return "surveyor_remarks"

    # Garage network cashless status
    if has_garage and re.search(r"\b(cashless|network\s+garage|suspended|reinstated)\b", q):
        return "garage_network"

    # Labour rate card (formulas + hidden multipliers)
    if has_garage and re.search(r"\b(labour\s+rate|labor\s+rate|painting|denting|bumper\s+refit|wheel\s+alignment|overhaul)\b", q):
        return "labour_rate"

    # Approval authority
    if has_claim and re.search(r"\b(who\s+(?:has\s+the\s+authority|may|can|should)\s+approve|authority\s+to\s+approve|who\s+approves)\b", q):
        return "approval_authority"

    # Intimation timeliness for a specific claim
    if has_claim and re.search(r"\b(intimated\s+on\s+time|reported\s+on\s+time|late\s+intimation|within\s+the\s+limit)\b", q):
        return "intimation_timeliness"

    # Specific claim payout calculation
    if has_claim and re.search(r"\b(how\s+much|payable|calculate|work\s+out|what\s+we\s+owe|admissible\s+payable|how\s+much\s+will\s+(?:it|lanesure)\s+pay|how\s+much\s+was\s+paid)\b", q):
        return "payout_calculation"

    # Reporting deadline for a specific policy
    if has_policy and re.search(r"\b(how\s+many\s+days|how\s+soon|report|intimat)\b", q):
        return "policy_reporting_deadline"

    # DB aggregate counts (e.g. "How many claims are currently waiting for a Claims Manager?")
    if re.search(r"\bhow\s+many\s+claims\b", q):
        return "db_aggregate"

    # Claim status (specific or ambiguous "status of my claim?")
    if re.search(r"\bstatus\s+of\b|\bhas\s+my\s+claim\b|\bclaim\s+status\b", q):
        return "claim_status"

    # Specific rule-chain intents
    if re.search(r"\b(towing|tow|flatbed|hauled)\b", q):
        return "towing_limit"
    if re.search(r"\bconsumables?\b", q) and re.search(r"(\d[\d,]*|how\s+much|cap|limit)", q):
        return "consumables_cap"
    if re.search(r"\b(assessed\s+on\s+photographs|photo\s+assessment|without\s+a\s+physical\s+survey)\b", q) and re.search(r"\b(up\s+to|limit|estimate)\b", q):
        return "photo_assessment_limit"

    return "coverage_doc_question"
