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

from .vector import vector_retrieve, find_relevant_tables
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
def _user_has_documents(user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    try:
        from documents.models import Document
        return Document.objects.filter(
            user_id=user_id, status="ready", chunk_count__gt=0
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
def _retrieve_docs(question: str, user_id: Optional[int]) -> List[Dict[str, Any]]:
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
                exhaustive=False,
            ) or []
            ranked = rerank_ce(question, hits)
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

        seen = {}
        for q in unique_queries:
            try:
                hits = vector_retrieve(
                    q, user_id=user_id,
                    limit=10000, min_similarity=0.0,
                    exhaustive=True,
                )
            except Exception:
                hits = []
            for h in hits:
                cid = h.get("chunk_id")
                if cid and cid not in seen:
                    seen[cid] = h
        merged = list(seen.values())
        # Cross-encoder rerank against the ORIGINAL question. Local model
        # is fast; falls back to LLM reranker if the lib isn't installed.
        ranked = rerank_ce(question, merged)
        print(f"[hybrid] multi-query retrieve: {len(ranked)} chunks "
              f"(from {len(unique_queries)} query variants) "
              f"for {question[:60]!r}", flush=True)
        return ranked
    except Exception as e:
        print(f"[hybrid ERR] advanced retrieve failed, falling back: {e}", flush=True)
        try:
            return vector_retrieve(
                question, user_id=user_id,
                limit=10000, min_similarity=0.0, exhaustive=True,
            )
        except Exception:
            return []


def _plan_sql(
    question: str,
    datasource_ids: Optional[List[str]],
    relevant_tables: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    try:
        try:
            return generate_sql(
                question,
                datasource_ids=datasource_ids,
                mode="read",
                hint_tables=[t.get("name") for t in relevant_tables if t.get("name")],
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
) -> Dict[str, Any]:
    """Retrieve from every source the user has, in parallel.

    Returns:
        {
            "strategy": "vector" | "sql" | "vector+sql" | "none",
            "contexts": [
                {"kind": "documents", "items": [chunk, ...]},
                {"kind": "sql_plan", "items": [plan]},
            ],
        }
    """
    has_docs = _user_has_documents(user_id)
    has_ds = _user_has_datasources(user_id, datasource_ids)

    # Semantic table match — only plan SQL when the question actually maps
    # to at least one table in the user's schema. Embedding-based, not keyword.
    relevant_tables: List[Dict[str, Any]] = []
    if has_ds:
        try:
            relevant_tables = find_relevant_tables(
                question, datasource_ids=datasource_ids, limit=3
            ) or []
        except Exception as e:
            print(f"[hybrid WARN] find_relevant_tables failed: {e}", flush=True)

    strategies: List[str] = []
    contexts: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs: Dict[str, Any] = {}

        if has_docs:
            jobs["vector"] = pool.submit(_retrieve_docs, question, user_id)
            strategies.append("vector")

        if relevant_tables:
            jobs["sql"] = pool.submit(
                _plan_sql, question, datasource_ids, relevant_tables
            )
            strategies.append("sql")

        if "vector" in jobs:
            chunks = jobs["vector"].result() or []
            contexts.append({"kind": "documents", "items": chunks})

        if "sql" in jobs:
            plan = jobs["sql"].result()
            if plan:
                contexts.append({"kind": "sql_plan", "items": [plan]})

    strategy = "+".join(strategies) if strategies else "none"
    print(f"[hybrid] hybrid_retrieve: strategy={strategy} has_docs={has_docs} has_ds={has_ds} tables={len(relevant_tables)}", flush=True)
    return {"strategy": strategy, "contexts": contexts}


# ---------------------------------------------------------------- back-compat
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
