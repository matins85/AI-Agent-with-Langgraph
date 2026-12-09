"""
Hybrid RAG — retrieve from every available source in parallel.

There is no keyword classifier. If the user has documents we search them;
if they have datasources AND the question semantically matches a table
(embedding-based match via find_relevant_tables), we plan SQL. Both run
in parallel. The response generator fuses whatever came back.
"""
from __future__ import annotations
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from .vector import vector_retrieve, find_relevant_tables, find_tables_and_concepts
from .sql import generate_sql

log = logging.getLogger(__name__)

# Minimum cosine similarity for a doc chunk to count as relevant. For
# nomic-embed-text, related content scores 0.5–0.75; 0.3 is a permissive
# floor that still filters obvious noise.
SIMILARITY_FLOOR = 0.3

# ---------------------------------------------------------------- fast path
# For a simple question we skip the 3 LLM preprocess calls (decompose,
# rewrite, hyde) and the 5-to-9 vector searches they produce. That saves
# 2–5 seconds per question on local models. Complex questions still get
# the full pipeline.
#
# "Simple" is decided by STRUCTURE ALONE — no keyword list, no matching
# against any specific words. We look only at:
#   - how many words the question has (length)
#   - how many clauses it has, counted by clause-separating punctuation
#     (comma, semicolon, colon) and question marks
# A short, single-clause question gets the fast path. Longer or
# multi-clause questions get the full decomposition pipeline, because
# those are the ones that actually benefit from being split up.
_SIMPLE_MAX_WORDS = 12
_SIMPLE_MAX_LIMIT = 30

# Punctuation that separates clauses / multiple asks. Counting these is
# language-neutral structure detection, not keyword matching.
_CLAUSE_PUNCT = (",", ";", ":")


def _is_simple_question(q: str) -> bool:
    """Decide if a question is simple enough to skip heavy preprocessing.

    Pure structural signals — never matches against specific words:
      - word count (short = likely simple)
      - clause-separating punctuation count (multiple clauses = complex)
      - multiple question marks (several asks = complex)
    """
    q = (q or "").strip()
    if not q:
        return True
    if len(q.split()) > _SIMPLE_MAX_WORDS:
        return False
    if any(p in q for p in _CLAUSE_PUNCT):
        return False
    if q.count("?") > 1:
        return False
    return True


# ---------------------------------------------------------------- source checks
def _rag_top_k() -> int:
    """How many passages reach the answer model (best first)."""
    from django.conf import settings as _s
    return int(getattr(_s, "RAG_TOP_K", 12))


def _user_has_documents(user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    try:
        # Count only documents that actually have text passages. Uploaded
        # spreadsheets become database tables (no passages) and must not
        # trigger document search on every question.
        from documents.models import DocumentChunk
        return DocumentChunk.objects.filter(
            document__user_id=user_id, document__status="ready"
        ).exists()
    except Exception as e:
        print(f"[hybrid WARN] couldn't check user documents: {e}", flush=True)
        return False


def _user_has_datasources(
    user_id: Optional[int],
    datasource_ids: Optional[List[str]] = None,
) -> bool:
    """True if there is at least one data source this user is allowed to query.

    DataSource access is controlled via the `allowed_users` M2M: an empty
    list means "open to everyone", a non-empty list is the allow-list.
    We also require the row to be `is_active=True` (soft-disable switch)
    and preferably `last_connection_status='ok'` (don't try to query a
    source we already know is unreachable).
    """
    try:
        from datasources.models import DataSource
        from django.db.models import Q
        qs = DataSource.objects.filter(is_active=True)
        if user_id is not None:
            qs = qs.filter(Q(allowed_users__isnull=True) | Q(allowed_users=user_id)).distinct()
        if datasource_ids:
            qs = qs.filter(id__in=datasource_ids)
        return qs.exists()
    except Exception as e:
        print(f"[hybrid WARN] couldn't check user datasources: {e}", flush=True)
        return False


# ---------------------------------------------------------------- workers
def _retrieve_docs(question: str, user_id: Optional[int],
                   document_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Advanced retrieval with a fast path for simple questions.

    SIMPLE questions (short, single-clause) take the FAST path: one
    vector search, cross-encoder rerank, done. No LLM preprocessing.
    Saves 2-5 seconds per question.

    COMPLEX questions take the FULL path:
       1. Query decomposition — LLM splits multi-part questions into
          atomic sub-questions; each gets its own retrieval pass.
       2. Multi-query fanout — LLM paraphrases each (sub-)question so
          related wording in the docs still matches.
       3. HyDE — also embed the LLM's imagined ideal passage; often finds
          chunks the raw question wouldn't.
       4. Dedupe by chunk_id across all retrievals.
       5. Rerank the merged pool against the ORIGINAL question.
    """
    try:
        from .advanced import preprocess, rerank_ce

        # ------------------------------------------------------------
        # FAST PATH — simple question, skip LLM preprocessing
        # ------------------------------------------------------------
        if _is_simple_question(question):
            hits = vector_retrieve(
                question, user_id=user_id,
                limit=_SIMPLE_MAX_LIMIT, min_similarity=SIMILARITY_FLOOR,
                exhaustive=False, document_ids=document_ids,
            ) or []
            ranked = rerank_ce(question, hits, top_k=_rag_top_k())
            print(f"[hybrid fast-path] {len(ranked)} chunks "
                  f"for {question[:60]!r}", flush=True)
            return ranked

        # ------------------------------------------------------------
        # FULL PATH — complex question, do the whole pipeline
        # ------------------------------------------------------------
        # PARALLEL preprocessing — all three LLM calls run concurrently.
        pre = preprocess(question)
        subs = pre["subqueries"] or [question]
        hyde_text = pre["hyde"]

        # For each sub-question, use its own rewrites + the HyDE passage.
        queries: List[str] = []
        for bq in subs:
            # Rewrites for the parent question already in pre; sub-queries
            # inherit the same HyDE text as a shared signal.
            queries.append(bq)
            queries.append(hyde_text)
        for r in pre["rewrites"]:
            queries.append(r)
        # Dedupe while preserving order
        seen_q = set(); unique_queries = []
        for q in queries:
            k = q.strip().lower()
            if k and k not in seen_q:
                seen_q.add(k); unique_queries.append(q)

        from django.conf import settings as _s
        per_query = int(getattr(_s, "RAG_CANDIDATES_PER_QUERY", 40))

        def _one(q):
            try:
                return vector_retrieve(q, user_id=user_id, limit=per_query,
                                       min_similarity=SIMILARITY_FLOOR, exhaustive=False,
                                       document_ids=document_ids) or []
            except Exception:
                return []
        seen = {}
        with ThreadPoolExecutor(max_workers=4) as qpool:
            all_hits = list(qpool.map(_one, unique_queries))
        for hits in all_hits:
            for h in hits:
                cid = h.get("chunk_id")
                if cid and cid not in seen:
                    seen[cid] = h
        merged = list(seen.values())
        # Cross-encoder rerank against the ORIGINAL question. Local model
        # is fast; falls back to LLM reranker if the lib isn't installed.
        ranked = rerank_ce(question, merged, top_k=_rag_top_k())
        print(f"[hybrid] multi-query retrieve: {len(ranked)} chunks "
              f"(from {len(unique_queries)} query variants) "
              f"for {question[:60]!r}", flush=True)
        return ranked
    except Exception as e:
        print(f"[hybrid ERR] advanced retrieve failed, falling back: {e}", flush=True)
        try:
            return vector_retrieve(
                question, user_id=user_id,
                limit=_rag_top_k(), min_similarity=SIMILARITY_FLOOR, exhaustive=False,
                document_ids=document_ids,
            )
        except Exception:
            return []


def _plan_sql(
    question: str,
    datasource_ids: Optional[List[str]],
    relevant_tables: List[Dict[str, Any]],
    question_plan: Optional[Dict[str, Any]] = None,
    concept_map: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    try:
        try:
            return generate_sql(
                question,
                datasource_ids=datasource_ids,
                mode="read",
                tables=relevant_tables,
                question_plan=question_plan,
                concept_map=concept_map,
            )
        except TypeError:
            return generate_sql(question, datasource_ids=datasource_ids, mode="read")
    except Exception as e:
        print(f"[hybrid ERR] generate_sql failed: {e}", flush=True)
        return None


# ---------------------------------------------------------------- main entry
def hybrid_retrieve(
    question: str,
    user_id: Optional[int] = None,
    datasource_ids: Optional[List[str]] = None,
    document_ids: Optional[List[str]] = None,
    prefer_ds_id: Optional[str] = None,
    question_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Retrieve from the sources the user has (or picked), in parallel.

    datasource_ids / document_ids: None = all allowed, [] = none, list = only those.
    Data source choice is evidence-based (see source_choice). When the best
    two sources are too close to call, a query is planned for both and the
    retrieve node keeps whichever actually has the data.
    """
    from .source_choice import rank_sources, sources_to_try
    from agents.trace import submit as _tsubmit, note as _note
    import time as _tt

    use_docs = document_ids is None or len(document_ids) > 0
    use_ds = datasource_ids is None or len(datasource_ids) > 0
    has_docs = use_docs and _user_has_documents(user_id)
    has_ds = use_ds and _user_has_datasources(user_id, datasource_ids)

    _tm = _tt.monotonic()
    relevant_tables: List[Dict[str, Any]] = []
    concept_map: List[Dict[str, Any]] = []
    if has_ds:
        try:
            qp = question_plan or {}
            relevant_tables, concept_map = find_tables_and_concepts(
                question, datasource_ids=datasource_ids, limit=8, user_id=user_id,
                subjects=qp.get("subjects") or [],
                ideas=(qp.get("filters") or []) + ([qp["measure"]] if qp.get("measure") else []),
            )
            relevant_tables = relevant_tables or []
        except Exception as e:
            print(f"[hybrid WARN] find_relevant_tables failed: {e}", flush=True)
    ranked = rank_sources(question, relevant_tables, prefer_ds_id=prefer_ds_id)
    candidates = sources_to_try(ranked)
    from django.conf import settings as _s
    if not getattr(_s, "AGENT_SOURCE_COMPARE", True):
        candidates = candidates[:1]   # small provider limits: never two queries at once
    print(f"[timing]   match tables         {int((_tt.monotonic()-_tm)*1000):>6d} ms", flush=True)
    if ranked:
        _note("sources: " + "; ".join(f"{r['name']}={r['score']}" for r in ranked[:3])
              + " -> tried " + ", ".join(c["name"] for c in candidates))
    if ranked:
        print("[hybrid] sources: " + "; ".join(
            f"{r['name']}={r['score']}{(' (' + ', '.join(r['reasons']) + ')') if r['reasons'] else ''}"
            for r in ranked[:4]), flush=True)

    strategies: List[str] = []
    contexts: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        doc_job = _tsubmit(pool, _retrieve_docs, question, user_id, document_ids) if has_docs else None
        sql_jobs = [(c, _tsubmit(pool, _plan_sql, question, [c["datasource_id"]], c["tables"][:6],
                                    question_plan, concept_map))
                    for c in candidates]
        _t0 = _tt.monotonic()
        if doc_job is not None:
            strategies.append("vector")
            contexts.append({"kind": "documents", "items": doc_job.result() or []})
            print(f"[timing]   docs search          {int((_tt.monotonic()-_t0)*1000):>6d} ms", flush=True)
        plans = []
        for rank, (c, job) in enumerate(sql_jobs):
            plan = job.result()
            if plan:
                plan["source_rank"] = rank
                plan["source_score"] = c["score"]
                plan.setdefault("datasource_name", c["name"])
                plans.append(plan)
        if sql_jobs:
            strategies.append("sql")
            print(f"[timing]   write query          {int((_tt.monotonic()-_t0)*1000):>6d} ms"
                  f" ({len(sql_jobs)} source{'s' if len(sql_jobs) > 1 else ''})", flush=True)
        if plans:
            contexts.append({"kind": "sql_plan", "items": plans})

    strategy = "+".join(strategies) if strategies else "none"
    print(f"[hybrid] hybrid_retrieve: strategy={strategy} has_docs={has_docs} has_ds={has_ds} "
          f"tables={len(relevant_tables)} sources_tried={len(candidates)}", flush=True)
    return {"strategy": strategy, "contexts": contexts}


def classify_strategy(
    question: str,
    has_documents: bool = False,
    has_datasources: bool = False,
) -> str:
    """Kept for callers that still import this. No longer used internally."""
    if has_documents and has_datasources:
        return "vector+sql"
    if has_documents:
        return "vector"
    if has_datasources:
        return "sql"
    return "none"
