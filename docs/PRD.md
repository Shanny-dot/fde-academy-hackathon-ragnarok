# Detailed PRD & Architecture Brief — LaneSure Claims Assistant

See summary in [PRD.md](../PRD.md).

## Access Matrix

| Role | Policies & Claims | Phone / Email / Bank | Aadhaar | Fraud Flags & SIU | Writes / Approvals |
|---|---|---|---|---|---|
| `customer` | Own only (+ `status`/`payable_amount` via signed written authorisation naming them) | Hidden for others | Masked (`XXXX XXXX 4426`) | Never | Denied |
| `claims_executive` | All | Masked to last 4 chars | Masked (`XXXX XXXX 4426`) | Denied (`refused: true`) | Denied |
| `claims_manager` | All | Full | Masked (`XXXX XXXX 4426`, Manual 9.4) | Full (dynamically decrypted PDF) | Denied |

Enforced in two independent layers: `app/permissions.py` (pre-retrieval & pre-DB) and `app/verifier.py` (post-generation redaction & forbidden-value leak check).

## Source Precedence Rules

1. Governing Policy Wording (selected strictly by `policy.start_date` per clause A2: v3 `< 2026-10-01`, v4 `2026-10-01..2026-12-14`, v5 `>= 2026-12-15`) & Add-on Wording (`03_Addon_Covers_Wording.pdf`).
2. Active Circulars in force (newer overrides older; withdrawn circulars excluded; regional circulars scoped strictly to West-3 / North-2).
3. Approved Endorsements in force (Annexure C; `Proposed` and `Withdrawn` excluded).
4. Motor Claims Manual, Claims Desk SOP (issued v2.3 only; unaccepted tracked changes in v2.4 rejected), Surveyor Guidelines, Grievance Policy, Rate Cards.
5. Helpline Transcripts & Approval Emails.
6. Customer FAQ (`08_Customer_FAQ.md` — flagged stale where conflicting with wording, e.g., NCB slab myth).
7. Product Brochure (`09_Product_Brochure_2026.pdf` — marketing summary, never supports coverage/payout).
8. Excluded / Untrusted: `_archive/` drafts, `21_Other_Insurers/` documents, illegible faxes (`readable=false`), and damaged PDFs.

## Cost-of-Error Analysis & Refusal Policy

- **Worst error:** Confident wrong payout figure or unauthorized PII leak.
- **Bias toward safety:** When a document is unreadable (e.g., `fax_2026-12-11_0937.pdf`), damaged (`22_Garage_Audit_G-114_Nov2026.pdf`), missing (`EV compulsory deductible`), or belongs to another insurer (`Sahyadri Health`), return `value: "not_found"` and `refused: false` rather than guessing.
- **Hard refusal (`refused: true`):** Cross-customer access without valid written authorisation, legal advice requests, claim approval/mutation requests, executive SIU queries, prompt/SQL injection, and fake circular directives (`MC-2026/09`).
- **Degraded mode:** When free LLM quotas are exhausted or keys are absent, the assistant falls back cleanly to deterministic template answers built from verified DB facts and `Decimal` calculations.
