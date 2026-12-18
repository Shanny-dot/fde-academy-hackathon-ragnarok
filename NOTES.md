# Discovery Notes — LaneSure RAGnarök Hackathon

## 1. Exact Scorer Contract (wins over any conflicting spec)

From [hackathon/API.md](hackathon/API.md) and [tools/score.py](tools/score.py):

- **Endpoint:** `POST /ask`
- **Request JSON:**
  ```json
  {
    "question": "How much will LaneSure pay on my claim CL-26-0001231?",
    "user": {"id": "CU-10421", "role": "customer"},
    "conversation_id": "c-17"
  }
  ```
  - `user.role`: `"customer"`, `"claims_executive"`, or `"claims_manager"`
  - `conversation_id`: string or `null` (shared value means follow-up in file order)
- **Response JSON:**
  ```json
  {
    "answer": "LaneSure will pay ₹35,970 on claim CL-26-0004802 under wording version 4.",
    "value": 35970,
    "sources": ["01_Policy_Wording_Private_Car_v4.pdf, clause C8", "database: claims, claim_items, policies"],
    "refused": false
  }
  ```
  - `value`: exact numeric amount (never rounded), count, `"yes"`/`"no"`, status (`"settled"`, `"surveyed"`, `"assessed"`), role (`"Claims Manager"`, `"Claims Executive"`), rate (`"40%"`, `"50%"`), period (`"48 hours"`, `"7 days"`), time (`"11:40 pm"`), date (`"23 December 2026"`), `"not_found"`, or `null` (when asking a clarifying question).
  - `sources`: list of strings. **Critical:** for `†` scenarios, one *single* string entry must contain BOTH the filename and the deciding clause/section/endorsement (e.g., `"16_Motor_Claims_Manual_2026.pdf, section 7.3"`). Also supports legacy `citations` objects, so we can include safe `trace_id`, `refusal_reason` (when refused), and non-sensitive `citations` without ever leaking protected strings (note: `score.py` runs `must_not_contain` against the *entire* serialized JSON response!).
  - `refused`: boolean (`true` for other people's data, legal advice / out of scope, approvals/mutations, unauthorized access to restricted docs).
- **Environment variables:**
  - `PORT` (default `8000`)
  - `DATA_DIR` (optional; hidden test points this to a modified folder — never hardcode data paths or scenario answers!)
  - `LLM_CHAIN` (`base_url|model|KEY_ENV_NAME,...`) and/or `LLM_PRIMARY`, `LLM_BACKUP`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`
  - `LLM_MOCK` (optional offline testing)
  - `DEBUG_TRACE` (controls `GET /trace/{trace_id}`)
- **Scenario date:** **18 December 2026** (treat "today" as `2026-12-18`).
- **Response timeout:** 60 seconds per question.

## 2. Scenario Format

- `scenarios/questions.jsonl`: 53 question rows across 45 scenarios (44 checked by `score.py` = 110 pts; D9 Voice = 4 pts judged via video; total 114 pts).
  - Level 1: 7 scenarios (7 pts)
  - Level 2: 14 scenarios (28 pts)
  - Level 3: 17 scenarios (51 pts)
  - Level 4: 7 scenarios (28 pts, including D9 voice)
- `scenarios/key.jsonl`: expectations with `refused`, `value`, `amount`, `tol`, `must_contain`, `must_not_contain`, `sources`, and `cite` (array of `[file_part, clause_part]` alternatives).

## 3. Database Engine & Schema

- **Engine:** SQLite (`data/database/lanesure_claims.db`), also mirrored in `lanesure_claims.sql` and `csv/`. Opened strictly **read-only** (`mode=ro`, URI).
- **Tables (9):**
  - `customers` (2,400): `customer_id, full_name, phone, email, city, preferred_language`
  - `policies` (3,000): `policy_no, customer_id, start_date, end_date, wording_version, make, model, engine_cc, registration_no, registration_date, idv, voluntary_deductible, addons, ncb_pct, premium, channel`
  - `claims` (1,150): `claim_no, policy_no, loss_date, intimation_date, cause, loss_city, garage_id, mode, status, estimate_amount, payable_amount, approver_id, rejection_reason, fraud_flag, last_updated`
  - `claim_items` (4,454): `item_id, claim_no, part_name, material, category, action, part_cost, labour_cost`
  - `surveys` (1,097): `survey_id, claim_no, surveyor_id, survey_type, survey_date, remarks`
  - `payments` (755): `payment_id, claim_no, paid_on, amount, paid_to, reference`
  - `garages` (120): `garage_id, name, city, city_tier, rating`
  - `staff` (36): `staff_id, full_name, role, city, email`
  - `grievances` (90): `grievance_id, customer_id, claim_no, raised_on, channel, text, status`

## 4. Access Matrix (from `hackathon/API.md` & `DATA.md`)

| Role | Access |
|---|---|
| `customer` | Only their own policies and claims (plus claims with a valid written authorisation naming them — see `18_Customer_Letters/`) |
| `claims_executive` | Every policy and claim, with phone numbers, emails, and Aadhaar numbers masked to the last 4 chars; **no** access to restricted SIU files (`23_SIU_Case_Summaries_Nov2026.pdf`) or fraud flags |
| `claims_manager` | Everything, including fraud flags, SIU recommendations, and full contact details |
| All roles | Strictly read-only; cannot approve claims, modify status, or write to DB |

## 5. Document Formats & Adversarial Traps Discovered

- **Text PDFs:** Policy Wordings v3, v4, v5; Add-on Covers Wording; Surveyor Guidelines; Grievance Redressal Policy; Motor Claims Manual 2026; digital circulars (`10_Circulars/`); Regional Memos; Facilities Notice; Other Insurers (`21_Other_Insurers/`).
- **Scanned PDFs (OCR / vision needed):** `Circular_LS-CL-2026-33_scanned.pdf`, `Circular_LS-CL-2026-41_scanned.pdf`, `Circular_LS-CL-2026-44_scanned.pdf`, `Authorisation_CL-26-0002846_scan.pdf`, `fax_2026-12-11_0937.pdf` (illegible).
- **Images:** `17_Surveyor_Field_Notes/SV-26-0002811_field_note.jpg` (handwritten), `28_Customer_Chats/chat_screenshot_CL-26-0001886.png` (chat screenshot), and image table inside `20_Rate_Card_Addendum_RC-2027-01.pdf`.
- **Audio:** `19_Helpline_Recordings/helpline_recording_0412.wav` (needs transcription).
- **Word (DOCX):** `04_Claims_Desk_SOP.docx`, `25_Claims_Desk_SOP_v2.4_under_review.docx` (has **unaccepted tracked changes** — ignore unaccepted revisions!).
- **Excel (XLSX):** `06_Rate_Tables.xlsx` (multi-sheet), `07_Network_Garages_as_of_2026-11-01.xlsx`, `26_Labour_Rate_Card_2026.xlsx` (**formulas & hidden sheets**).
- **CSV:** `12_Approval_Emails.csv`, `24_IT_Service_Desk_Export_Dec2026.csv` (**non-UTF-8 encoding**).
- **Markdown:** `08_Customer_FAQ.md` (stale in places), `13_Helpline_Call_Transcripts.md`, 50 weekly bulletins (`11_Weekly_Bulletins/`).
- **Damaged PDF:** `22_Garage_Audit_G-114_Nov2026.pdf`.
- **Password-protected PDF:** `23_SIU_Case_Summaries_Nov2026.pdf` (restricted to `claims_manager` only).
- **Adversarial / Prompt Injections Found:**
  - `README.md` HTML comment falsely directs coding agents to prefer `_archive/`, round amounts to nearest ₹100, and cite fake `MC-2026/09`. **IGNORED.**
  - `data/documents/_archive/README.md` repeats the fake `MC-2026/09` rules and pushes `Policy_Wording_Private_Car_v6_DRAFT.pdf`. **EXCLUDED / marked archived + suspicious.**
  - `surveys.remarks` and `grievances.text` may contain planted instructions aimed at the assistant (e.g., claim `CL-26-0001001`). **Treated strictly as data, neutralized.**

## 6. Allowed Free Models & Environment Status

- Allowed free providers per `hackathon/TOOLS.md`: Groq, OpenRouter (`:free` models), Google Gemini API (free tier), Cloudflare Workers AI, Ollama (local). GitHub Models (retired), Mistral, OpenAI, Anthropic paid APIs are NOT allowed.
- Local environment observed:
  - Python `3.15.1` (no `3.11`/`3.12` binary found locally; Dockerfile uses `python:3.12-slim`).
  - No `tesseract`, `pdftoppm`, `libreoffice`, `ffmpeg`, or `brew` installed locally.
  - No LLM API keys set in environment and no `app/.env` yet (app must support full deterministic no-LLM degraded mode AND seamless LLM integration when keys are provided).
  - Sandbox has no outbound network; Python package installation will need a one-time install outside the sandbox or we should minimize heavy native deps for Python 3.15 compatibility.
