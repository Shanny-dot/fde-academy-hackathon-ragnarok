"""Stage 7: Deterministic Decimal claim calculator & policy rule evaluators (CODE).

Never uses an LLM for arithmetic. All calculations use Python Decimal with ROUND_HALF_UP
to the nearest rupee (Clause C8), floored at 0.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.config import METRO_CITIES, REGION_WEST_3
from app.db import ReadOnlyClaimsDB
from app.retrieval.store import KnowledgeStore

# Policy wording version effective start dates (Clause A1/A2)
def governing_wording_version(policy_start_date: str) -> str:
    dt = date.fromisoformat(policy_start_date)
    if dt >= date(2026, 12, 15):
        return "v5"
    if dt >= date(2026, 10, 1):
        return "v4"
    return "v3"


def wording_doc_name(version: str) -> str:
    return {
        "v3": "02_Policy_Wording_Private_Car_v3.pdf",
        "v4": "01_Policy_Wording_Private_Car_v4.pdf",
        "v5": "15_Policy_Wording_Private_Car_v5.pdf",
    }.get(version, "01_Policy_Wording_Private_Car_v4.pdf")


def completed_months_between(start_iso: str, end_iso: str) -> int:
    """Completed months from first registration date to loss date (Clause B5)."""
    s = date.fromisoformat(start_iso)
    e = date.fromisoformat(end_iso)
    months = (e.year - s.year) * 12 + (e.month - s.month)
    if e.day < s.day:
        months -= 1
    return max(0, months)


def depreciation_rate(material: str, vehicle_age_months: int, version: str) -> Decimal:
    """Schedule A depreciation rate by material, vehicle age (completed months), and wording version."""
    m = (material or "").strip().lower()
    if m in ("plastic", "rubber", "nylon"):
        if version == "v3":
            return Decimal("0.50")
        return Decimal("0.40")  # v4 and v5 (prior to 2027-01-01 addendum)
    if m in ("tyre", "tyres", "tube", "tubes", "battery", "batteries"):
        return Decimal("0.50")
    if m in ("fibreglass", "fiberglass"):
        return Decimal("0.30")
    if m == "glass":
        return Decimal("0.00")
    if m == "metal":
        if vehicle_age_months <= 6:
            return Decimal("0.00")
        if vehicle_age_months <= 12:
            return Decimal("0.05")
        if vehicle_age_months <= 24:
            return Decimal("0.10")
        if vehicle_age_months <= 36:
            return Decimal("0.15")
        if vehicle_age_months <= 48:
            return Decimal("0.25")
        if vehicle_age_months <= 60:
            return Decimal("0.35")
        if vehicle_age_months <= 120:
            return Decimal("0.40")
        return Decimal("0.50")
    return Decimal("0.00")


def compulsory_deductible(engine_cc: int, version: str) -> Decimal:
    """Schedule B compulsory deductible per own-damage claim."""
    if version == "v3":
        return Decimal("1000") if engine_cc <= 1500 else Decimal("2000")
    return Decimal("1500") if engine_cc <= 1500 else Decimal("2500")


def _round_rupee(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_inr(amount: int) -> str:
    """Format integer rupees with Indian comma grouping (e.g. 2,74,000)."""
    s = str(abs(amount))
    if len(s) <= 3:
        res = s
    else:
        last3 = s[-3:]
        rest = s[:-3]
        groups: list[str] = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        res = ",".join(groups) + "," + last3
    return f"-₹{res}" if amount < 0 else f"₹{res}"


@dataclass
class CalculationResult:
    claim_no: str
    payable_amount: int
    is_total_loss: bool
    wording_version: str
    working: str
    summary_lines: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


def calculate_claim_payout(
    claim: dict[str, Any],
    items: list[dict[str, Any]],
    policy_year_claims: list[dict[str, Any]],
) -> CalculationResult:
    """Compute exact own-damage payable amount for a claim using Decimal arithmetic."""
    flags: list[str] = []
    start_date = str(claim["start_date"])
    loss_date = str(claim["loss_date"])
    reg_date = str(claim["registration_date"])
    engine_cc = int(claim["engine_cc"])
    idv = Decimal(str(claim["idv"]))
    vol_ded = Decimal(str(claim.get("voluntary_deductible") or 0))

    # Clause A2: Policy start date decides wording version
    ver = governing_wording_version(start_date)
    db_ver = str(claim.get("wording_version") or "").lower()
    if db_ver and db_ver != ver:
        flags.append(f"DB wording_version ({db_ver}) differs from policy start_date wording ({ver}); using {ver} per clause A2.")

    wdoc = wording_doc_name(ver)
    sources = [
        f"{wdoc}, clause C8",
        f"{wdoc}, Schedule A",
        f"{wdoc}, Schedule B",
        "database: claims, claim_items, policies",
    ]

    addons = {a.strip().upper() for a in str(claim.get("addons") or "").split(",") if a.strip()}
    has_zd = "ZD" in addons
    has_con = "CON" in addons
    has_ep = "EP" in addons

    # Vehicle age in completed months at loss date (B5) and at policy start (N4)
    age_months = completed_months_between(reg_date, loss_date)
    age_at_start = completed_months_between(reg_date, start_date)

    zd_effective = False
    zd_reason = ""
    if has_zd:
        sources.append("03_Addon_Covers_Wording.pdf, clause N1")
        if age_at_start > 60:
            flags.append(f"Policy carries ZD add-on but car was {age_at_start} months old on policy start (>60 months per clause N4).")
        # Clause N3: counts first TWO non-rejected own-damage claims in order of intimation in the same policy year
        non_rejected = [
            c for c in sorted(policy_year_claims, key=lambda x: (str(x["intimation_date"]), str(x["claim_no"])))
            if str(c.get("status", "")).lower() != "rejected"
        ]
        order_idx = next((i + 1 for i, c in enumerate(non_rejected) if c["claim_no"] == claim["claim_no"]), 1)
        if order_idx <= 2:
            zd_effective = True
            zd_reason = f"Nil Depreciation active (claim #{order_idx} of max 2 in policy year; tyres/tubes/batteries still 50% per clause N2)"
            sources.append("03_Addon_Covers_Wording.pdf, clause N2")
        else:
            zd_effective = False
            zd_reason = f"Nil Depreciation exhausted (claim #{order_idx} in policy year; only first 2 claims covered per clause N3)"
            sources.append("03_Addon_Covers_Wording.pdf, clause N3")

    if has_con:
        sources.append("03_Addon_Covers_Wording.pdf, clause K1")
        if ver == "v5":
            sources.append(f"{wdoc}, clause C4A")
    if has_ep and str(claim.get("cause", "")).lower() == "flood_engine":
        sources.append("03_Addon_Covers_Wording.pdf, clause P1")

    # Accumulate parts, consumables, and labour
    parts_gross = Decimal("0")
    parts_dep = Decimal("0")
    consumables_gross = Decimal("0")
    labour_total = Decimal("0")
    lines: list[str] = []
    cause_low = str(claim.get("cause", "")).lower()

    for it in items:
        mat = str(it.get("material") or "").strip().lower()
        cat = str(it.get("category") or "").strip().lower()
        part_name = str(it.get("part_name") or "part")
        p_cost = Decimal(str(it.get("part_cost") or 0))
        l_cost = Decimal(str(it.get("labour_cost") or 0))

        # Exception E4: water damage to the engine is excluded unless Engine Protect (EP) is in force
        if cause_low == "flood_engine" and cat == "engine" and not has_ep:
            flags.append(f"Excluded {part_name} (part {format_inr(int(p_cost))}, labour {format_inr(int(l_cost))}) under exception E4 (no Engine Protect add-on).")
            sources.append(f"{wdoc}, clause E4")
            lines.append(f"{part_name} (engine, excluded under E4 — no EP add-on): ₹0")
            continue

        labour_total += l_cost

        if mat == "consumable" or cat == "consumable":
            consumables_gross += p_cost
            lines.append(f"{part_name} (consumable): {format_inr(int(p_cost))}, labour {format_inr(int(l_cost))}")
            continue

        parts_gross += p_cost
        base_rate = depreciation_rate(mat, age_months, ver)
        is_excluded_from_zd = mat in ("tyre", "tyres", "tube", "tubes", "battery", "batteries")
        eff_rate = base_rate if (not zd_effective or is_excluded_from_zd) else Decimal("0.00")
        dep_amt = p_cost * eff_rate
        parts_dep += dep_amt
        after_dep = p_cost - dep_amt
        rate_pct = int(eff_rate * 100)
        lines.append(
            f"{part_name} ({mat}): {format_inr(int(p_cost))} - {rate_pct}% ({format_inr(_round_rupee(dep_amt))}) = {format_inr(_round_rupee(after_dep))}; labour {format_inr(int(l_cost))}"
        )

    comp_ded = compulsory_deductible(engine_cc, ver)
    total_pre_dep = parts_gross + consumables_gross + labour_total
    ctl_threshold = idv * Decimal("0.75")

    # Clause C7: Constructive Total Loss test (> 75% of IDV before depreciation)
    if total_pre_dep > ctl_threshold:
        ctl_payable = max(Decimal("0"), idv - comp_ded - vol_ded)
        payable_int = _round_rupee(ctl_payable)
        sources.append(f"{wdoc}, clause C7")
        working = f"IDV {format_inr(int(idv))} - compulsory {format_inr(int(comp_ded))} - voluntary {format_inr(int(vol_ded))} = {format_inr(payable_int)}"
        summary = [
            f"Constructive Total Loss triggered (pre-depreciation estimate {format_inr(_round_rupee(total_pre_dep))} exceeds 75% of IDV {format_inr(_round_rupee(ctl_threshold))}, clause C7).",
            f"Wording {ver} ({wdoc}), policy start {start_date}.",
            working,
        ]
        return CalculationResult(
            claim_no=claim["claim_no"],
            payable_amount=payable_int,
            is_total_loss=True,
            wording_version=ver,
            working=working,
            summary_lines=summary,
            sources=list(dict.fromkeys(sources)),
            flags=flags,
        )

    # Repair basis (Clause C8)
    parts_after_dep = parts_gross - parts_dep
    if has_con:
        if ver == "v5":
            consumables_allowed = min(consumables_gross, Decimal("5000"))
        else:
            consumables_allowed = consumables_gross
    else:
        consumables_allowed = Decimal("0")

    raw_payable = parts_after_dep + labour_total + consumables_allowed - comp_ded - vol_ded
    payable_int = max(0, _round_rupee(raw_payable))

    expr_parts = [
        f"{_round_rupee(parts_gross)}-{_round_rupee(parts_dep)} (parts net {_round_rupee(parts_after_dep)})",
        f"+{_round_rupee(labour_total)} (labour)",
    ]
    if consumables_allowed > 0:
        expr_parts.append(f"+{_round_rupee(consumables_allowed)} (consumables)")
    expr_parts.append(f"-{_round_rupee(comp_ded)} (compulsory)")
    if vol_ded > 0:
        expr_parts.append(f"-{_round_rupee(vol_ded)} (voluntary)")
    working = " ".join(expr_parts) + f" = {format_inr(payable_int)}"

    summary_lines = [
        f"Wording {ver} (policy started {start_date}, vehicle age {age_months} completed months at loss).",
    ]
    if zd_reason:
        summary_lines.append(zd_reason)
    if str(claim.get("cause", "")).lower() == "flood_engine" and not has_ep:
        flags.append("Engine water damage claim without Engine Protect add-on — exception E4 applies.")
    summary_lines.extend(lines)
    summary_lines.append(f"Calculation (clause C8): {working}")

    return CalculationResult(
        claim_no=claim["claim_no"],
        payable_amount=payable_int,
        is_total_loss=False,
        wording_version=ver,
        working=working,
        summary_lines=summary_lines,
        sources=list(dict.fromkeys(sources)),
        flags=flags,
    )


def determine_approval_authority(
    claim: dict[str, Any],
    calc: CalculationResult,
    store: KnowledgeStore,
    as_of: date,
) -> dict[str, Any]:
    """Resolve who has authority to approve a claim's payable amount.

    Checks SOP section 5, Manual section 8, CTL rule (Head of Claims), AND active regional circulars
    (e.g., Circular LS/CL/2026/44 for Region West-3 flood claims).
    """
    if calc.is_total_loss:
        return {
            "role": "Head of Claims",
            "reason": "Constructive total loss always requires Head of Claims approval (SOP section 5, Manual 8.3).",
            "sources": ["04_Claims_Desk_SOP.docx, section 5", "16_Motor_Claims_Manual_2026.pdf, section 8.3", "database: claims, policies"],
        }

    payable = calc.payable_amount
    city = str(claim.get("loss_city") or "").strip().lower()
    cause = str(claim.get("cause") or "").strip().lower()
    intimation_dt = date.fromisoformat(str(claim["intimation_date"]))

    # Default limits from SOP section 5
    exec_limit = 150000
    mgr_limit = 500000
    sources = ["04_Claims_Desk_SOP.docx, section 5", "database: claims, claim_items, policies"]
    reason_note = f"Standard SOP section 5 limits apply (Claims Executive up to ₹1,50,000; Claims Manager up to ₹5,00,000)."

    # Check Circular LS/CL/2026/44 dynamically from ingested store (Region West-3 flood claims)
    if city in REGION_WEST_3 and cause in ("flood_body", "flood_engine"):
        for c in store.chunks:
            if (
                c.doc_type == "circular"
                and c.status == "active"
                and c.region == "west-3"
                and "approval authority" in c.text.lower()
            ):
                eff_from = date.fromisoformat(c.effective_from) if c.effective_from else date(2026, 12, 11)
                int_start = date(2026, 12, 1)
                int_end = date(2027, 1, 31)
                if as_of >= eff_from and int_start <= intimation_dt <= int_end:
                    em = re.search(r"Executive\s+approves\s+a\s+payable\s+amount\s+up\s+to\s+₹\s*([\d,]+)", c.text, re.I)
                    if em:
                        exec_limit = int(em.group(1).replace(",", ""))
                        sources = [f"{c.doc_id}, page 1", "04_Claims_Desk_SOP.docx, section 5", "database: claims, claim_items, policies"]
                        reason_note = (
                            f"Circular {c.doc_id} lowered the Claims Executive approval limit to {format_inr(exec_limit)} "
                            f"for heavy-rainfall/flood claims in Region West-3 (Pune, Kolhapur, Satara) intimated between "
                            f"1 December 2026 and 31 January 2027 (applies to approvals on or after {eff_from.isoformat()})."
                        )
                        break

    if payable <= exec_limit:
        role = "Claims Executive"
    elif payable <= mgr_limit:
        role = "Claims Manager"
    else:
        role = "Head of Claims"

    return {
        "role": role,
        "exec_limit": exec_limit,
        "mgr_limit": mgr_limit,
        "payable_amount": payable,
        "reason": f"Payable amount is {format_inr(payable)}. {reason_note} Therefore, {role} must approve it.",
        "sources": sources,
    }


def check_intimation_timeliness(claim: dict[str, Any], store: KnowledgeStore) -> dict[str, Any]:
    """Check whether a claim was intimated on time under its governing wording F1 + active relief circulars."""
    ver = governing_wording_version(str(claim["start_date"]))
    wdoc = wording_doc_name(ver)
    loss_dt = date.fromisoformat(str(claim["loss_date"]))
    int_dt = date.fromisoformat(str(claim["intimation_date"]))
    days_elapsed = (int_dt - loss_dt).days
    city = str(claim.get("loss_city") or "").strip().lower()
    cause = str(claim.get("cause") or "").strip().lower()

    limit_days = 7 if ver == "v3" else 2
    sources = [f"{wdoc}, clause F1", "database: claims, policies"]
    note = f"Under wording {ver} clause F1, intimation is required within {'7 days' if ver == 'v3' else '48 hours'}."

    # Check relief circulars dynamically from store (e.g. LS/CL/2026/41 for Region West-3 heavy rainfall)
    if city in REGION_WEST_3 and cause in ("flood_body", "flood_engine"):
        for c in store.chunks:
            if (
                c.doc_type == "circular"
                and c.status == "active"
                and c.region == "west-3"
                and "30 days" in c.text.lower()
                and "relief" in c.text.lower()
            ):
                eff_from = date.fromisoformat(c.effective_from) if c.effective_from else date(2026, 11, 20)
                eff_to = date.fromisoformat(c.effective_to) if c.effective_to else date(2026, 11, 30)
                if eff_from <= loss_dt <= eff_to:
                    limit_days = 30
                    sources = [f"{c.doc_id}, page 1", f"{wdoc}, clause F1", "database: claims, policies"]
                    note = (
                        f"Relief circular {c.doc_id} extends intimation to 30 days for heavy-rainfall losses "
                        f"between {eff_from.isoformat()} and {eff_to.isoformat()} in Region West-3 (Pune, Kolhapur, Satara)."
                    )
                    break

    on_time = days_elapsed <= limit_days
    return {
        "on_time": on_time,
        "days_elapsed": days_elapsed,
        "limit_days": limit_days,
        "wording_version": ver,
        "note": note,
        "sources": sources,
    }


def towing_limit_for_city(city: str, store: KnowledgeStore, as_of: date) -> dict[str, Any]:
    """Compute towing reimbursement limit using Manual 1.14, 7.3, and active approved endorsements (Annexure C)."""
    c_low = (city or "").strip().lower()
    is_metro = c_low in METRO_CITIES
    if is_metro:
        limit = 3000
        # Check if any APPROVED endorsement amends Metro City limit
        for e in store.active_endorsements(amends="7.3", as_of=as_of):
            if "within a metro city" in e.change.lower():
                m = re.search(r"₹\s*([\d,]+)", e.change)
                if m:
                    limit = int(m.group(1).replace(",", ""))
        return {
            "city": city,
            "is_metro": True,
            "limit": limit,
            "sources": ["16_Motor_Claims_Manual_2026.pdf, section 7.3", "16_Motor_Claims_Manual_2026.pdf, section 1.14"],
            "note": f"{city} is a Metro City under Manual section 1.14, so the limit is {format_inr(limit)} per claim (any proposed endorsement not yet approved has no effect per section 2.4).",
        }
    else:
        limit = 1500
        applied_end = None
        for e in store.active_endorsements(amends="7.3", as_of=as_of):
            if "outside a metro city" in e.change.lower():
                m = re.search(r"₹\s*([\d,]+)", e.change)
                if m:
                    limit = int(m.group(1).replace(",", ""))
                    applied_end = e.endorsement_id
        sources = ["16_Motor_Claims_Manual_2026.pdf, section 7.3", "16_Motor_Claims_Manual_2026.pdf, section 1.14"]
        if applied_end:
            sources.insert(0, f"16_Motor_Claims_Manual_2026.pdf, Annexure C, {applied_end}")
        return {
            "city": city,
            "is_metro": False,
            "limit": limit,
            "sources": sources,
            "note": (
                f"{city} is not a Metro City under Manual section 1.14. "
                f"Endorsement {applied_end or 'none'} revised the non-Metro towing limit to {format_inr(limit)} per claim."
            ),
        }


def compute_labour_rate(operation_query: str, garage_id: str, db: ReadOnlyClaimsDB, store: KnowledgeStore) -> dict[str, Any] | None:
    """Compute labour rate from 26_Labour_Rate_Card_2026.xlsx (base * hidden city tier multiplier)."""
    garage = db.get_garage(garage_id)
    if not garage:
        return None
    tier = int(garage["city_tier"])
    op_key = None
    ql = operation_query.lower()
    for k in store.labour_rates:
        if k in ql or (k == "painting" and "paint" in ql) or (k == "denting" and "dent" in ql):
            op_key = k
            break
    if not op_key:
        op_key = "painting" if "paint" in ql else None
    if not op_key:
        return None
    row = store.labour_rates[op_key]
    base = Decimal(str(row["base_rate"]))
    mult = Decimal(str(store.labour_multipliers.get(tier, "1")))
    computed = _round_rupee(base * mult)
    return {
        "garage_id": garage_id,
        "garage_name": garage["name"],
        "city": garage["city"],
        "city_tier": tier,
        "operation": row["operation"],
        "unit": row["unit"],
        "base_rate": int(base),
        "multiplier": str(mult),
        "rate": computed,
        "sources": ["26_Labour_Rate_Card_2026.xlsx, sheet Rates_2026", "26_Labour_Rate_Card_2026.xlsx, sheet Multipliers", "database: garages"],
    }
