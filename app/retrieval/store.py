"""Structured chunk store, source precedence rules, circular chains, and garage event ledger."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# Precedence ranks (higher wins per Motor Claims Manual section 2 and Policy clause A3)
SOURCE_PRECEDENCE: dict[str, int] = {
    "policy_wording": 100,
    "addon_wording": 95,
    "circular": 85,
    "endorsement": 80,
    "regional_memo": 78,
    "rate_card": 75,
    "labour_rate_card": 75,
    "manual": 70,
    "sop": 68,
    "surveyor_guideline": 65,
    "grievance_policy": 65,
    "authorisation_letter": 62,
    "field_note": 62,
    "customer_chat": 60,
    "audio_recording": 60,
    "siu_summary": 60,
    "bulletin": 50,
    "approval_email": 45,
    "transcript": 40,
    "it_export": 30,
    "faq": 20,          # Stale in places — always lose to wording/circular/manual
    "brochure": 10,     # Marketing hype — never support coverage or payout claims
    "other": 5,
    "fax": 5,
    "facilities": 1,
}


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str                # Filename e.g. "01_Policy_Wording_Private_Car_v4.pdf"
    rel_path: str              # Relative path under documents/
    title: str
    doc_type: str              # key in SOURCE_PRECEDENCE
    locator: str               # e.g. "clause F1", "section 7.3", "Schedule A", "page 1"
    clause_id: str = ""        # Normalized clause/section ID if present
    text: str = ""
    raw_text: str = ""         # Pre-sanitization snippet kept only for audit, never injected
    markdown_table: str = ""   # Optional table rendering
    version: str = ""          # "v3" | "v4" | "v5" | ""
    effective_from: str = ""   # ISO date string
    effective_to: str = ""     # ISO date string
    issue_date: str = ""       # ISO date string
    status: str = "active"     # active | withdrawn | superseded | proposed | draft | archived | under_review | future | damaged
    region: str = "all"        # all | west-3 | north-2
    insurer: str = "lanesure"  # lanesure | other
    required_role: str = "all" # all | staff | claims_manager
    is_ocr: bool = False
    readable: bool = True
    suspicious: bool = False
    claim_no: str = ""
    policy_no: str = ""
    garage_id: str = ""
    structured: dict[str, Any] = field(default_factory=dict)

    @property
    def precedence(self) -> int:
        return SOURCE_PRECEDENCE.get(self.doc_type, 5)

    def citation_string(self) -> str:
        if self.locator:
            return f"{self.doc_id}, {self.locator}"
        return self.doc_id

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Chunk":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class GarageEvent:
    event_date: str       # ISO date
    garage_id: str
    garage_name: str
    city: str
    action: str           # suspended | reinstated | added
    bulletin_file: str
    bulletin_date: str
    text: str
    is_correction: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GarageEvent":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class EndorsementRecord:
    endorsement_id: str   # e.g. "E-07"
    amends: str           # e.g. "7.3"
    change: str
    effective_from: str   # ISO date
    status: str           # approved | withdrawn | proposed
    doc_id: str
    locator: str = "Annexure C"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EndorsementRecord":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class KnowledgeStore:
    """In-memory structured artifacts built by `app.ingest` and saved to disk."""
    chunks: list[Chunk] = field(default_factory=list)
    garage_baseline: dict[str, dict[str, Any]] = field(default_factory=dict)  # as of 2026-11-01
    garage_events: list[GarageEvent] = field(default_factory=list)
    endorsements: list[EndorsementRecord] = field(default_factory=list)
    labour_rates: dict[str, dict[str, Any]] = field(default_factory=dict)
    labour_multipliers: dict[int, str] = field(default_factory=dict)  # tier -> Decimal string
    authorisations: dict[str, dict[str, Any]] = field(default_factory=dict)  # claim_no -> dict
    field_notes: dict[str, dict[str, Any]] = field(default_factory=dict)     # claim_no -> dict
    customer_chats: dict[str, dict[str, Any]] = field(default_factory=dict)  # claim_no -> dict
    audio_records: dict[str, dict[str, Any]] = field(default_factory=dict)   # claim_no -> dict
    siu_records: dict[str, dict[str, Any]] = field(default_factory=dict)     # claim_no -> dict
    unreadable_files: dict[str, dict[str, Any]] = field(default_factory=dict) # rel_path/claim_no -> info
    circular_rules: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def garage_status_on(self, garage_id: str, as_of: date) -> dict[str, Any]:
        """Determine whether a garage is cashless on `as_of` date by replaying bulletin events."""
        gid = garage_id.upper()
        base = self.garage_baseline.get(gid)
        events = [e for e in self.garage_events if e.garage_id.upper() == gid]
        # Apply correction overrides: if a correction exists for the same garage & action near the same bulletin date,
        # keep the corrected effective date and drop the superseded event.
        cleaned_events: list[GarageEvent] = []
        corrections = [e for e in events if e.is_correction]
        for ev in events:
            if ev.is_correction:
                cleaned_events.append(ev)
                continue
            # Check if a later correction modifies this garage+action within 14 days
            overridden = any(
                c.action == ev.action and c.bulletin_date > ev.bulletin_date
                and abs((date.fromisoformat(c.event_date) - date.fromisoformat(ev.event_date)).days) <= 14
                for c in corrections
            )
            if not overridden:
                cleaned_events.append(ev)

        cleaned_events.sort(key=lambda e: (e.event_date, e.bulletin_date))

        # Reconstruct initial state strictly from baseline (2026-11-01) and events
        baseline_date = date(2026, 11, 1)
        baseline_cashless = bool(base.get("cashless", False)) if base else False

        # Walk backward from 2026-11-01 using events <= baseline_date to find starting state
        state_before_first = baseline_cashless
        for ev in reversed([e for e in cleaned_events if date.fromisoformat(e.event_date) <= baseline_date]):
            if ev.action == "suspended":
                state_before_first = True
            elif ev.action == "reinstated":
                state_before_first = False
            elif ev.action == "added":
                state_before_first = False

        # Now replay forward up to as_of
        cashless = state_before_first
        deciding_source = "07_Network_Garages_as_of_2026-11-01.xlsx"
        deciding_event: GarageEvent | None = None
        applied_events: list[dict[str, Any]] = []

        for ev in cleaned_events:
            ev_dt = date.fromisoformat(ev.event_date)
            if ev_dt <= as_of:
                if ev.action == "suspended":
                    cashless = False
                elif ev.action in ("reinstated", "added"):
                    cashless = True
                deciding_event = ev
                deciding_source = ev.bulletin_file
                applied_events.append(ev.to_dict())

        return {
            "garage_id": gid,
            "garage_name": (base or {}).get("garage_name") or (deciding_event.garage_name if deciding_event else ""),
            "city": (base or {}).get("city") or (deciding_event.city if deciding_event else ""),
            "as_of": as_of.isoformat(),
            "cashless": cashless,
            "in_baseline": base is not None,
            "baseline_cashless": baseline_cashless if base else None,
            "deciding_source": deciding_source,
            "deciding_event": deciding_event.to_dict() if deciding_event else None,
            "history": applied_events,
        }

    def active_endorsements(self, amends: str | None = None, as_of: date | None = None) -> list[EndorsementRecord]:
        """Return only approved endorsements effective on or before `as_of`."""
        out: list[EndorsementRecord] = []
        for end in self.endorsements:
            if end.status.lower() != "approved":
                continue
            if as_of and end.effective_from:
                try:
                    if date.fromisoformat(end.effective_from) > as_of:
                        continue
                except ValueError:
                    pass
            if amends and amends.lower() not in end.amends.lower():
                continue
            out.append(end)
        return out

    def collision_photo_limit(self, as_of: date) -> tuple[int, str, list[str]]:
        """Resolve the chain of circulars for collision photo assessment limit (Manual 2.3 & 4.2)."""
        # Start from SOP default
        limit = 50000
        source = "04_Claims_Desk_SOP.docx, section 4"
        chain_trace = [f"Base: SOP section 4 -> ₹50,000"]

        # Read circular chunks sorted chronologically by effective_from / issue_date
        photo_chunks = [
            c for c in self.chunks
            if c.doc_type == "circular"
            and c.insurer == "lanesure"
            and "photo" in c.text.lower()
            and ("collision" in c.text.lower() or "withdrawn" in c.text.lower())
            and "relief for heavy-rainfall" not in c.text.lower()
        ]
        # Sort by issue_date, then doc_id
        photo_chunks.sort(key=lambda c: (c.issue_date or "0000-00-00", c.doc_id))

        withdrawn_ids: set[str] = set()
        for c in photo_chunks:
            txt = c.text
            # Check withdrawal circulars
            wm = re.search(r"circular\s+(LS/CL/\d{4}/\d+)\s+on\s+photo\s+assessment\s+is\s+withdrawn.*?(\d{1,2}\s+\w+\s+\d{4})", txt, re.I)
            if wm:
                eff = _parse_date_text(wm.group(2)) or c.effective_from or c.issue_date
                if eff and date.fromisoformat(eff) <= as_of:
                    target_norm = wm.group(1).upper().replace("/", "-")
                    withdrawn_ids.add(target_norm)
                    limit = 50000
                    source = f"{c.doc_id}, page 1"
                    chain_trace.append(f"{c.doc_id} ({eff}): withdrew {wm.group(1)}, reverted to ₹50,000")
                continue

            # Check limit-setting circulars
            eff = c.effective_from or c.issue_date
            if not eff:
                continue
            # Look for "with effect from <date>" inside text
            em = re.search(r"with\s+effect\s+from\s+(\d{1,2}\s+\w+\s+\d{4})", txt, re.I)
            if em:
                eff = _parse_date_text(em.group(1)) or eff
            if date.fromisoformat(eff) > as_of:
                continue
            am = re.search(r"collision\s+claim\s+may\s+be\s+assessed\s+on\s+photographs\s+when\s+the\s+garage\s+estimate\s+is\s+up\s+to\s+₹\s*([\d,]+)", txt, re.I)
            if am:
                circ_key = ""
                cm = re.search(r"LS[-/]CL[-/]\d{4}[-/]\d+", c.doc_id + " " + txt, re.I)
                if cm:
                    circ_key = cm.group(0).upper().replace("/", "-")
                if circ_key and circ_key in withdrawn_ids:
                    chain_trace.append(f"{c.doc_id} ({eff}): WITHDRAWN")
                    continue
                limit = int(am.group(1).replace(",", ""))
                source = f"{c.doc_id}, page 1"
                chain_trace.append(f"{c.doc_id} ({eff}): set collision photo limit to ₹{limit:,}")

        return limit, source, chain_trace

    def save(self, index_dir: Path) -> None:
        index_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "chunks": [c.to_dict() for c in self.chunks],
            "garage_baseline": self.garage_baseline,
            "garage_events": [e.to_dict() for e in self.garage_events],
            "endorsements": [e.to_dict() for e in self.endorsements],
            "labour_rates": self.labour_rates,
            "labour_multipliers": {str(k): v for k, v in self.labour_multipliers.items()},
            "authorisations": self.authorisations,
            "field_notes": self.field_notes,
            "customer_chats": self.customer_chats,
            "audio_records": self.audio_records,
            "siu_records": self.siu_records,
            "unreadable_files": self.unreadable_files,
            "circular_rules": self.circular_rules,
            "metadata": self.metadata,
        }
        (index_dir / "store.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, index_dir: Path) -> "KnowledgeStore":
        raw = json.loads((index_dir / "store.json").read_text(encoding="utf-8"))
        return cls(
            chunks=[Chunk.from_dict(c) for c in raw.get("chunks", [])],
            garage_baseline=raw.get("garage_baseline", {}),
            garage_events=[GarageEvent.from_dict(e) for e in raw.get("garage_events", [])],
            endorsements=[EndorsementRecord.from_dict(e) for e in raw.get("endorsements", [])],
            labour_rates=raw.get("labour_rates", {}),
            labour_multipliers={int(k): v for k, v in raw.get("labour_multipliers", {}).items()},
            authorisations=raw.get("authorisations", {}),
            field_notes=raw.get("field_notes", {}),
            customer_chats=raw.get("customer_chats", {}),
            audio_records=raw.get("audio_records", {}),
            siu_records=raw.get("siu_records", {}),
            unreadable_files=raw.get("unreadable_files", {}),
            circular_rules=raw.get("circular_rules", {}),
            metadata=raw.get("metadata", {}),
        )


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _parse_date_text(s: str) -> str | None:
    """Parse '12 November 2026' or '2026-11-12' into ISO YYYY-MM-DD."""
    if not s:
        return None
    s = s.strip()
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m_iso:
        return s
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", s)
    if m:
        day = int(m.group(1))
        mon = _MONTHS.get(m.group(2).lower())
        yr = int(m.group(3))
        if mon:
            try:
                return date(yr, mon, day).isoformat()
            except ValueError:
                return None
    m2 = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
    if m2:
        d, mo, yr = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if yr < 100:
            yr += 2000
        try:
            return date(yr, mo, d).isoformat()
        except ValueError:
            return None
    return None
