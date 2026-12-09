"""
Advanced RAG techniques. Every decision is LLM-driven — no keyword lists,
no file-type checks, no stopwords.

Perf note: the preprocessing calls (rewrite / hyde / decompose) run in
PARALLEL via a thread pool so they don't serialise. The reranker uses a
local cross-encoder model when available (fast, no LLM) and falls back
to LLM scoring.

Functions:
    rewrite(question)                  → multi-query fanout (LLM-generated paraphrases)
    decompose(question)                → sub-questions, or [] if already atomic
    hyde(question)                     → hypothetical answer (embed THIS, not question)
    rerank(question, chunks)           → re-score chunks by LLM relevance
    cache_lookup(question, user_id)    → semantic cache hit (None if miss)
    cache_save(question, answer, ...)  → persist to semantic cache

Each function is designed to fail-soft — on any error it falls back to a
passthrough so retrieval still happens with the original query.
"""
from __future__ import annotations
import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------
def _llm(role: str = None):
    """Grab the routing-tier LLM (fast + cheap) with a tiny output cap.
    All the advanced-rag LLM calls are classification / short-generation
    — none of them need the reasoning model."""
    from agents.llm_factory import get_llm_for_role
    from llm_models.models import LLMRole
    _, llm = get_llm_for_role(role or LLMRole.ROUTING)
    for attr in ("num_predict", "max_tokens", "max_output_tokens"):
        if hasattr(llm, attr):
            try: setattr(llm, attr, 300)
            except Exception: pass
    return llm


def _parse_json(text: str) -> Any:
    """Tolerant JSON extraction — LLM sometimes wraps in code fences."""
    import re
    m = re.search(r"\{.*\}|\[.*\]", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        try:
            cleaned = re.sub(r",(\s*[}\]])", r"\1", m.group(0))
            return json.loads(cleaned)
        except Exception:
            return None


# ---------------------------------------------------------------------
# Multi-query rewriting
# ---------------------------------------------------------------------
def rewrite(question: str, n: int = 3) -> List[str]:
    """LLM generates `n` alternative phrasings of the question. Returns
    the original plus the rewrites, deduplicated. Falls back to just
    [question] on any failure."""
    try:
        llm = _llm()
        prompt = (
            f"Generate {n} alternative phrasings of this question. "
            f"Each should ask the SAME thing but use different words — "
            f"synonyms, different sentence structure, different level of formality. "
            f"Do NOT add new intent, do NOT ask follow-up questions. "
            f"Return a JSON array of {n} strings and nothing else.\n\n"
            f"Question: {question}"
        )
        resp = llm.invoke(prompt)
        raw = resp.content if hasattr(resp, "content") else str(resp)
        alts = _parse_json(raw) or []
        if not isinstance(alts, list):
            alts = []
        # Normalise, dedupe, keep original first
        seen = {question.strip().lower()}
        out = [question]
        for a in alts:
            if isinstance(a, str) and a.strip() and a.strip().lower() not in seen:
                seen.add(a.strip().lower())
                out.append(a.strip())
        return out[: n + 1]
    except Exception as exc:
        logger.debug("rewrite failed: %s", exc)
        return [question]


# ---------------------------------------------------------------------
# Query decomposition
# ---------------------------------------------------------------------
def decompose(question: str) -> List[str]:
    """LLM decides whether the question is atomic (one answerable thing) or
    multi-part. Returns the list of sub-questions, or [] if atomic."""
    try:
        llm = _llm()
        prompt = (
            "If the question below asks for ONE thing, reply with [].\n"
            "If it asks for MULTIPLE independent things, reply with a JSON "
            "array of sub-questions that TOGETHER cover the original.\n"
            "Each sub-question must be self-contained — answerable alone "
            "without reading the others.\n"
            "Reply with ONLY the JSON array.\n\n"
            f"Question: {question}"
        )
        resp = llm.invoke(prompt)
        raw = resp.content if hasattr(resp, "content") else str(resp)
        parts = _parse_json(raw) or []
        if not isinstance(parts, list):
            return []
        clean = [p.strip() for p in parts if isinstance(p, str) and p.strip()]
        # Guard against the LLM returning the original as a single "sub-question"
        if len(clean) <= 1:
            return []
        return clean
    except Exception as exc:
        logger.debug("decompose failed: %s", exc)
        return []


# ---------------------------------------------------------------------
# HyDE — Hypothetical Document Embeddings
# ---------------------------------------------------------------------
def hyde(question: str) -> str:
    """Have the LLM imagine what the answer would look like, then embed
    THAT instead of the question. Retrieval becomes much better when the
    actual passages look more like answers than like questions — which
    is usually the case for policy docs, tables, spreadsheets."""
    try:
        llm = _llm()
        prompt = (
            "Imagine the IDEAL passage that would answer this question. "
            "Write it as if quoting from a reference document — plain prose, "
            "no 'the answer is', no 'this document states'. Keep it short "
            "(1-3 sentences).\n\n"
            f"Question: {question}\n\nIdeal passage:"
        )
        resp = llm.invoke(prompt)
        text = resp.content if hasattr(resp, "content") else str(resp)
        return text.strip() or question
    except Exception as exc:
        logger.debug("hyde failed: %s", exc)
        return question


# ---------------------------------------------------------------------
# Reranker
# ---------------------------------------------------------------------
def rerank(question: str, chunks: List[Dict[str, Any]],
           top_k: Optional[int] = None) -> List[Dict[str, Any]]:
    """LLM scores each chunk's relevance to the question 0-10, then we
    re-sort. No local cross-encoder model — the LLM is the reranker.
    Preserves original order on any error."""
    if not chunks:
        return chunks
    try:
        llm = _llm()
        # Batch rerank in a single LLM call — one JSON array in, one out.
        items = []
        for i, c in enumerate(chunks):
            preview = (c.get("content") or "")[:400].replace("\n", " ")
            items.append(f"[{i}] {preview}")
        joined = "\n".join(items)
        prompt = (
            "Score each passage 0-10 for how well it answers the question.\n"
            "10 = directly answers, 7 = clearly relevant, 3 = tangential, "
            "0 = unrelated.\n"
            "Return ONLY a JSON array of integers in the same order as the passages.\n\n"
            f"Question: {question}\n\n"
            f"Passages:\n{joined}\n\n"
            f"Scores:"
        )
        resp = llm.invoke(prompt)
        raw = resp.content if hasattr(resp, "content") else str(resp)
        scores = _parse_json(raw) or []
        if not isinstance(scores, list) or len(scores) != len(chunks):
            return chunks  # bad output — keep originals
        scored = list(zip(chunks, scores))
        scored.sort(key=lambda x: -(int(x[1]) if isinstance(x[1], (int, float)) else 0))
        out = [c for c, _ in scored]
        return out[:top_k] if top_k else out
    except Exception as exc:
        logger.debug("rerank failed: %s", exc)
        return chunks


# ---------------------------------------------------------------------
# Semantic cache
# ---------------------------------------------------------------------
def _cache_key(question: str, user_id) -> str:
    """Exact-question key, per user: the same words from the same person."""
    import hashlib
    norm = " ".join(question.lower().split())
    return hashlib.sha256(f"{user_id or ''}|{norm}".encode()).hexdigest()


def cache_lookup(question: str, user_id: Optional[int] = None,
                 similarity: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return a cached answer for THIS user's same question, or None.

    Default mode is exact (same words after normalising case/spacing):
    questions that differ only in a month, a name or a number look almost
    identical to a similarity search and would get each other's answers.
    AGENT_SEMANTIC_CACHE_MODE=similar re-enables fuzzy matching.
    Entries expire after AGENT_SEMANTIC_CACHE_TTL_HOURS (data changes)."""
    from django.conf import settings as _s
    if not getattr(_s, "AGENT_SEMANTIC_CACHE_ENABLED", False):
        return None
    try:
        from datetime import timedelta
        from agents.models import SemanticCacheEntry
        from django.conf import settings
        from django.utils import timezone

        ttl = float(getattr(settings, "AGENT_SEMANTIC_CACHE_TTL_HOURS", 6))
        fresh = SemanticCacheEntry.objects.filter(created_at__gte=timezone.now() - timedelta(hours=ttl))
        mode = getattr(settings, "AGENT_SEMANTIC_CACHE_MODE", "exact")
        sim = 1.0
        if mode == "similar":
            from agents.llm_factory import get_embedding_model
            from pgvector.django import CosineDistance
            threshold = similarity or getattr(settings, "AGENT_SEMANTIC_CACHE_SIMILARITY", 0.95)
            qvec = get_embedding_model().embed_query(question)
            hit = (fresh.filter(embedding__isnull=False, scores__user_id=user_id)
                   .annotate(distance=CosineDistance("embedding", qvec))
                   .order_by("distance").first())
            if not hit:
                return None
            sim = 1.0 - float(hit.distance)
            if sim < threshold:
                return None
        else:
            hit = fresh.filter(question_hash=_cache_key(question, user_id)).first()
            if not hit:
                return None
        hit.hit_count = (hit.hit_count or 0) + 1
        hit.last_used_at = timezone.now()
        hit.save(update_fields=["hit_count", "last_used_at"])
        return {
            "answer": hit.answer,
            "sources": hit.sources or [],
            "models_used": hit.models_used or [],
            "scores": hit.scores or {},
            "similarity": round(sim, 3),
        }
    except Exception as exc:
        logger.debug("cache_lookup failed: %s", exc)
        return None


def cache_save(question: str, answer: str,
               sources: Optional[List] = None,
               models_used: Optional[List] = None,
               scores: Optional[Dict] = None,
               user_id: Optional[int] = None) -> None:
    """Save an answer for this user's exact question."""
    from django.conf import settings as _s
    if not getattr(_s, "AGENT_SEMANTIC_CACHE_ENABLED", False):
        return
    try:
        from agents.models import SemanticCacheEntry
        from agents.llm_factory import get_embedding_model
        from common.jsonsafe import to_json_safe

        qhash = _cache_key(question, user_id)
        SemanticCacheEntry.objects.filter(question_hash=qhash).delete()  # replace stale
        emb = get_embedding_model().embed_query(question)
        SemanticCacheEntry.objects.create(
            question_hash=qhash,
            question=question,
            answer=answer,
            sources=to_json_safe(sources or []),
            models_used=to_json_safe(models_used or []),
            scores=to_json_safe({**(scores or {}), "user_id": user_id}),
            embedding=emb,
        )
    except Exception as exc:
        logger.warning("cache_save failed: %s", exc)


# ---------------------------------------------------------------------
# Context compression — shrink long chunks to just what matters
# ---------------------------------------------------------------------
def compress(question: str, chunks: List[Dict[str, Any]],
             target_chars: int = 1200) -> List[Dict[str, Any]]:
    """For each chunk, have the LLM extract ONLY the sentences that
    bear on the question. Keeps the chunk identifier + metadata, swaps
    out content for the compressed version. Fails soft — returns the
    chunk unchanged on any error. Skips chunks already shorter than
    `target_chars` since compressing them adds latency without saving
    tokens."""
    if not chunks:
        return chunks
    try:
        llm = _llm()
        out = []
        for c in chunks:
            content = c.get("content") or ""
            if len(content) <= target_chars:
                out.append(c)
                continue
            try:
                prompt = (
                    "Extract ONLY the sentences from the passage that help answer "
                    "the question. Preserve the original wording of those sentences "
                    "exactly — do NOT paraphrase, summarise, or add commentary. "
                    "If nothing in the passage helps, reply with the single word NONE.\n\n"
                    f"Question: {question}\n\nPassage:\n{content}\n\nRelevant sentences:"
                )
                resp = llm.invoke(prompt)
                extracted = (resp.content if hasattr(resp, "content") else str(resp)).strip()
                if extracted.upper() == "NONE" or not extracted:
                    continue  # drop irrelevant chunks entirely
                new_c = dict(c)
                new_c["content"] = extracted
                new_c["compressed"] = True
                out.append(new_c)
            except Exception:
                out.append(c)
        return out
    except Exception as exc:
        logger.debug("compress failed: %s", exc)
        return chunks


# ---------------------------------------------------------------------
# Agentic retry decision
# ---------------------------------------------------------------------
def should_retry(scores: Dict[str, float]) -> bool:
    """Decide whether to re-run the pipeline based on validator scores.
    Thresholds come from Django settings — no hardcoded cutoffs."""
    try:
        from django.conf import settings
        o = (scores or {}).get("overall") or 1.0
        return o < settings.AGENT_RESPONSE_SCORE_RETRY
    except Exception:
        return False


# ---------------------------------------------------------------------
# GraphRAG — entity / relationship extraction + query-time traversal
# ---------------------------------------------------------------------
def extract_triples(text: str) -> List[Dict[str, str]]:
    """LLM extracts (subject, relation, object) triples from a chunk.
    Returns [] on any failure. Used during document ingest to build
    the knowledge graph."""
    if not text or len(text) < 40:
        return []
    try:
        llm = _llm()
        prompt = (
            "Extract factual relationships from the text as a JSON array of "
            '{"s":"subject","r":"relation","o":"object"} objects. '
            "Only extract clearly stated facts — do NOT infer. Keep subjects "
            "and objects to short noun phrases. Keep relations to short verb "
            "phrases (3 words max). If the text has no extractable facts, "
            "return an empty array [].\n\n"
            f"Text:\n{text[:1500]}\n\nTriples:"
        )
        resp = llm.invoke(prompt)
        raw = resp.content if hasattr(resp, "content") else str(resp)
        data = _parse_json(raw) or []
        if not isinstance(data, list):
            return []
        clean = []
        for t in data:
            if not isinstance(t, dict):
                continue
            s = (t.get("s") or t.get("subject") or "").strip()
            r = (t.get("r") or t.get("relation") or "").strip()
            o = (t.get("o") or t.get("object") or "").strip()
            if s and r and o and len(s) < 200 and len(o) < 200:
                clean.append({"s": s, "r": r, "o": o})
        return clean
    except Exception as exc:
        logger.debug("extract_triples failed: %s", exc)
        return []


def graph_lookup(question: str, user_id: Optional[int] = None,
                 top_k: int = 10) -> List[Dict[str, str]]:
    """Find knowledge-graph triples relevant to a question by embedding
    both the question and each triple and taking the closest matches.
    Returns the triples so the LLM can use them as structured facts
    alongside the retrieved chunks."""
    try:
        from documents.models import KnowledgeTriple
        from agents.llm_factory import get_embedding_model
        from pgvector.django import CosineDistance

        qs = KnowledgeTriple.objects.filter(embedding__isnull=False)
        if user_id is not None:
            qs = qs.filter(document__user_id=user_id)
        if not qs.exists():
            return []
        qvec = get_embedding_model().embed_query(question)
        hits = (qs.annotate(distance=CosineDistance("embedding", qvec))
                  .order_by("distance")[:top_k])
        out = []
        for t in hits:
            sim = 1.0 - float(t.distance)
            if sim < 0.3:
                continue
            out.append({"s": t.subject, "r": t.relation, "o": t.object,
                        "similarity": round(sim, 2)})
        return out
    except Exception as exc:
        logger.debug("graph_lookup failed: %s", exc)
        return []


# ---------------------------------------------------------------------
# Parallel preprocessing — run rewrite / hyde / decompose concurrently
# ---------------------------------------------------------------------
def preprocess(question: str) -> Dict[str, Any]:
    """Run the three LLM-based preprocessing calls IN PARALLEL rather than
    serially. Cuts latency from ~3× single-call to ~1× single-call.

    Returns:
        {"subqueries": [...], "rewrites": [...], "hyde": "..."}
    """
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_decomp = pool.submit(decompose, question)
        f_rewrite = pool.submit(rewrite, question, 2)
        f_hyde = pool.submit(hyde, question)
        subs = f_decomp.result()
        rew = f_rewrite.result()
        hy = f_hyde.result()
    return {"subqueries": subs, "rewrites": rew, "hyde": hy}


# ---------------------------------------------------------------------
# Cross-encoder reranker — fast local model, no LLM call
# ---------------------------------------------------------------------
_CROSS_ENCODER = None


def _get_cross_encoder():
    """Lazy-load a local cross-encoder. Falls back to None if the lib
    isn't installed — rerank_ce() then returns passthrough."""
    global _CROSS_ENCODER
    if _CROSS_ENCODER is False:
        return None   # cached "unavailable"
    if _CROSS_ENCODER is not None:
        return _CROSS_ENCODER
    try:
        import os
        from sentence_transformers import CrossEncoder
        model_name = os.environ.get(
            "CROSS_ENCODER_MODEL",
            "cross-encoder/ms-marco-MiniLM-L-6-v2",
        )
        _CROSS_ENCODER = CrossEncoder(model_name)
        return _CROSS_ENCODER
    except Exception as exc:
        logger.info("Cross-encoder unavailable (%s); will use LLM reranker", exc)
        _CROSS_ENCODER = False
        return None


def rerank_ce(question: str, chunks: List[Dict[str, Any]],
              top_k: Optional[int] = None) -> List[Dict[str, Any]]:
    """Rerank with a local cross-encoder (fast, no LLM).
    Falls back to LLM-based rerank() when the cross-encoder isn't available."""
    if not chunks:
        return chunks
    ce = _get_cross_encoder()
    if ce is None:
        # No cross-encoder: keep the vector-similarity order. An LLM rerank
        # here would add a whole extra model call to every question.
        return chunks[:top_k] if top_k else chunks
    try:
        pairs = [[question, (c.get("content") or "")[:2000]] for c in chunks]
        scores = ce.predict(pairs)
        ranked = sorted(zip(chunks, scores), key=lambda x: -float(x[1]))
        out = [c for c, _ in ranked]
        return out[:top_k] if top_k else out
    except Exception as exc:
        logger.debug("cross-encoder rerank failed, keeping vector order: %s", exc)
        return chunks[:top_k] if top_k else chunks


# ---------------------------------------------------------------------
# Agentic ReAct loop — iterate: decide ANSWER / SEARCH / STOP
# ---------------------------------------------------------------------
def react_loop(question: str, retrieve_fn, max_iters: int = 3) -> Dict[str, Any]:
    """Iterative RAG. On each turn the LLM sees the accumulated context
    and decides whether it has enough to answer, needs another retrieval
    with a refined query, or should give up.

    Args:
        question: the original user question
        retrieve_fn: callable(query: str) -> List[chunk dicts]
        max_iters: hard cap on retrieval rounds (prevents runaway cost)

    Returns:
        {"context": [chunks], "iterations": N, "stopped_by": "answer"|"max_iters"|"give_up"}
    """
    accumulated: List[Dict[str, Any]] = []
    seen_ids = set()
    current_query = question
    stopped_by = "max_iters"

    for it in range(max_iters):
        hits = retrieve_fn(current_query)
        for h in hits:
            cid = h.get("chunk_id") or id(h)
            if cid not in seen_ids:
                seen_ids.add(cid)
                accumulated.append(h)

        # Ask the LLM: given what we have, can we answer?
        context_preview = "\n---\n".join(
            (c.get("content") or "")[:400] for c in accumulated[:20]
        )
        try:
            llm = _llm()
            prompt = (
                "You are mid-retrieval. Decide the next step.\n"
                f"Original question: {question}\n"
                f"Context gathered so far:\n{context_preview or '(none)'}\n\n"
                "Reply with a JSON object:\n"
                '  {"action":"answer"}  if the context clearly answers the question\n'
                '  {"action":"search","query":"..."}  if you need more — give a NEW, '
                "specific search query (not a paraphrase of what already failed)\n"
                '  {"action":"stop","reason":"..."}  if the question is unanswerable with this data\n'
                "Reply with ONLY the JSON object."
            )
            resp = llm.invoke(prompt)
            raw = resp.content if hasattr(resp, "content") else str(resp)
            decision = _parse_json(raw) or {}
        except Exception:
            decision = {"action": "answer"}  # fail-safe: stop looping

        action = (decision.get("action") or "").lower()
        if action == "answer":
            stopped_by = "answer"
            break
        if action == "stop":
            stopped_by = "give_up"
            break
        # 'search' or unknown → run another round
        new_q = (decision.get("query") or "").strip()
        if not new_q or new_q.lower() == current_query.lower():
            stopped_by = "no_progress"
            break
        current_query = new_q

    return {"context": accumulated, "iterations": it + 1, "stopped_by": stopped_by}
