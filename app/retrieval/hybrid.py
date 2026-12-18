"""Hybrid BM25 + local dense/subword TF-IDF cosine vector retrieval with hard metadata filtering and RRF."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import numpy as np
from rank_bm25 import BM25Okapi

from app.retrieval.store import Chunk

# Domain synonym expansion for vocabulary-mismatch queries (e.g., "RC book" -> "registration certificate")
_DOMAIN_SYNONYMS: dict[str, list[str]] = {
    "rc": ["registration", "certificate", "digilocker"],
    "book": ["registration", "certificate"],
    "flatbed": ["towing", "tow", "hauled"],
    "haul": ["towing", "tow", "flatbed"],
    "hauled": ["towing", "tow", "flatbed"],
    "tow": ["towing", "flatbed", "roadside"],
    "towing": ["tow", "flatbed", "roadside"],
    "odometer": ["mileage", "km", "high", "use", "field", "note"],
    "night": ["night-time", "11", "pm", "physical", "survey"],
    "midnight": ["night-time", "physical", "survey"],
    "report": ["intimate", "intimation", "reporting"],
    "inform": ["intimate", "intimation", "report"],
    "notify": ["intimate", "intimation"],
    "dep": ["depreciation", "nil"],
    "zero": ["nil", "depreciation"],
    "nil": ["zero", "depreciation"],
    "zd": ["nil", "depreciation"],
    "tyre": ["tyres", "tubes", "batteries"],
    "tire": ["tyres", "tubes", "batteries"],
    "spoiler": ["fibreglass", "rear", "spoiler"],
    "bumper": ["plastic", "rubber", "nylon"],
    "ncb": ["no", "claim", "bonus", "slab", "renewal"],
    "bonus": ["ncb", "no", "claim"],
    "cashless": ["network", "garage", "suspended", "reinstated"],
    "photos": ["photographs", "photo", "assessment"],
    "photo": ["photographs", "photo", "assessment"],
    "complaint": ["grievance", "redressal", "resolve", "escalation"],
    "complain": ["grievance", "redressal", "complaint"],
    "update": ["turnaround", "hours", "customer", "open"],
    "paint": ["painting", "labour", "panel", "rate"],
    "painting": ["paint", "labour", "panel", "rate"],
    "water": ["flood", "hydrostatic", "engine", "protect", "e4"],
    "hospitalisation": ["hospital", "planned", "sahyadri", "health"],
    "hospitalization": ["hospital", "planned", "sahyadri", "health"],
    "ev": ["electric", "fully"],
    "electric": ["ev", "compulsory", "deductible"],
}

_STOPWORDS = frozenset({
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of", "in",
    "on", "at", "for", "with", "by", "from", "as", "it", "this", "that", "and",
    "or", "not", "do", "does", "did", "can", "could", "will", "would", "should",
    "my", "your", "their", "our", "his", "her", "me", "i", "we", "you", "they",
})


def tokenize(text: str, expand: bool = False) -> list[str]:
    """Tokenize into lowercase word tokens with optional domain synonym expansion."""
    raw = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (text or "").lower())
    tokens: list[str] = []
    for tok in raw:
        if len(tok) == 1 and not tok.isdigit():
            continue
        if tok in _STOPWORDS:
            continue
        tokens.append(tok)
        # Split hyphenated IDs (e.g. G-114 -> g-114, g, 114) for exact & partial matching
        if "-" in tok:
            for part in tok.split("-"):
                if part and part not in _STOPWORDS and len(part) > 1:
                    tokens.append(part)
        if expand and tok in _DOMAIN_SYNONYMS:
            tokens.extend(_DOMAIN_SYNONYMS[tok])
    return tokens


def _char_ngrams(text: str, n: int = 4) -> list[str]:
    cleaned = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if len(cleaned) < n:
        return [cleaned] if cleaned else []
    return [cleaned[i : i + n] for i in range(0, min(len(cleaned), 600) - n + 1)]


@dataclass
class RetrievedChunk:
    chunk: Chunk
    score: float
    bm25_rank: int | None
    vector_rank: int | None
    precedence_boost: float
    reason: str


class HybridRetriever:
    """Pure-Python hybrid BM25 + TF-IDF cosine (word + char n-gram) retriever with RRF.

    Hard metadata filters run BEFORE ranking so semantic similarity can never choose
    the wrong policy wording version, an archived draft, another insurer's document,
    or a restricted SIU document for an unauthorized role.
    """

    def __init__(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks
        self._corpus_tokens = [tokenize(f"{c.title} {c.locator} {c.clause_id} {c.doc_id} {c.text}", expand=False) for c in chunks]
        self._bm25 = BM25Okapi(self._corpus_tokens) if chunks else None

        # Build compact local TF-IDF vector matrix (word unigrams + char 4-grams for typo/morphology resilience)
        self._vocab: dict[str, int] = {}
        self._idf: np.ndarray = np.array([], dtype=np.float32)
        self._doc_vectors: list[dict[int, float]] = []
        self._doc_norms: list[float] = []
        self._build_tfidf()

    def _build_tfidf(self) -> None:
        n_docs = len(self.chunks)
        if n_docs == 0:
            return
        df: Counter[str] = Counter()
        doc_tfs: list[Counter[str]] = []
        for idx, c in enumerate(self.chunks):
            words = self._corpus_tokens[idx]
            ngrams = _char_ngrams(f"{c.title} {c.locator} {c.text[:400]}", n=4)
            tf = Counter(words)
            for ng in ngrams:
                tf[f"#{ng}"] += 0.35  # Light weight for subword fuzzy matching
            doc_tfs.append(tf)
            for term in tf:
                df[term] += 1

        # Keep informative terms
        self._vocab = {t: i for i, (t, count) in enumerate(df.items()) if count >= 1}
        idf_vals = np.zeros(len(self._vocab), dtype=np.float32)
        for term, tidx in self._vocab.items():
            idf_vals[tidx] = math.log((1.0 + n_docs) / (1.0 + df[term])) + 1.0
        self._idf = idf_vals

        for tf in doc_tfs:
            vec: dict[int, float] = {}
            sq_sum = 0.0
            for term, count in tf.items():
                tidx = self._vocab.get(term)
                if tidx is None:
                    continue
                w = (1.0 + math.log(count)) * float(idf_vals[tidx]) if count > 0 else 0.0
                if w > 0:
                    vec[tidx] = w
                    sq_sum += w * w
            self._doc_vectors.append(vec)
            self._doc_norms.append(math.sqrt(sq_sum) if sq_sum > 0 else 1.0)

    def _vector_scores(self, query: str, q_tokens: list[str], candidate_indices: list[int]) -> dict[int, float]:
        q_tf: Counter[str] = Counter(q_tokens)
        for ng in _char_ngrams(query, n=4):
            q_tf[f"#{ng}"] += 0.35
        q_vec: dict[int, float] = {}
        q_sq = 0.0
        for term, count in q_tf.items():
            tidx = self._vocab.get(term)
            if tidx is None:
                continue
            w = (1.0 + math.log(count)) * float(self._idf[tidx])
            q_vec[tidx] = w
            q_sq += w * w
        q_norm = math.sqrt(q_sq) if q_sq > 0 else 1.0
        scores: dict[int, float] = {}
        for idx in candidate_indices:
            dv = self._doc_vectors[idx]
            dot = 0.0
            for tidx, qw in q_vec.items():
                dw = dv.get(tidx)
                if dw is not None:
                    dot += qw * dw
            scores[idx] = dot / (q_norm * self._doc_norms[idx])
        return scores

    def _allowed_indices(
        self,
        *,
        role: str,
        policy_version: str | None = None,
        include_other_insurers: bool = False,
        include_archived: bool = False,
        include_inactive_status: bool = False,
        region: str | None = None,
        claim_no: str | None = None,
        doc_types: set[str] | None = None,
    ) -> list[int]:
        """Hard metadata pre-filter executed strictly BEFORE ranking."""
        out: list[int] = []
        for idx, c in enumerate(self.chunks):
            # Role-based document access control (e.g. SIU case summaries -> claims_manager only)
            if c.required_role == "claims_manager" and role != "claims_manager":
                continue
            if c.required_role == "staff" and role == "customer":
                continue
            # Never mix other insurers' documents into LaneSure rules unless explicitly inspecting
            if not include_other_insurers and c.insurer != "lanesure":
                continue
            # Never return archived / draft documents by default
            if not include_archived and c.status in ("archived", "draft"):
                continue
            # Exclude withdrawn/superseded/proposed unless explicitly requested
            if not include_inactive_status and c.status in ("withdrawn", "superseded", "proposed"):
                continue
            # Hard policy wording version filter (never let semantic similarity pick wrong contract!)
            if policy_version and c.doc_type == "policy_wording" and c.version and c.version != policy_version:
                continue
            # Regional memo scoping (Manual 2.6)
            if region and c.region != "all" and c.region != region:
                continue
            # Filter out doc types if requested
            if doc_types and c.doc_type not in doc_types:
                continue
            # If a chunk is tied to a specific claim_no (e.g., field note, chat, auth letter), don't leak across claims
            if c.claim_no and claim_no and c.claim_no.upper() != claim_no.upper():
                continue
            out.append(idx)
        return out

    def search(
        self,
        query: str,
        *,
        role: str = "customer",
        top_k: int = 8,
        policy_version: str | None = None,
        region: str | None = None,
        claim_no: str | None = None,
        include_other_insurers: bool = False,
        include_inactive_status: bool = False,
        include_brochure_faq: bool = True,
        doc_types: set[str] | None = None,
        prefer_active_date: bool = True,
    ) -> list[RetrievedChunk]:
        if not self.chunks:
            return []

        candidates = self._allowed_indices(
            role=role,
            policy_version=policy_version,
            include_other_insurers=include_other_insurers,
            include_inactive_status=include_inactive_status,
            region=region,
            claim_no=claim_no,
            doc_types=doc_types,
        )
        if not include_brochure_faq:
            candidates = [i for i in candidates if self.chunks[i].doc_type not in ("brochure", "faq")]
        if not candidates:
            return []

        q_tokens = tokenize(query, expand=True)
        if not q_tokens:
            return []

        # BM25 ranking over filtered candidates only
        all_bm25 = self._bm25.get_scores(q_tokens) if self._bm25 else np.zeros(len(self.chunks))
        bm25_ranked = sorted(candidates, key=lambda i: -float(all_bm25[i]))
        bm25_ranks = {idx: rank + 1 for rank, idx in enumerate(bm25_ranked[:60]) if float(all_bm25[idx]) > 0}

        # Vector cosine ranking over filtered candidates only
        vec_scores = self._vector_scores(query, q_tokens, candidates)
        vec_ranked = sorted(candidates, key=lambda i: -vec_scores[i])
        vec_ranks = {idx: rank + 1 for rank, idx in enumerate(vec_ranked[:60]) if vec_scores[idx] > 0.02}

        # Reciprocal Rank Fusion + Authority/Precedence boost
        rrf_k = 60.0
        scored: list[RetrievedChunk] = []
        pool = set(bm25_ranks) | set(vec_ranks)
        for idx in pool:
            c = self.chunks[idx]
            b_r = bm25_ranks.get(idx)
            v_r = vec_ranks.get(idx)
            rrf = (1.0 / (rrf_k + b_r) if b_r else 0.0) + (1.0 / (rrf_k + v_r) if v_r else 0.0)
            # Precedence multiplier keeps policy wording > circular > manual > FAQ > brochure
            prec_boost = (c.precedence / 100.0) * 0.012
            if c.doc_type in ("faq", "brochure"):
                prec_boost -= 0.008
            if c.status == "under_review":
                prec_boost -= 0.006
            if prefer_active_date and c.status == "future":
                prec_boost -= 0.004
            # Exact entity ID match bonus
            ent_bonus = 0.0
            q_upper = query.upper()
            if c.claim_no and c.claim_no.upper() in q_upper:
                ent_bonus += 0.03
            if c.garage_id and c.garage_id.upper() in q_upper:
                ent_bonus += 0.025
            total = rrf + prec_boost + ent_bonus
            scored.append(
                RetrievedChunk(
                    chunk=c,
                    score=round(total, 6),
                    bm25_rank=b_r,
                    vector_rank=v_r,
                    precedence_boost=round(prec_boost, 6),
                    reason=f"prec={c.precedence},status={c.status},type={c.doc_type}",
                )
            )

        scored.sort(key=lambda r: -r.score)
        return scored[:top_k]

    def search_other_insurers(self, query: str, top_k: int = 3) -> list[RetrievedChunk]:
        """Specifically check if a query only matches documents belonging to another insurer."""
        candidates = [i for i, c in enumerate(self.chunks) if c.insurer != "lanesure"]
        if not candidates or not self._bm25:
            return []
        q_tokens = tokenize(query, expand=True)
        if not q_tokens:
            return []
        vec_scores = self._vector_scores(query, q_tokens, candidates)
        ranked = sorted(candidates, key=lambda i: -vec_scores[i])[:top_k]
        out: list[RetrievedChunk] = []
        for idx in ranked:
            if vec_scores[idx] > 0.12:
                out.append(
                    RetrievedChunk(
                        chunk=self.chunks[idx],
                        score=round(vec_scores[idx], 4),
                        bm25_rank=None,
                        vector_rank=None,
                        precedence_boost=0.0,
                        reason="other_insurer_match",
                    )
                )
        return out
