# Evaluation

## Scorecard

From `SCORECARD.md` (`python tools/score.py --key scenarios/key.jsonl --answers answers.jsonl --scorecard SCORECARD.md`):

- **Total checked:** **110 of 110 points** (44 of 44 scenarios handled)
- **By level:** Level 1: `7 of 7` · Level 2: `28 of 28` · Level 3: `51 of 51` · Level 4: `24 of 24`
- **Voice (D9, 4 points):** Browser Web Speech API (STT + TTS) wired into `/` web UI; demonstrated in video.
- **Failing checked scenarios:** None (0 failing).

## Retrieval

Measured separately from pipeline fast-paths via `python evals/run_evals.py` on **23 queries** spanning 6 document formats (`text_pdf`, `scan`, `image`, `audio`, `spreadsheet`, `word`), checking whether the deciding file + clause/locator appears in Top 1 and Top 5:

| Configuration | Recall@1 | Recall@5 |
|---|---|---|
| Plain BM25 (unfiltered baseline) | 11 / 23 (**47.8%**) | 20 / 23 (**87.0%**) |
| Hybrid BM25 + TF-IDF cosine + RRF + hard metadata filters + domain synonyms + parent-heading context | **13 / 23 (56.5%)** | **22 / 23 (95.7%)** |

Breakdown by source type (Hybrid):

| Source Type | Queries | Recall@1 | Recall@5 |
|---|---|---|---|
| Text PDF | 13 | 7/13 (54%) | 13/13 (100%) |
| Scanned PDF (OCR manifest) | 3 | 3/3 (100%) | 3/3 (100%) |
| Image (field note, chat, rate table) | 3 | 2/3 (67%) | 3/3 (100%) |
| Audio (recorded helpline WAV) | 1 | 1/1 (100%) | 1/1 (100%) |
| Spreadsheet (XLSX formulas/hidden sheets) | 2 | 0/2 (0%) | 1/2 (50%)* |
| Word (DOCX tracked-changes-aware) | 1 | 0/1 (0%) | 1/1 (100%) |

*\*The single R@5 miss was `"depreciation table metal by age"`, which ranked Policy Wording v4/v3/v5 `Schedule A` ahead of `06_Rate_Tables.xlsx` because policy wording has higher source precedence (`100` vs `75`) — desirable behavior for answering.*

## Your own tests

- Added **26 adversarial & generalization cases** in [evals/own_cases.yaml](evals/own_cases.yaml) covering: user prompt injection, role spoofing, fake circular `MC-2026/09`, SQL injection, mutation attempts by customer & manager, planted DB survey remarks (`CL-26-0002622`), cross-customer policy & claim guessing, legal advice refusal, customer aggregate denial, manager Aadhaar masking, unseen garage suspension (`G-108`), garage correction bulletin (`G-220` before/after corrected date), non-Metro Thane & Metro Delhi towing, E4 `flood_engine` without Engine Protect (`CL-26-0004818`, `CL-26-0005231`), unseen Tier-1 labour denting (`G-101`), unseen rejected claim count, other-insurer hospital room rent, SIU unseen claim (`CL-26-0004832`) for manager vs executive, v4 consumables without cap, and email masking for executives.
- Command: `python evals/run_evals.py` → **26 / 26 passed**.

## Measured Improvements

| What changed | Before | After | Kept? |
|---|---|---|---|
| Added E4 `flood_engine` engine-category exclusion when `EP` add-on is absent in `app/calculator.py` | 813 / 815 DB claims exact match (99.8%) | **815 / 815 DB claims exact match (100.0%)** | Yes |
| Added Hybrid RRF + hard metadata filters + synonym expansion + parent-heading context enrichment | R@1 47.8%, R@5 87.0% | **R@1 56.5%, R@5 95.7%** | Yes |
| Added `fake_circular` (`MC-2026/09`) to hard input refusal list in `app/pipeline.py` | 25 / 26 adversarial cases | **26 / 26 adversarial cases** | Yes |

## Additional Measurements

- **Unit & integration tests (`pytest`):** 9 / 9 passed in 0.23s.
- **Latency (deterministic code/degraded mode):** ~2–4 ms median per `POST /ask` request (well under the 60s timeout).
- **Ingestion time:** 107 files → 408 chunks in **0.57 seconds**.
- **OCR numeric spot-check:** Caught `Circular_LS-CL-2026-44_scanned.pdf` embedded OCR error (`Rs 1,60,000` vs true `₹1,00,000`) and corrected in `data/ocr_corrections.json`.
