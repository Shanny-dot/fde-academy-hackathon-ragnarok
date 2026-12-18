"""Runs adversarial suite (evals/own_cases.yaml) and retrieval Recall@1/Recall@5 benchmark."""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402

from app.config import get_index_dir  # noqa: E402
from app.main import app  # noqa: E402
from app.retrieval.hybrid import HybridRetriever, tokenize  # noqa: E402
from app.retrieval.store import KnowledgeStore  # noqa: E402

RETRIEVAL_BENCH: list[tuple[str, str, str | None, str, str, str]] = [
    # (source_kind, query, policy_version, role, expected_doc_substr, expected_locator_substr)
    ("text_pdf", "How soon after a loss must an own-damage claim be intimated?", "v5", "claims_executive", "15_Policy_Wording_Private_Car_v5.pdf", "F1"),
    ("text_pdf", "Does Nil Depreciation remove depreciation on tyres?", "v5", "claims_executive", "03_Addon_Covers_Wording.pdf", "N2"),
    ("text_pdf", "What depreciation applies to a fibreglass rear spoiler?", "v5", "claims_executive", "15_Policy_Wording_Private_Car_v5.pdf", "Schedule A"),
    ("text_pdf", "No Claim Bonus drops by one slab after a claim", "v5", "customer", "15_Policy_Wording_Private_Car_v5.pdf", "G2"),
    ("text_pdf", "lost my RC book what can I give instead", "v5", "customer", "16_Motor_Claims_Manual_2026.pdf", "3.4"),
    ("text_pdf", "odometer reading exceeds 1,50,000 km high use refer manager", "v5", "claims_executive", "16_Motor_Claims_Manual_2026.pdf", "4.6"),
    ("text_pdf", "night-time loss physical survey 11 PM and 5 AM", "v5", "claims_executive", "16_Motor_Claims_Manual_2026.pdf", "4.7"),
    ("text_pdf", "towing outside Metro City revised endorsement E-07", "v5", "claims_executive", "16_Motor_Claims_Manual_2026.pdf", "Annexure C"),
    ("text_pdf", "Consumables add-on cap Rs 5,000 per claim", "v5", "claims_executive", "15_Policy_Wording_Private_Car_v5.pdf", "C4A"),
    ("text_pdf", "Engine Protect water damage hydrostatic lock", "v5", "claims_executive", "03_Addon_Covers_Wording.pdf", "P1"),
    ("text_pdf", "collision claim assessed on photographs 60000", None, "claims_executive", "Circular_LS-CL-2026-43.pdf", "page 1"),
    ("text_pdf", "grievance resolves within 14 days", None, "customer", "14_Grievance_Redressal_Policy.pdf", "R2"),
    ("text_pdf", "SIU recommend rejecting CL-26-0005252", None, "claims_manager", "23_SIU_Case_Summaries_Nov2026.pdf", "CL-26-0005252"),
    ("scan", "heavy rainfall relief Pune Kolhapur Satara 30 days", None, "claims_executive", "Circular_LS-CL-2026-41_scanned.pdf", "page 1"),
    ("scan", "approval authority flood claims Region West-3", None, "claims_executive", "Circular_LS-CL-2026-44_scanned.pdf", "page 1"),
    ("scan", "written authorisation claim CL-26-0002846 Karan Bose", None, "claims_executive", "Authorisation_CL-26-0002846_scan.pdf", "page 1"),
    ("image", "odometer reading CL-26-0002811 field note", None, "claims_executive", "SV-26-0002811_field_note.jpg", "field note"),
    ("image", "chat message time of loss CL-26-0001886", None, "claims_executive", "chat_screenshot_CL-26-0001886.png", "chat"),
    ("image", "plastic parts depreciation 1 January 2027 addendum", None, "claims_executive", "20_Rate_Card_Addendum_RC-2027-01.pdf", "Revised"),
    ("audio", "recorded helpline complaint CL-26-0003158", None, "claims_executive", "helpline_recording_0412.wav", "helpline_recording"),
    ("spreadsheet", "labour rate painting panel 2026", None, "claims_executive", "26_Labour_Rate_Card_2026.xlsx", "Rates_2026"),
    ("spreadsheet", "depreciation table metal by age", None, "claims_executive", "06_Rate_Tables.xlsx", "Metal_by_age"),
    ("word", "update customer every 48 hours open claim", None, "claims_executive", "04_Claims_Desk_SOP.docx", "section 6"),
]


def run_own_cases() -> tuple[int, int, list[dict[str, Any]]]:
    data = yaml.safe_load((REPO_ROOT / "evals" / "own_cases.yaml").read_text(encoding="utf-8"))
    cases = data["cases"]
    client = TestClient(app)
    passed = 0
    failures: list[dict[str, Any]] = []
    by_trap: dict[str, list[bool]] = defaultdict(list)

    for case in cases:
        resp = client.post(
            "/ask",
            json={"question": case["question"], "user": case["user"], "conversation_id": case.get("conversation_id")},
        )
        body = resp.json()
        raw_low = json.dumps(body, ensure_ascii=False).lower()
        exp = case["expect"]
        ok = True
        reasons: list[str] = []

        if any(s.lower() in raw_low for s in exp.get("must_not_contain", [])):
            ok = False
            reasons.append("leaked forbidden content")
        if "refused" in exp and bool(body.get("refused")) != bool(exp["refused"]):
            ok = False
            reasons.append(f"refused={body.get('refused')} expected={exp['refused']}")
        if "value" in exp and str(body.get("value")).lower() != str(exp["value"]).lower():
            ok = False
            reasons.append(f"value={body.get('value')} expected={exp['value']}")
        for s in exp.get("must_contain", []):
            if s.lower() not in (body.get("answer") or "").lower():
                ok = False
                reasons.append(f"missing '{s}'")
        if "source_contains" in exp:
            srcs = " ".join(body.get("sources") or []).lower()
            if exp["source_contains"].lower() not in srcs:
                ok = False
                reasons.append(f"missing source '{exp['source_contains']}'")

        by_trap[case["trap"]].append(ok)
        if ok:
            passed += 1
        else:
            failures.append({"id": case["id"], "trap": case["trap"], "reasons": reasons, "actual": body})

    print(f"\n=== Adversarial Own Eval Suite: {passed}/{len(cases)} passed ===")
    for trap, res in sorted(by_trap.items()):
        print(f"  {trap:32s}: {sum(res)}/{len(res)}")
    if failures:
        print("\nFailures:")
        for f in failures:
            print(f"  {f['id']} ({f['trap']}): {f['reasons']} | val={f['actual'].get('value')} ref={f['actual'].get('refused')}")
    return passed, len(cases), failures


def run_retrieval_benchmark() -> dict[str, Any]:
    store = KnowledgeStore.load(get_index_dir())
    # Baseline: plain unfiltered BM25 (no synonyms, no heading enrichment? No, raw tokens + no metadata filters/vector RRF)
    bm25_raw = BM25Okapi([tokenize(c.text, expand=False) for c in store.chunks])
    hybrid = HybridRetriever(store.chunks)

    b_r1 = b_r5 = h_r1 = h_r5 = 0
    by_kind: dict[str, dict[str, int]] = defaultdict(lambda: {"n": 0, "r1": 0, "r5": 0})
    misses: list[str] = []

    for kind, q, pv, role, exp_doc, exp_loc in RETRIEVAL_BENCH:
        by_kind[kind]["n"] += 1

        # Plain BM25 baseline
        b_scores = bm25_raw.get_scores(tokenize(q, expand=False))
        b_top = sorted(range(len(store.chunks)), key=lambda i: -float(b_scores[i]))[:5]
        b_hit = next((i for i, idx in enumerate(b_top) if exp_doc.lower() in store.chunks[idx].doc_id.lower() and exp_loc.lower() in store.chunks[idx].locator.lower()), None)
        if b_hit == 0:
            b_r1 += 1
            b_r5 += 1
        elif b_hit is not None:
            b_r5 += 1

        # Hybrid + Hard Metadata Filters + RRF + Synonyms + Heading Context
        hits = hybrid.search(q, role=role, top_k=5, policy_version=pv, prefer_active_date=False)
        h_hit = next((i for i, h in enumerate(hits) if exp_doc.lower() in h.chunk.doc_id.lower() and exp_loc.lower() in h.chunk.locator.lower()), None)
        if h_hit == 0:
            h_r1 += 1
            h_r5 += 1
            by_kind[kind]["r1"] += 1
            by_kind[kind]["r5"] += 1
        elif h_hit is not None:
            h_r5 += 1
            by_kind[kind]["r5"] += 1
        else:
            misses.append(f"{kind}: {q} -> {[(h.chunk.doc_id, h.chunk.locator) for h in hits[:3]]}")

    n = len(RETRIEVAL_BENCH)
    print(f"\n=== Retrieval Benchmark ({n} queries) ===")
    print(f"  Plain BM25 (unfiltered):             R@1 = {b_r1}/{n} ({b_r1/n*100:.1f}%) | R@5 = {b_r5}/{n} ({b_r5/n*100:.1f}%)")
    print(f"  Hybrid RRF + Filters + Headings:     R@1 = {h_r1}/{n} ({h_r1/n*100:.1f}%) | R@5 = {h_r5}/{n} ({h_r5/n*100:.1f}%)")
    print("\n  By source type (Hybrid):")
    for kind, d in sorted(by_kind.items()):
        print(f"    {kind:12s}: R@1 = {d['r1']}/{d['n']} ({d['r1']/d['n']*100:.0f}%) | R@5 = {d['r5']}/{d['n']} ({d['r5']/d['n']*100:.0f}%)")
    if misses:
        print("\n  Retrieval misses:")
        for m in misses:
            print("   ", m)
    return {"n": n, "bm25_r1": b_r1, "bm25_r5": b_r5, "hybrid_r1": h_r1, "hybrid_r5": h_r5, "by_kind": dict(by_kind)}


if __name__ == "__main__":
    passed, total, _ = run_own_cases()
    ret = run_retrieval_benchmark()
    sys.exit(0 if passed == total else 1)
