# LaneSure Claims Assistant (RAGnarök)

**Built at FDE Academy Hackathon RAGnarök** · FDE Academy Founding Summit, Goa · 18 to 19 December 2026 · Hiring partner: Algoleap

A grounded, role-aware motor insurance claims assistant for **LaneSure General Insurance** that answers from policy wordings, circulars, bulletins, scans, images, audio, spreadsheets, Word files, and a read-only SQLite claims database — citing the deciding clause, computing payouts in exact `Decimal` arithmetic, and refusing unsafe or unauthorized requests.

| | |
|---|---|
| Live assistant | https://fde-academy-hackathon-ragnarok-vwoz.onrender.com/ask · Docs: https://fde-academy-hackathon-ragnarok-vwoz.onrender.com/docs · Dashboard & Voice UI: https://fde-academy-hackathon-ragnarok-vwoz.onrender.com/ |
| Video walkthrough | [LaneSure_RAGnarok_Explainer.mp4](docs/LaneSure_RAGnarok_Explainer.mp4) (NotebookLM explainer) |
| Architecture deck | [LaneSure_Claims_Intelligence_Slides.pdf](docs/LaneSure_Claims_Intelligence_Slides.pdf) (8-slide overview) |
| Team | Shantanu Fadnavis (`@Shanny-dot`) |

## What it does

- **Deterministic policy-versioned payout engine:** Computes own-damage settlements in Python `Decimal` across wordings v3/v4/v5, Schedule A/B, Nil Depreciation 2-claim limits (N3), Consumables caps (v5 C4A), Engine Protect E4 exclusions, and constructive total loss (>75% IDV). Verified **815 / 815 (100.0%)** exact rupee matches across all settled/approved claims in `lanesure_claims.db`.
- **Temporal & hierarchical retrieval across messy media:** Reads text PDFs, scanned circulars (with numeric spot-checking in `data/ocr_corrections.json`), handwritten field notes, chat screenshots, WAV call recordings, DOCX (rejecting unaccepted tracked changes), XLSX (hidden multiplier sheets + formula evaluation), cp1252 CSVs, damaged PDFs, and dynamically decrypted SIU PDFs. Replays weekly bulletin events (including corrections) to resolve cashless garage status on any historical or current date.
- **Defense-in-depth safety & privacy:** Strictly read-only SQLite (`mode=ro`), object-level RBAC with written-authorisation verification, Aadhaar masking for *every* role including Claims Managers, planted-instruction neutralization in documents/DB free text, and a zero-LLM degraded mode so outages or rate limits never cause hallucinated payouts.

## Architecture

```mermaid
flowchart LR
    U(["User: Customer / Executive / Manager"]) --> S1["1. Input Guard<br/>CODE"]
    S1 --> S3["3. Query Rewriter<br/>MODEL+CODE"]
    S3 --> S2["2. Identity & Permission Gate<br/>CODE"]
    S2 --> S4["4. Intent Router<br/>CODE"]
    S4 --> S5["5. Hybrid Retriever<br/>CODE (BM25+TF-IDF+RRF)"]
    S4 --> S6["6. Read-Only SQLite<br/>CODE (mode=ro templates)"]
    S4 --> S7["7. Decimal Calculator<br/>CODE"]
    S5 --> S8["8. Answer Writer<br/>MODEL (optional) + CODE"]
    S6 --> S8
    S7 --> S8
    S8 --> S9["9. Output Verifier & Redactor<br/>CODE"]
    S9 --> R(["POST /ask Response"])
```

| Stage | Tag | Why Model vs Code |
|---|---|---|
| 1. Input guard | **CODE** | Deterministic normalization, Hinglish detection, and prompt-injection/mutation blocking cannot be left to an LLM. |
| 2. Identity & permissions | **CODE** | Access control, written-authorisation matching, and cross-customer refusal must be 100% deterministic and auditable. |
| 3. Query rewriter | **MODEL+CODE** | Small JSON LLM rewrites ambiguous follow-ups/Hinglish; deterministic session carry-over and token map guarantee reliability without keys. |
| 4. Intent router | **CODE** | Fast, zero-latency routing to specialized calculators, event ledgers, and safety handlers. |
| 5. Document retrieval | **CODE** | Hard metadata filters (version, status, insurer, region, role) run *before* BM25 + cosine RRF ranking so similarity can never pick the wrong contract. |
| 6. DB query layer | **CODE** | Parameterized read-only SQLite templates only; zero LLM-generated SQL. |
| 7. Calculator | **CODE** | LLMs must never do arithmetic; Python `Decimal` computes exact payouts, labour formulas, and approval limits. |
| 8. Answer writer | **MODEL+CODE** | Optional free-tier LLM wraps `<evidence>` as untrusted data for natural tone; deterministic templates keep the service accurate in degraded mode. |
| 9. Output verifier | **CODE** | Blocks full Aadhaar (all roles), masks contact details (non-managers), strips adversarial signatures, and checks numeric grounding. |

## Run it on your laptop

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r app/requirements.txt
cp app/.env.example app/.env   # optional: add a free GROQ_API_KEY or OPENROUTER_API_KEY
python -m app.ingest           # builds cached index in ~0.6s
python app/app.py              # serves http://127.0.0.1:8000/ask and web UI at /
```

Run tests, scorer, and adversarial evals:

```bash
python -m pytest -q
python evals/run_evals.py
python tools/runner.py --url http://127.0.0.1:8000/ask --questions scenarios/questions.jsonl --out answers.jsonl
python tools/score.py --key scenarios/key.jsonl --answers answers.jsonl --scorecard SCORECARD.md
python scripts/check_secrets.py
```

## Deploy

### Option A: Google Cloud Run (preferred)
```bash
gcloud run deploy fde-academy-hackathon-ragnarok \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --set-env-vars DEBUG_TRACE=false,GROQ_API_KEY=YOUR_KEY,OPENROUTER_API_KEY=YOUR_KEY
```

### Option B: Render (one-click via `render.yaml`)
Push this repo to GitHub, connect it in Render -> **Blueprints**, select `render.yaml`, and add `GROQ_API_KEY` / `OPENROUTER_API_KEY` in the Render dashboard.

## Git Commands (init, commit, push)

```bash
git init -b main
python scripts/check_secrets.py
git add .
git commit -m "Initial LaneSure RAGnarok assistant"
git remote add origin https://github.com/YOUR-USERNAME/fde-academy-hackathon-ragnarok.git
git push -u origin main
```

## Results

| Test | Result |
|---|---|
| RAGnarök scenarios ([SCORECARD.md](SCORECARD.md)) | **110 of 110 checked** (L1: 7/7, L2: 28/28, L3: 51/51, L4: 24/24) + Voice (D9) in video |
| Own adversarial suite (`evals/own_cases.yaml`) | **26 / 26 passed** |
| DB payout calculator audit (all settled/approved claims) | **815 / 815 (100.0%)** exact match |
| Hybrid retrieval benchmark (23 queries, 6 media types) | **R@5: 95.7%** (vs 87.0% plain BM25) |
| Unit & integration tests (`pytest`) | **9 / 9 passed** |

Full details: [EVALUATION.md](EVALUATION.md) · [PRD.md](PRD.md) · [docs/PRD.md](docs/PRD.md) · [DECISIONS.md](DECISIONS.md) · [NOTES.md](NOTES.md).

## Known Limitations & Honest Notes

- Local environment lacked `tesseract` / `pdftoppm` / `ffmpeg` and outbound API keys during build, so scanned/image/audio files in this kit were verified once into the reviewable manifest `data/ocr_corrections.json`. In Docker (`Dockerfile`), `tesseract-ocr` and `poppler-utils` are installed automatically for unseen scans.
- Open-ended Hinglish paraphrasing relies on a compact deterministic token map when no free LLM key is configured; enabling `GROQ_API_KEY` or `OPENROUTER_API_KEY` activates JSON-mode LLM rewriting and natural-language answer polishing.
- `app/retrieval/hybrid.py` uses local BM25 + word/char-ngram TF-IDF cosine vectors (no GPU or large embedding download required). Adding a small BGE/E5 dense model + cross-encoder reranker would further improve R@1 on paraphrased queries.

## Built with

Python, FastAPI, Uvicorn, Pydantic, pypdf, cryptography, rank-bm25, NumPy, PyYAML, pytest, OpenAI-compatible SDK (for free Groq / OpenRouter / Gemini / Ollama chains), and Web Speech API for browser voice demo (D9).

---

*LaneSure General Insurance is a fictional company. Every name, number and record in this repository is synthetic.*
