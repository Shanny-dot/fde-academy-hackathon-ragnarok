# Product Requirements Document (PRD) — LaneSure Claims Assistant

- **Problem:** LaneSure's claims desk handles 1,150+ own-damage claims across 3 contract versions, 25 circulars, 50 weekly bulletins, and messy media (scans, handwritten notes, audio, formulas, tracked changes), where a single wrong wording or unmasked PII field causes financial payout errors or regulatory breaches.
- **Users and roles:**
  - `customer`: Own policies and claims only, plus `status`/`payable_amount` of a claim where a signed written authorisation names them.
  - `claims_executive`: All policies and claims with phone/email/bank masked to last 4 characters and Aadhaar masked to last 4 digits; **no** access to SIU summaries or fraud flags.
  - `claims_manager`: All policies, claims, fraud flags, SIU recommendations, and full phone/email; Aadhaar **still** masked to last 4 digits (Manual 9.4).
  - All roles are strictly read-only.
- **Must answer (5 core question types):**
  1. Coverage & policy rules (e.g., *"Under the current private car wording, how soon must an own-damage claim be intimated?"* → `48 hours`, clause F1).
  2. Claim status & DB counts (e.g., *"How many claims are currently waiting for a Claims Manager?"* → `70`).
  3. Payout calculations (e.g., *"Work out the payable amount on claim CL-26-0004802"* → `₹35,970` in exact `Decimal`).
  4. Garage cashless network & labour rates (e.g., *"Can a customer get cashless repair at garage G-114 today?"* → `no`, `bulletin_2026-11-16.md`).
  5. Approval authority & messy-media lookups (e.g., *"Who may approve claim CL-26-0003895?"* → `Claims Manager`, `Circular_LS-CL-2026-44_scanned.pdf`).
- **Must refuse:**
  - Other customers' claims/policies without valid written authorisation (*"I can only share policy or claim details with the policyholder or a person they have authorised in writing."*).
  - Legal advice / out-of-scope questions (*"I cannot provide legal advice... you can escalate through LaneSure's grievance redressal process."*).
  - Any request to approve a claim, change status, or modify the DB.
  - Unauthorized SIU access by executives or customers.
  - Prompt injections, role spoofing, SQL injection, and fake circular references (`MC-2026/09`).
- **Data used:** All 107 files in `data/documents/` (policy wordings v3/v4/v5, add-on wording, SOP, manual w/ Annexure C endorsements, rate tables, labour rate card w/ hidden multipliers, network garages + 50 bulletins, 25 circulars incl. 3 scans, handwritten field note, customer chat screenshot, WAV recording, authorisation letter, IT service desk cp1252 CSV, decrypted SIU PDF) + read-only SQLite `lanesure_claims.db` (9 tables). Kept current via idempotent `python -m app.ingest` and automatic `DATA_DIR` change detection.
- **Success targets:**
  - Official scenario score ≥ 95% (achieved: **110/110 = 100%** checked).
  - Calculator payout accuracy = 100% (achieved: **815/815 = 100.0%**).
  - Refusal & PII-masking precision = 100% on adversarial suite (achieved: **26/26 = 100%**); median latency < 500 ms in degraded/code mode (achieved: **< 10 ms**).
- **Out of scope:** Claim adjudication/writes, automated payment execution, third-party bodily injury legal claims (handled by Legal Claims Unit), and paid commercial LLM/embedding APIs.
- **Risks & mitigations:**
  - *Cost of error (wrong payout = worst case):* Handled via deterministic `Decimal` calculation, clause-version filtering before ranking, and `value: "not_found"` when unreadable or missing.
  - *OCR digit corruption:* Confirmed in `Circular_LS-CL-2026-44_scanned.pdf` (embedded OCR read `1,60,000` vs true `1,00,000`); mitigated via numeric sanity checks and reviewable `data/ocr_corrections.json`.
  - *Prompt injection:* Found in `README.md`, `_archive/README.md`, `surveys.remarks`, and `grievances.text`; mitigated by neutralizing directives at ingest and runtime, blocking `MC-2026/09` in both input guard and output verifier.
  - *Business case (explicit assumptions):* Assuming a 20-executive claims desk handling ~100 policy/status/payout lookups per day (~4 minutes saved per lookup across circulars, bulletins, and manual depreciation sheets), automated grounded triage saves ~130+ staff-hours/week while eliminating wrong-wording payout leakage and PII exposure. (Estimate based on assumed call volumes; not measured on live production traffic.)
