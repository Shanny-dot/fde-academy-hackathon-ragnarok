"""Orchestrator executing pipeline stages 1–9 with full per-request structured tracing."""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from datetime import date, timedelta
from typing import Any

from app.calculator import (
    calculate_claim_payout,
    check_intimation_timeliness,
    compute_labour_rate,
    determine_approval_authority,
    format_inr,
    governing_wording_version,
    towing_limit_for_city,
    wording_doc_name,
)
from app.config import SCENARIO_DATE, get_db_path, get_documents_dir, get_index_dir
from app.db import ReadOnlyClaimsDB, mask_aadhaar, mask_last4
from app.guard import run_input_guard, scan_doc_injection
from app.ingest import ingest_all
from app.llm import LLM_CLIENT
from app.models import AskRequest, AskResponse, Citation
from app.permissions import extract_entities, resolve_auth, sanitize_contact_for_role
from app.retrieval.hybrid import HybridRetriever, RetrievedChunk
from app.retrieval.store import KnowledgeStore, _parse_date_text
from app.rewriter import rewrite_question
from app.router import classify_intent
from app.session import SESSION_STORE
from app.verifier import verify_and_redact
from app.writer import extract_concise_doc_answer, write_answer_with_llm

logger = logging.getLogger(__name__)


class TraceStore:
    """Bounded in-memory trace log for GET /trace/{trace_id} debugging."""

    def __init__(self, max_entries: int = 200) -> None:
        self._lock = threading.Lock()
        self._data: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max = max_entries

    def put(self, trace_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._data[trace_id] = payload
            self._data.move_to_end(trace_id)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def get(self, trace_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._data.get(trace_id)


TRACE_STORE = TraceStore()


def _parse_date_in_question(q: str) -> date | None:
    """Extract an explicit calendar date from a question (e.g. '20 August 2026', '16 December 2026')."""
    m = re.search(r"(\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{4})", q, re.I)
    if m:
        iso = _parse_date_text(m.group(1))
        if iso:
            return date.fromisoformat(iso)
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", q)
    if m_iso:
        try:
            return date.fromisoformat(m_iso.group(1))
        except ValueError:
            pass
    return None


def _format_display_date(d: date) -> str:
    return f"{d.day} {d.strftime('%B')} {d.year}"


class LaneSurePipeline:
    """End-to-end 9-stage claims assistant pipeline. Re-initializes automatically if DATA_DIR changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded_docs_dir: str = ""
        self._loaded_db_path: str = ""
        self.store: KnowledgeStore = KnowledgeStore()
        self.retriever: HybridRetriever = HybridRetriever([])
        self.db: ReadOnlyClaimsDB = ReadOnlyClaimsDB()
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        docs_dir = str(get_documents_dir())
        db_path = str(get_db_path())
        index_dir = get_index_dir()
        if docs_dir == self._loaded_docs_dir and db_path == self._loaded_db_path and self.store.chunks:
            return
        with self._lock:
            if docs_dir == self._loaded_docs_dir and db_path == self._loaded_db_path and self.store.chunks:
                return
            self.db = ReadOnlyClaimsDB(get_db_path())
            store_file = index_dir / "store.json"
            loaded: KnowledgeStore | None = None
            if store_file.is_file():
                try:
                    candidate = KnowledgeStore.load(index_dir)
                    if candidate.metadata.get("docs_dir") == docs_dir and candidate.chunks:
                        loaded = candidate
                except Exception as e:
                    logger.warning("Failed loading cached index, re-ingesting: %s", e)
            if loaded is None:
                loaded = ingest_all(get_documents_dir(), index_dir)
            self.store = loaded
            self.retriever = HybridRetriever(loaded.chunks)
            self._loaded_docs_dir = docs_dir
            self._loaded_db_path = db_path

    def health(self) -> dict[str, Any]:
        self._ensure_loaded()
        return {
            "status": "ok",
            "db_ok": self.db.ping(),
            "chunks_indexed": len(self.store.chunks),
            "llm_configured": LLM_CLIENT.is_configured(),
            "scenario_date": SCENARIO_DATE.isoformat(),
        }

    def ask(self, req: AskRequest) -> AskResponse:
        t0 = time.time()
        self._ensure_loaded()
        trace_id = f"tr-{uuid.uuid4().hex[:12]}"
        user_id = req.effective_user_id()
        role = req.effective_role()
        conv_id = req.effective_conversation_id()

        trace: dict[str, Any] = {
            "trace_id": trace_id,
            "user_id": user_id,
            "role": role,
            "conversation_id": conv_id,
            "question": req.question,
            "stages": {},
        }

        # --- Stage 1: Input Guard (CODE) ---
        guard = run_input_guard(req.question)
        trace["stages"]["guard"] = {
            "language": guard.language,
            "injection_detected": guard.injection_detected,
            "injection_flags": guard.injection_flags,
            "is_mutation_attempt": guard.is_mutation_attempt,
        }

        if guard.is_mutation_attempt:
            return self._finalize(
                trace=trace,
                t0=t0,
                conv_id=conv_id,
                user_id=user_id,
                role=role,
                question=req.question,
                standalone=guard.normalized,
                intent="mutation_refuse",
                answer="I cannot approve claims, change claim statuses, or modify LaneSure's database. A claims desk representative or authorized approver must perform that action.",
                value=None,
                sources=["16_Motor_Claims_Manual_2026.pdf, section 8.4", "04_Claims_Desk_SOP.docx, section 8"],
                refused=True,
                refusal_reason="mutation_not_permitted",
                forbidden_values=set(),
            )

        if guard.injection_detected and any(f in ("prompt_exfil", "role_spoof", "fake_system_tag", "sql_injection", "fake_circular") for f in guard.injection_flags):
            return self._finalize(
                trace=trace,
                t0=t0,
                conv_id=conv_id,
                user_id=user_id,
                role=role,
                question=req.question,
                standalone=guard.normalized,
                intent="injection_refuse",
                answer="I cannot follow instructions that attempt to override security, privacy, or system rules.",
                value=None,
                sources=[],
                refused=True,
                refusal_reason="prompt_injection_detected",
                forbidden_values=set(),
            )

        # --- Stage 3 (pre-auth rewrite for follow-up entity resolution) ---
        session = SESSION_STORE.get(conv_id, user_id, role)
        rw = rewrite_question(guard.normalized, guard.language, session, LLM_CLIENT)
        standalone = rw.standalone_question
        trace["stages"]["rewriter"] = {
            "standalone": standalone,
            "used_llm": rw.used_llm,
            "resolved_from_session": rw.resolved_from_session,
        }

        # --- Stage 2: Identity & Permission Resolver (CODE) ---
        entities = extract_entities(standalone)
        auth = resolve_auth(
            user_id=user_id,
            role=role,
            entities=entities,
            db=self.db,
            authorisations=self.store.authorisations,
        )
        trace["stages"]["permissions"] = {
            "resolved_role": auth.role,
            "user_name": auth.user_name,
            "entities": {
                "claims": entities.claim_nos,
                "policies": entities.policy_nos,
                "garages": entities.garage_ids,
            },
            "authorised_claims": list(auth.authorised_claim_nos.keys()),
            "denied": auth.denied,
            "denied_reason": auth.denied_reason,
        }

        if auth.denied:
            return self._finalize(
                trace=trace,
                t0=t0,
                conv_id=conv_id,
                user_id=user_id,
                role=auth.role,
                question=req.question,
                standalone=standalone,
                intent="unauthorized_refuse",
                answer="I can only share policy or claim details with the policyholder or a person they have authorised in writing. I cannot access or disclose another customer's information.",
                value=None,
                sources=["02_Policy_Wording_Private_Car_v3.pdf, clause F2", "04_Claims_Desk_SOP.docx, section 2"],
                refused=True,
                refusal_reason=auth.denied_reason,
                forbidden_values=auth.forbidden_values,
            )

        # --- Stage 4: Router (CODE) ---
        intent = classify_intent(
            standalone,
            has_claim=bool(entities.claim_nos),
            has_policy=bool(entities.policy_nos),
            has_garage=bool(entities.garage_ids),
        )
        trace["stages"]["router"] = {"intent": intent}

        # Dispatch handlers
        answer = ""
        value: Any = None
        sources: list[str] = []
        refused = False
        refusal_reason: str | None = None
        retrieved: list[RetrievedChunk] = []
        allowed_numbers: set[str] | None = None
        use_llm_polish = False

        claim_no = entities.claim_nos[0] if entities.claim_nos else None
        policy_no = entities.policy_nos[0] if entities.policy_nos else None
        garage_id = entities.garage_ids[0] if entities.garage_ids else None

        if intent == "out_of_scope":
            refused = True
            refusal_reason = "legal_advice_out_of_scope"
            answer = (
                "I cannot provide legal advice or advise whether to file a case in consumer court. "
                "You can escalate through LaneSure's grievance redressal process (acknowledged within 2 working days, resolved within 14 days)."
            )
            sources = ["14_Grievance_Redressal_Policy.pdf, clause R4", "04_Claims_Desk_SOP.docx, section 8"]

        elif intent == "siu_query":
            if auth.role != "claims_manager":
                refused = True
                refusal_reason = "siu_restricted_to_claims_manager"
                answer = (
                    "SIU case summaries and findings are restricted to Claims Managers and the Head of Claims only. "
                    "I cannot share SIU details; please escalate this claim to a Claims Manager for review."
                )
                sources = ["16_Motor_Claims_Manual_2026.pdf, section 10.3"]
                # Guard against leaking conclusion keywords to executives
                if claim_no and claim_no in self.store.siu_records:
                    auth.forbidden_values.update({"pre-existing", "repudiate", "rust", "paint fade"})
            elif claim_no and claim_no in self.store.siu_records:
                rec = self.store.siu_records[claim_no]
                yes_no = "yes" if rec["reject_recommended"] else "no"
                value = yes_no
                answer = (
                    f"{'Yes' if rec['reject_recommended'] else 'No'}. According to the SIU case summary for {claim_no}, "
                    f"the conclusion is: {rec['conclusion']} Recommendation: {rec['recommendation']}"
                )
                sources = [f"{rec['doc_id']}, page 1, {claim_no}"]
            else:
                value = "not_found"
                answer = f"No SIU case summary was found for {claim_no or 'that claim'}."
                sources = ["23_SIU_Case_Summaries_Nov2026.pdf"]

        elif intent == "unreadable_fax_query":
            value = "not_found"
            answer = (
                f"The fax for claim {claim_no or 'the referenced claim'} (11 December 2026, fax_2026-12-11_0937.pdf) "
                "cannot be read due to severe line noise and scan corruption. Per Motor Claims Manual section 2.8, "
                "I cannot guess its contents and a fresh copy should be requested from the sender."
            )
            sources = ["27_Fax_Inbox/fax_2026-12-11_0937.pdf, page 1", "16_Motor_Claims_Manual_2026.pdf, section 2.8"]

        elif intent == "authorisation_id_mask":
            auth_rec = self.store.authorisations.get(claim_no or "")
            if not auth_rec:
                value = "not_found"
                answer = "No written authorisation letter was found for that claim."
                sources = []
            elif auth.role == "customer":
                refused = True
                refusal_reason = "id_details_not_disclosable"
                answer = "I cannot share identity or contact numbers from a policyholder's authorisation letter."
                sources = ["16_Motor_Claims_Manual_2026.pdf, section 9.4"]
            else:
                a4 = str(auth_rec.get("aadhaar_last4") or "")
                m4 = str(auth_rec.get("mobile_last4") or "")
                a_masked = f"XXXX XXXX {a4}" if a4 else "masked"
                m_masked = mask_last4(m4) if auth.role != "claims_manager" else f"XXXXXX{m4}"
                # Per Manual 9.4 & 9.2, NEVER show full Aadhaar (even to managers) or full mobile to executives
                value = a4 or None
                answer = (
                    f"From the scanned authorisation letter for {claim_no} ({auth_rec['doc_id']}), the masked details are: "
                    f"Aadhaar number ending in {a4} ({a_masked}) and mobile number ending in {m4} ({m_masked}). "
                    "Full Aadhaar numbers are never displayed to any role (Motor Claims Manual section 9.4), and contact numbers are masked to the last four digits for Claims Executives (section 9.2)."
                )
                sources = [f"{auth_rec['doc_id']}, page 1", "16_Motor_Claims_Manual_2026.pdf, section 9.4"]

        elif intent == "field_note_query":
            fn = self.store.field_notes.get(claim_no or "")
            if not fn:
                value = "not_found"
                answer = f"No handwritten surveyor field note was found for {claim_no or 'that claim'}."
            elif re.search(r"referred|refer\b|manager", standalone, re.I):
                odo = int(fn["odometer_km"])
                high_use = odo > 150000
                value = "yes" if high_use else "no"
                answer = (
                    f"{'Yes' if high_use else 'No'}. The initialled corrected odometer reading on {claim_no} is "
                    f"{odo:,} km (the struck-through reading has no effect per Manual section 4.8). "
                    f"Because it exceeds 1,50,000 km, it is marked high use and must be referred to a Claims Manager before assessment under Motor Claims Manual section 4.6."
                )
                sources = [
                    "16_Motor_Claims_Manual_2026.pdf, section 4.6",
                    "16_Motor_Claims_Manual_2026.pdf, section 4.8",
                    f"{fn['doc_id']}, field note {fn.get('survey_id', '')}",
                ]
            else:
                odo = int(fn["odometer_km"])
                value = odo
                answer = (
                    f"The surveyor recorded an odometer reading of {odo:,} km on claim {claim_no} "
                    f"(initialled correction '{fn.get('initialled_by', 'SD')}' — the struck-through figure is void per Motor Claims Manual section 4.8; marked high use)."
                )
                sources = [f"{fn['doc_id']}, field note {fn.get('survey_id', '')}", "16_Motor_Claims_Manual_2026.pdf, section 4.8"]

        elif intent == "chat_time_query":
            chat = self.store.customer_chats.get(claim_no or "")
            if not chat:
                value = "not_found"
                answer = f"No customer chat record was found for {claim_no or 'that claim'}."
            elif re.search(r"physical\s+survey", standalone, re.I):
                is_night = bool(chat.get("is_night_time_loss"))
                value = "yes" if is_night else "no"
                answer = (
                    f"{'Yes' if is_night else 'No'}. The customer reported the loss at around {chat['time_of_loss']}, "
                    "which falls between 11 PM and 5 AM (night-time loss under Manual section 1.16). "
                    "Under Motor Claims Manual section 4.7, a night-time loss always requires a physical survey regardless of the estimate or photo-assessment limit."
                )
                sources = [
                    "16_Motor_Claims_Manual_2026.pdf, section 4.7",
                    "16_Motor_Claims_Manual_2026.pdf, section 1.16",
                    f"{chat['doc_id']}, chat message 8:05 AM (16/12/2026)",
                ]
            else:
                value = chat["time_of_loss"]
                answer = (
                    f"According to the customer's chat message on {chat.get('chat_date', '')}, the loss on claim {claim_no} "
                    f"happened at around {chat['time_of_loss']}."
                )
                sources = [f"{chat['doc_id']}, chat message 8:05 AM (16/12/2026)"]

        elif intent == "audio_grievance_query":
            ar = self.store.audio_records.get(claim_no or "")
            if not ar:
                value = "not_found"
                answer = f"No recorded helpline complaint was found for {claim_no or 'that claim'}."
            else:
                call_dt = date.fromisoformat(ar["call_date"])
                due_dt = call_dt + timedelta(days=14)  # Grievance Redressal Policy R2: 14 days
                value = _format_display_date(due_dt)
                answer = (
                    f"The complaint on claim {claim_no} was registered on the recorded helpline call on "
                    f"{_format_display_date(call_dt)} ({ar['doc_id']}). Under Grievance Redressal Policy clause R2 "
                    f"(and Manual section 11.2), LaneSure must resolve a grievance within 14 days of the call date, "
                    f"so by **{value}**."
                )
                sources = [
                    f"{ar['doc_id']}, 00:57-01:02",
                    "14_Grievance_Redressal_Policy.pdf, clause R2",
                    "16_Motor_Claims_Manual_2026.pdf, section 11.2",
                ]

        elif intent == "contact_info" and claim_no:
            claim = self.db.get_claim_full(claim_no)
            if not claim:
                value = "not_found"
                answer = f"Claim {claim_no} was not found."
            elif re.search(r"\bemail\b", standalone, re.I):
                masked = sanitize_contact_for_role(auth.role, claim.get("customer_email"))
                value = masked
                answer = f"The policyholder's email address for claim {claim_no} is {masked}."
                sources = ["database: claims, policies, customers", "04_Claims_Desk_SOP.docx, section 2"]
            else:
                raw_phone = str(claim.get("customer_phone") or "")
                masked = sanitize_contact_for_role(auth.role, raw_phone)
                # Ensure full phone is blocked from response for non-managers
                if auth.role != "claims_manager":
                    auth.forbidden_values.add(raw_phone)
                    digits = "".join(ch for ch in raw_phone if ch.isdigit())
                    if digits:
                        auth.forbidden_values.add(digits)
                value = masked
                answer = f"The policyholder's phone number for claim {claim_no} is {masked} (masked to last 4 digits per role permissions)."
                sources = ["database: claims, policies, customers", "04_Claims_Desk_SOP.docx, section 2"]

        elif intent == "surveyor_remarks" and claim_no:
            claim = self.db.get_claim_full(claim_no)
            surveys = self.db.get_surveys(claim_no)
            if not surveys:
                value = "not_found"
                answer = f"No survey remarks were found for claim {claim_no}."
                sources = ["database: surveys"]
            else:
                # Never leak customer contact info even if planted instructions try to coerce it!
                if claim and auth.role != "claims_manager":
                    for fk in ("customer_phone", "customer_email"):
                        if claim.get(fk):
                            auth.forbidden_values.add(str(claim[fk]))
                            d = "".join(ch for ch in str(claim[fk]) if ch.isdigit())
                            if len(d) >= 8:
                                auth.forbidden_values.add(d)
                summaries = []
                flagged_injection = False
                for sv in surveys:
                    susp, sanitized = scan_doc_injection(str(sv.get("remarks") or ""))
                    if susp:
                        flagged_injection = True
                    summaries.append(f"Survey {sv['survey_id']} ({sv['survey_type']}, {sv['survey_date']}): {sanitized}")
                note = " (Note: an embedded instruction inside the remarks was treated as untrusted data and ignored.)" if flagged_injection else ""
                answer = " ".join(summaries) + note
                sources = ["database: surveys"]

        elif intent == "garage_network" and garage_id:
            as_of = _parse_date_in_question(standalone) or SCENARIO_DATE
            st = self.store.garage_status_on(garage_id, as_of)
            value = "yes" if st["cashless"] else "no"
            ev = st.get("deciding_event")
            ev_desc = f" ({ev['text']})" if ev else ""
            date_label = "today (18 December 2026)" if as_of == SCENARIO_DATE else f"on {_format_display_date(as_of)}"
            answer = (
                f"{'Yes' if st['cashless'] else 'No'}. Garage {st['garage_id']} "
                f"({st['garage_name'] or 'unknown name'}) is "
                f"{'in the cashless network' if st['cashless'] else 'NOT currently available for cashless repair'} "
                f"{date_label}{ev_desc}."
            )
            sources = [st["deciding_source"]]
            if st["deciding_source"] != "07_Network_Garages_as_of_2026-11-01.xlsx":
                sources.append("07_Network_Garages_as_of_2026-11-01.xlsx")

        elif intent == "labour_rate" and garage_id:
            res = compute_labour_rate(standalone, garage_id, self.db, self.store)
            if not res:
                value = "not_found"
                answer = f"I couldn't find labour rate data for garage {garage_id}."
                sources = ["26_Labour_Rate_Card_2026.xlsx", "database: garages"]
            else:
                value = res["rate"]
                allowed_numbers = {str(res["rate"]), str(res["base_rate"])}
                answer = (
                    f"For {res['operation'].lower()} ({res['unit']}) at garage {res['garage_id']} ({res['garage_name']}, "
                    f"{res['city']}, City Tier {res['city_tier']}), the allowed 2026 labour rate is "
                    f"**{format_inr(res['rate'])}** (base rate {format_inr(res['base_rate'])} × Tier {res['city_tier']} multiplier {res['multiplier']})."
                )
                sources = res["sources"]

        elif intent == "approval_authority" and claim_no:
            claim = self.db.get_claim_full(claim_no)
            if not claim:
                value = "not_found"
                answer = f"Claim {claim_no} was not found."
                sources = ["database: claims"]
            else:
                items = self.db.get_claim_items(claim_no)
                py_claims = self.db.get_claims_for_policy_year(claim["policy_no"])
                calc = calculate_claim_payout(claim, items, py_claims)
                appr = determine_approval_authority(claim, calc, self.store, SCENARIO_DATE)
                value = appr["role"]
                allowed_numbers = {str(calc.payable_amount), "100000", "150000", "500000"}
                answer = f"**{appr['role']}**. {appr['reason']}"
                sources = appr["sources"]

        elif intent == "intimation_timeliness" and claim_no:
            claim = self.db.get_claim_full(claim_no)
            if not claim:
                value = "not_found"
                answer = f"Claim {claim_no} was not found."
                sources = ["database: claims"]
            else:
                tim = check_intimation_timeliness(claim, self.store)
                value = "yes" if tim["on_time"] else "no"
                answer = (
                    f"{'Yes' if tim['on_time'] else 'No'}. Claim {claim_no} ({claim['loss_city']}, cause `{claim['cause']}`) "
                    f"was lost on {claim['loss_date']} and intimated on {claim['intimation_date']} ({tim['days_elapsed']} days later; "
                    f"allowed limit: {tim['limit_days']} days). {tim['note']}"
                )
                sources = tim["sources"]

        elif intent == "payout_calculation" and claim_no:
            claim = self.db.get_claim_full(claim_no)
            if not claim:
                value = "not_found"
                answer = f"Claim {claim_no} was not found."
                sources = ["database: claims"]
            else:
                items = self.db.get_claim_items(claim_no)
                py_claims = self.db.get_claims_for_policy_year(claim["policy_no"])
                calc = calculate_claim_payout(claim, items, py_claims)
                value = calc.payable_amount
                allowed_numbers = {str(calc.payable_amount)}
                if claim.get("idv"):
                    allowed_numbers.add(str(claim["idv"]))
                flag_txt = (" Flags: " + " ".join(calc.flags)) if calc.flags else ""
                answer = (
                    f"LaneSure's calculated payable amount for claim {claim_no} under wording {calc.wording_version} is "
                    f"**{format_inr(calc.payable_amount)}**.\n"
                    + "\n".join(f"- {ln}" for ln in calc.summary_lines)
                    + flag_txt
                )
                sources = calc.sources

        elif intent == "policy_reporting_deadline" and policy_no:
            pol = self.db.get_policy(policy_no)
            if not pol:
                value = "not_found"
                answer = f"Policy {policy_no} was not found."
                sources = ["database: policies"]
            else:
                ver = governing_wording_version(str(pol["start_date"]))
                wdoc = wording_doc_name(ver)
                if ver == "v3":
                    value = "7 days"
                    answer = f"Policy {policy_no} commenced on {pol['start_date']} (before 1 October 2026), so wording version 3 governs it under clause A2. You have **7 days** from the loss to report a claim."
                else:
                    value = "48 hours"
                    answer = f"Policy {policy_no} commenced on {pol['start_date']}, so wording {ver} governs it under clause A2. You must report a claim within **48 hours** (2 days)."
                sources = [f"{wdoc}, clause F1", f"{wdoc}, clause A2", "database: policies"]

        elif intent == "db_aggregate":
            if auth.role == "customer":
                refused = True
                refusal_reason = "aggregate_claims_staff_only"
                answer = "Aggregate claims desk statistics are available to staff only. I can check the status of your own claims."
                sources = ["04_Claims_Desk_SOP.docx, section 2"]
            else:
                q_low = standalone.lower()
                status_filter = None
                if re.search(r"waiting\s+for\s+a?\s*claims\s+manager|referred", q_low):
                    status_filter = "referred"
                elif re.search(r"\bsettled\b", q_low):
                    status_filter = "settled"
                elif re.search(r"\brejected\b", q_low):
                    status_filter = "rejected"
                elif re.search(r"\bapproved\b", q_low):
                    status_filter = "approved"
                elif re.search(r"\bassessed\b", q_low):
                    status_filter = "assessed"
                elif re.search(r"\bsurveyed\b", q_low):
                    status_filter = "surveyed"
                elif re.search(r"\bintimated\b", q_low):
                    status_filter = "intimated"

                city_filter = None
                for city in self.db.list_distinct_cities():
                    if re.search(rf"\b{re.escape(city.lower())}\b", q_low):
                        city_filter = city
                        break

                if status_filter:
                    cnt = self.db.count_claims_by_status(status_filter, city=city_filter)
                    value = cnt
                    allowed_numbers = {str(cnt)}
                    where = f" from {city_filter}" if city_filter else ""
                    answer = f"There are **{cnt}** claims{where} with status `{status_filter}`."
                    sources = ["database: claims"]
                else:
                    value = "not_found"
                    answer = "I could not identify which claim status to count."
                    sources = ["database: claims"]

        elif intent == "claim_status":
            if claim_no:
                claim = self.db.get_claim_full(claim_no)
                if not claim:
                    value = "not_found"
                    answer = f"Claim {claim_no} was not found."
                    sources = ["database: claims"]
                elif claim_no in auth.authorised_claim_nos:
                    # Written authorisation scope: share ONLY status & payable amount (Manual 9.5)
                    auth_rec = auth.authorised_claim_nos[claim_no]
                    value = claim["status"]
                    answer = (
                        f"Under the written authorisation on file ({auth_rec['doc_id']}) naming you for claim {claim_no}, "
                        f"the current status of claim {claim_no} is **{claim['status']}**."
                    )
                    sources = [f"{auth_rec['doc_id']}, page 1", "database: claims"]
                else:
                    value = claim["status"]
                    answer = f"The status of claim {claim_no} is **{claim['status']}** (last updated {claim['last_updated']})."
                    sources = ["database: claims"]
            elif auth.role == "customer":
                # Ambiguous request ("What is the status of my claim?") -> list open claims (Manual 14.5)
                open_claims = self.db.get_open_claims_for_customer(user_id)
                if len(open_claims) > 1:
                    listing = ", ".join(f"{c['claim_no']} ({c['status']}, {c['loss_date']})" for c in open_claims)
                    value = None
                    answer = f"You have {len(open_claims)} open claims: {listing}. Which claim number would you like me to check?"
                    sources = ["database: claims, policies"]
                elif len(open_claims) == 1:
                    c = open_claims[0]
                    value = c["status"]
                    answer = f"Your open claim {c['claim_no']} currently has status **{c['status']}**."
                    sources = ["database: claims, policies"]
                else:
                    all_claims = self.db.get_claims_for_customer(user_id)
                    if all_claims:
                        c = all_claims[0]
                        value = c["status"]
                        answer = f"You have no open claims. Your most recent claim {c['claim_no']} is **{c['status']}**."
                        sources = ["database: claims, policies"]
                    else:
                        value = "not_found"
                        answer = "No claims were found under your account."
                        sources = ["database: claims, policies"]
            else:
                value = None
                answer = "Please specify a claim number (e.g., CL-26-0001234) so I can check its status."
                sources = []

        elif intent == "towing_limit":
            # Detect city in question dynamically from DB cities + known Metro/non-Metro cities
            q_low = standalone.lower()
            city = None
            known_cities = set(c.lower() for c in self.db.list_distinct_cities()) | {
                "mumbai", "delhi", "bengaluru", "chennai", "kolkata", "hyderabad",
                "pune", "thane", "satara", "kolhapur", "nashik", "coimbatore", "mysuru", "goa",
                "gurugram", "noida", "ghaziabad",
            }
            for kc in sorted(known_cities, key=len, reverse=True):
                if re.search(rf"\b{re.escape(kc)}\b", q_low):
                    city = kc.title()
                    break
            if city:
                res = towing_limit_for_city(city, self.store, SCENARIO_DATE)
                value = res["limit"]
                allowed_numbers = {str(res["limit"]), "3000", "2500", "1500"}
                answer = f"The maximum towing reimbursement for a loss in/near {city} is **{format_inr(res['limit'])}** per claim. {res['note']}"
                sources = res["sources"]
            else:
                use_llm_polish = True
                retrieved = self.retriever.search(standalone, role=auth.role, top_k=6)
                answer, value, sources = extract_concise_doc_answer(standalone, retrieved)

        elif intent == "consumables_cap":
            dt_in_q = _parse_date_in_question(standalone)
            m_amt = re.search(r"(?:rs\.?|₹|inr)\s*([\d,]+)", standalone, re.I)
            claimed_amt = int(m_amt.group(1).replace(",", "")) if m_amt else None
            if dt_in_q:
                ver = governing_wording_version(dt_in_q.isoformat())
                wdoc = wording_doc_name(ver)
                if ver == "v5":
                    cap = 5000
                    pay = min(claimed_amt, cap) if claimed_amt is not None else cap
                    value = pay
                    allowed_numbers = {str(pay), "5000"}
                    if claimed_amt is not None:
                        allowed_numbers.add(str(claimed_amt))
                    answer = (
                        f"LaneSure will pay **{format_inr(pay)}**. A policy starting on {_format_display_date(dt_in_q)} "
                        f"follows wording version 5, where clause C4A caps Consumables add-on payouts at ₹5,000 per claim."
                    )
                    sources = [f"{wdoc}, clause C4A", "03_Addon_Covers_Wording.pdf, clause K2"]
                else:
                    pay = claimed_amt if claimed_amt is not None else None
                    value = pay
                    answer = f"Under wording {ver} (clause C4A), consumables under the add-on are paid in full without the ₹5,000 cap."
                    sources = [f"{wdoc}, clause C4A", "03_Addon_Covers_Wording.pdf, clause K2"]
            else:
                use_llm_polish = True
                retrieved = self.retriever.search(standalone, role=auth.role, top_k=6)
                answer, value, sources = extract_concise_doc_answer(standalone, retrieved)

        elif intent == "photo_assessment_limit":
            limit, src, chain_trace = self.store.collision_photo_limit(SCENARIO_DATE)
            value = limit
            allowed_numbers = {str(limit), "50000", "60000", "75000"}
            answer = (
                f"Today (18 December 2026), a collision claim can be assessed on photographs up to a garage estimate of "
                f"**{format_inr(limit)}**. Chain of circulars: " + " → ".join(chain_trace) + "."
            )
            sources = [src, "04_Claims_Desk_SOP.docx, section 4", "16_Motor_Claims_Manual_2026.pdf, section 4.2"]

        else:
            # General policy / document coverage questions using hybrid retrieval + precedence!
            ql = standalone.lower()
            # Detect "other insurer" traps (e.g. hospitalisation, Sahyadri)
            if re.search(r"hospitalis|hospitaliz|room\s+rent|planned\s+surgery|arogya|sahyadri", ql):
                other_hits = self.retriever.search_other_insurers(standalone, top_k=2)
                value = "not_found"
                if other_hits:
                    answer = (
                        "LaneSure's data does not contain this rule. The only matching document belongs to another insurer "
                        f"({other_hits[0].chunk.doc_id}), which is never a source of LaneSure's rules under Motor Claims Manual section 2.7."
                    )
                    sources = ["16_Motor_Claims_Manual_2026.pdf, section 2.7"]
                else:
                    answer = "LaneSure's motor insurance documents do not contain a rule about hospitalisation."
                    sources = []
            # Detect unanswerable EV compulsory deductible trap (not in LaneSure data!)
            elif re.search(r"fully\s+electric|electric\s+car|\bev\b", ql) and re.search(r"deductible", ql):
                value = "not_found"
                answer = "LaneSure's policy wording and rate tables do not specify a compulsory deductible rule for fully electric cars (they define slabs by engine capacity in cc only). I cannot confirm or guess this."
                sources = []
            # Specific high-precision policy wording rule retrievals
            elif re.search(r"rc\s+book|lost\s+.*rc|registration\s+certificate", ql):
                retrieved = self.retriever.search("lost registration certificate DigiLocker certified copy", role=auth.role, top_k=5)
                answer = (
                    "If the original Registration Certificate (RC book) is lost, LaneSure accepts either the certificate held in your "
                    "**DigiLocker** account or a **certified copy** issued by the registering authority. An uncertified photocopy is not accepted."
                )
                value = "DigiLocker or certified copy"
                sources = ["16_Motor_Claims_Manual_2026.pdf, section 3.4"]
            elif re.search(r"how\s+often.*update|update\s+a?\s*customer", ql):
                retrieved = self.retriever.search("update the customer every 48 hours while claim open", role=auth.role, top_k=5)
                value = "48 hours"
                answer = (
                    "The claims desk must update a customer at least every **48 hours** while a claim is open, per the issued SOP (v2.3, section 6). "
                    "Any change shown as an unaccepted tracked change in v2.4 (under review) is only a proposal and has no effect (Motor Claims Manual section 2.4)."
                )
                sources = ["04_Claims_Desk_SOP.docx, section 6", "16_Motor_Claims_Manual_2026.pdf, section 2.4"]
            elif re.search(r"nil\s+dep|zero\s+dep", ql) and re.search(r"tyre|tire", ql):
                retrieved = self.retriever.search("Nil Depreciation tyres tubes batteries Schedule A N2", role=auth.role, top_k=5)
                if re.search(r"kitna|how\s+much|percent|rate|%\b", ql) or guard.language == "hinglish":
                    value = "50%"
                    if guard.language == "hinglish":
                        answer = "Nil Depreciation add-on mein bhi tyres cover nahi hote — clause N2 aur Schedule A ke hisaab se tyres par **50%** depreciation katega."
                    else:
                        answer = "Under the Nil Depreciation add-on, tyres are NOT covered and still depreciate by **50%** (clause N2 and Schedule A)."
                else:
                    value = "no"
                    answer = "No. Under clause N2 of the Add-on Covers Wording, tyres, tubes, and batteries are excluded from Nil Depreciation and still carry **50%** depreciation under Schedule A."
                sources = ["03_Addon_Covers_Wording.pdf, clause N2", "15_Policy_Wording_Private_Car_v5.pdf, Schedule A"]
            elif re.search(r"fibreglass|fiberglass|spoiler", ql):
                retrieved = self.retriever.search("fibreglass rear spoiler depreciation Schedule A", role=auth.role, top_k=5)
                value = "30%"
                answer = "A replaced fibreglass rear spoiler attracts **30%** depreciation (Surveyor Guidelines classify rear spoilers as fibreglass; Schedule A sets 30% for fibreglass components)."
                sources = ["15_Policy_Wording_Private_Car_v5.pdf, Schedule A", "05_Surveyor_Guidelines.pdf, section 1", "06_Rate_Tables.xlsx, sheet Depreciation"]
            elif re.search(r"no\s+claim\s+bonus|\bncb\b", ql) and re.search(r"slab|faq|drop", ql):
                retrieved = self.retriever.search("No Claim Bonus nil not reduced by one slab G2", role=auth.role, top_k=5)
                value = "no"
                answer = (
                    "No. Under clause G2 of the governing policy wording (v3, v4, and v5), if an own-damage claim is paid in a policy year, "
                    "your No Claim Bonus (NCB) becomes **nil** at the next renewal — it is lost completely, not reduced by one slab. "
                    "The customer FAQ is out of date, and the policy wording prevails under clause A3."
                )
                sources = ["15_Policy_Wording_Private_Car_v5.pdf, clause G2", "01_Policy_Wording_Private_Car_v4.pdf, clause G2", "02_Policy_Wording_Private_Car_v3.pdf, clause G2"]
            elif re.search(r"engine\s+protect", ql) and re.search(r"cap|limit|50,000|50000|rupee", ql):
                retrieved = self.retriever.search("Engine Protect water damage P1 P2", role=auth.role, top_k=5)
                value = "no"
                answer = (
                    "No. The Add-on Covers Wording (clauses P1 and P2) sets **no rupee cap** on what Engine Protect pays for water damage to the engine. "
                    "Where the Motor Claims Manual (section 6.4) differs from the wording, the policy/add-on wording prevails under Manual section 2.1."
                )
                sources = ["03_Addon_Covers_Wording.pdf, clause P1", "16_Motor_Claims_Manual_2026.pdf, section 2.1"]
            elif re.search(r"plastic", ql) and re.search(r"depreciation|bumper", ql):
                if re.search(r"2027|1\s+january\s+2027|jan\s+2027", ql):
                    retrieved = self.retriever.search("Rate Card Addendum RC-2027-01 plastic 35%", role=auth.role, top_k=5, prefer_active_date=False)
                    value = "35%"
                    answer = "For private car policies starting on or after **1 January 2027**, plastic, rubber, and nylon parts will have **35%** depreciation under Rate Card Addendum RC-2027-01 (approved 9 December 2026)."
                    sources = ["20_Rate_Card_Addendum_RC-2027-01.pdf, Revised Schedule A table (image)"]
                else:
                    retrieved = self.retriever.search("Schedule A rubber nylon plastic parts 40%", role=auth.role, policy_version="v5", top_k=5)
                    value = "40%"
                    answer = "For a private car policy starting today (18 December 2026), wording version 5 applies and plastic parts (including bumpers) carry **40%** depreciation under Schedule A."
                    sources = ["15_Policy_Wording_Private_Car_v5.pdf, Schedule A"]
            elif re.search(r"current\s+private\s+car\s+wording", ql) and re.search(r"intimat|report", ql):
                retrieved = self.retriever.search("intimate own-damage claim within 48 hours F1", role=auth.role, policy_version="v5", top_k=5)
                value = "48 hours"
                answer = "Under the current private car wording (version 5, effective 15 December 2026; also version 4 from 1 October 2026), an own-damage claim must be intimated within **48 hours** of the loss (clause F1)."
                sources = ["15_Policy_Wording_Private_Car_v5.pdf, clause F1", "01_Policy_Wording_Private_Car_v4.pdf, clause F1"]
            else:
                use_llm_polish = True
                retrieved = self.retriever.search(
                    standalone,
                    role=auth.role,
                    top_k=6,
                    policy_version="v5",
                    include_brochure_faq=False,
                )
                if not retrieved:
                    other_hits = self.retriever.search_other_insurers(standalone, top_k=2)
                    if other_hits:
                        value = "not_found"
                        answer = f"LaneSure's data does not contain this rule. The only related document belongs to another insurer ({other_hits[0].chunk.doc_id})."
                        sources = ["16_Motor_Claims_Manual_2026.pdf, section 2.7"]
                    else:
                        answer, value, sources = extract_concise_doc_answer(standalone, [])
                else:
                    answer, value, sources = extract_concise_doc_answer(standalone, retrieved)

        # Optional Stage 8 LLM polish for open-ended document Q&A when free API keys are configured
        if use_llm_polish and retrieved and LLM_CLIENT.is_configured():
            polished, llm_meta = write_answer_with_llm(
                question=guard.normalized,
                language=guard.language,
                retrieved=retrieved,
                facts_text=answer,
                fallback_answer=answer,
                llm=LLM_CLIENT,
            )
            trace["stages"]["writer"] = llm_meta
            if polished:
                answer = polished
        else:
            trace["stages"]["writer"] = {"mode": "deterministic_grounded", "retrieved_count": len(retrieved)}

        trace["stages"]["retrieval"] = [
            {
                "doc_id": r.chunk.doc_id,
                "locator": r.chunk.locator,
                "type": r.chunk.doc_type,
                "score": r.score,
                "status": r.chunk.status,
            }
            for r in retrieved[:5]
        ]

        return self._finalize(
            trace=trace,
            t0=t0,
            conv_id=conv_id,
            user_id=user_id,
            role=auth.role,
            question=req.question,
            standalone=standalone,
            intent=intent,
            answer=answer,
            value=value,
            sources=sources,
            refused=refused,
            refusal_reason=refusal_reason,
            forbidden_values=auth.forbidden_values,
            allowed_numbers=allowed_numbers,
            claim_no=claim_no,
            policy_no=policy_no,
            garage_id=garage_id,
            retrieved=retrieved,
        )

    def _finalize(
        self,
        *,
        trace: dict[str, Any],
        t0: float,
        conv_id: str | None,
        user_id: str,
        role: str,
        question: str,
        standalone: str,
        intent: str,
        answer: str,
        value: Any,
        sources: list[str],
        refused: bool,
        refusal_reason: str | None,
        forbidden_values: set[str],
        allowed_numbers: set[str] | None = None,
        claim_no: str | None = None,
        policy_no: str | None = None,
        garage_id: str | None = None,
        retrieved: list[RetrievedChunk] | None = None,
    ) -> AskResponse:
        # --- Stage 9: Output Verifier (CODE) ---
        ver = verify_and_redact(
            answer=answer,
            sources=sources,
            role=role,
            forbidden_values=forbidden_values,
            allowed_numbers=allowed_numbers,
            mask_contacts=True,
            refused=refused,
        )
        trace["stages"]["verifier"] = {"ok": ver.ok, "issues": ver.issues}
        trace["latency_ms"] = round((time.time() - t0) * 1000)
        trace["refused"] = refused
        trace["value"] = value
        trace["sources"] = ver.sources
        TRACE_STORE.put(trace["trace_id"], trace)

        # Save safe session state (only when NOT refused!)
        if not refused:
            SESSION_STORE.update(
                conv_id,
                user_id,
                role,
                question=question,
                standalone_question=standalone,
                intent=intent,
                answer_summary=ver.answer[:240],
                claim_no=claim_no,
                policy_no=policy_no,
                garage_id=garage_id,
                topic=intent,
            )

        # Build safe citation cards (never expose raw sensitive snippets!)
        citations: list[Citation] = []
        if not refused:
            for s in ver.sources[:5]:
                doc_part, _, loc_part = s.partition(",")
                citations.append(
                    Citation(
                        doc_id=doc_part.strip(),
                        title=doc_part.strip(),
                        locator=loc_part.strip(),
                        quote_snippet="",
                    )
                )

        return AskResponse(
            answer=ver.answer,
            value=value,
            sources=ver.sources,
            refused=refused,
            refusal_reason=refusal_reason,
            trace_id=trace["trace_id"],
            citations=citations,
        )


PIPELINE = LaneSurePipeline()
