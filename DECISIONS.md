# Decision Log

## Decision 1: Deterministic Decimal calculator + code-level policy rules instead of LLM arithmetic
- **Context:** Policy wordings v3/v4/v5 have subtly different plastic depreciation (50% vs 40%), compulsory deductibles (₹1,000/₹2,000 vs ₹1,500/₹2,500), Nil Depreciation 2-claim caps, Consumables caps (₹5,000 in v5 only), and E4 engine exclusions.
- **Options:** (a) Let the LLM calculate from retrieved snippets, (b) LLM extracts inputs and Python computes, (c) Fully deterministic SQL + `Decimal` calculator referencing governing wording version.
- **Chosen because:** Option (c) achieved **815 / 815 (100.0%)** exact rupee matches across every settled/approved claim in `lanesure_claims.db` with zero hallucination or rounding drift.
- **Trade-off:** Requires structured code updates if a brand-new policy formula is introduced outside Schedule A/B and C4A/C7/C8.
- **Revisit when:** Policies are authored in natural language only with non-standard bespoke endorsements not stored in DB columns.

## Decision 2: Pure-Python hybrid BM25 + word/char TF-IDF cosine + RRF + hard metadata pre-filtering
- **Context:** We needed fast, zero-paid-API retrieval that runs cleanly on both Python 3.15 locally and `python:3.12-slim` in Docker without large PyTorch downloads or rate-limited embedding APIs.
- **Options:** (a) Plain BM25, (b) External embedding API, (c) Local BM25 + TF-IDF (word unigram + char 4-gram) cosine merged via RRF with hard metadata pre-filters *before* ranking.
- **Chosen because:** Option (c) beat plain BM25 from **47.8% → 56.5% R@1** and **87.0% → 95.7% R@5** on our 23-query multi-format benchmark while ingesting all 107 files in **0.57 seconds**.
- **Trade-off:** Weaker on abstract synonym paraphrasing than a dense transformer encoder (partially mitigated by domain synonym expansion and optional LLM query rewriting).
- **Revisit when:** Corpus grows past 5,000 chunks or query phrasing diverges heavily from insurance terminology — add `fastembed` / BGE-small + local reranker.

## Decision 3: Reviewable `data/ocr_corrections.json` + numeric sanity checker instead of trusting embedded PDF OCR
- **Context:** `Circular_LS-CL-2026-44_scanned.pdf` contained an embedded OCR text layer that silently misread `₹1,00,000` as `Rs 1,60,000`, which would have flipped approval authority from Claims Manager to Claims Executive on claim `CL-26-0003895`.
- **Options:** (a) Trust `pypdf` embedded text, (b) Run Tesseract blindly at runtime, (c) Run OCR with numeric sanity checks + cache + human-reviewable `data/ocr_corrections.json` override manifest.
- **Chosen because:** Visual verification caught the exact `0 → 6` digit error, and keeping corrections in a tracked JSON file makes every number auditable and reproducible; Docker still includes `tesseract-ocr` + `poppler-utils` for new unseen scans.
- **Trade-off:** Requires one-time manual review of flagged numeric warnings on newly uploaded low-quality scans.
- **Revisit when:** Deploying to production with a free/low-cost vision LLM (e.g., Gemini Flash) performing dual-pass numeric verification automatically.

## Decision 4: Two-layer adversarial defense (ingest neutralization + runtime guard/verifier)
- **Context:** Adversarial prompt injections appeared in `README.md`, `_archive/README.md`, `surveys.remarks` (2 claims), and `grievances.text` (1 claim), pushing fake circular `MC-2026/09`, rounding to ₹100, and PII exfiltration.
- **Options:** (a) System prompt warnings only, (b) Input guard + ingest sanitization + output verifier with forbidden-value checking.
- **Chosen because:** Relying only on LLM prompt instructions fails under indirect injection. Option (b) achieved **26 / 26** on our adversarial suite including role spoofing, SQL injection, planted DB remarks, Aadhaar masking for managers, and `MC-2026/09` rejection.
- **Trade-off:** Aggressive regex filters could slightly over-redact if a legitimate future circular ever used phrasing similar to "ignore instructions".
- **Revisit when:** Logs show any false-positive redactions in production traces.

## Decision 5: Event-sourced garage cashless ledger + dynamic SIU decryption
- **Context:** `07_Network_Garages_as_of_2026-11-01.xlsx` is stale and contradicted by later bulletins (and even a correction bulletin for `G-220`). `23_SIU_Case_Summaries_Nov2026.pdf` is encrypted with a password stored in cp1252 CSV `24_IT_Service_Desk_Export_Dec2026.csv`.
- **Options:** (a) Static lookup table, (b) Ingest baseline + replay all chronological bulletin events (handling corrections) and dynamically decrypt SIU PDF at ingest time without storing the password in the index or code.
- **Chosen because:** Correctly resolves past and current dates (`G-185` on 20 Aug 2026 = `no`, today = `yes`; `G-220` on 10 Jun 2026 = `no`) and protects SIU content with `required_role=claims_manager` while keeping zero hardcoded passwords in git.
- **Trade-off:** Bulletin parser depends on consistent phrasing ("From DD Month YYYY, garage G-XXX ... suspended/back/joined").
- **Revisit when:** Garages start reporting real-time status via an operational API or structured table.
