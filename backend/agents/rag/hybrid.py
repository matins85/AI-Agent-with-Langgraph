"""
Hybrid RAG — pick the right strategy per query.

Rules:
    - User has uploaded documents → always do vector search (so docs are
      consulted even for questions that sound SQL-ish like "revenue").
      Combine with SQL if the question also looks like aggregation.
    - No documents, question looks like a DB lookup → SQL only.
    - Otherwise → try vector (empty fallback is fine).
"""
from __future__ import annotations
from typing import Dict, Any, List, Optional

from .vector import vector_retrieve, find_relevant_tables
from .sql import generate_sql


SQL_HINTS = ("how many", "count", "sum", "average", "avg", "total", "list ",
             "show me", "latest", "top ", "rank", "between", "when did",
             "group by", "aggregate")
DOC_HINTS = ("policy", "document", "contract", "pdf", "note", "according to",
             "handbook", "guide", "manual", "spec", "readme", "report",
             "attached", "uploaded")


def _user_has_documents(user_id: Optional[int]) -> bool:
    """True if the user has at least one successfully processed document."""
    if user_id is None:
        return False
    try:
        from documents.models import Document
        return Document.objects.filter(
            user_id=user_id, status="ready", chunk_count__gt=0
        ).exists()
    except Exception:
        return False


def classify_strategy(question: str, has_documents: bool = False,
                      has_datasources: bool = False) -> str:
    """Decide: 'vector', 'sql', or 'hybrid'."""
    q = question.lower()
    is_sql_hint = any(h in q for h in SQL_HINTS)
    is_doc_hint = any(h in q for h in DOC_HINTS)

    # If user has documents, we almost always want to consult them.
    if has_documents:
        if is_sql_hint and has_datasources:
            return "hybrid"
        return "vector"

    # No documents on file — pure SQL or try vector as a cheap fallback.
    if is_doc_hint:
        return "vector"
    if is_sql_hint or has_datasources:
        return "sql"
    return "vector"


def hybrid_retrieve(
    question: str,
    user_id: Optional[int] = None,
    datasource_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Pick + execute the right RAG strategy and return a normalised payload."""
    has_docs = _user_has_documents(user_id)
    has_ds = bool(find_relevant_tables(question, datasource_ids=datasource_ids, limit=1))

    strategy = classify_strategy(question, has_documents=has_docs, has_datasources=has_ds)
    payload: Dict[str, Any] = {"strategy": strategy, "contexts": []}

    if strategy in ("vector", "hybrid"):
        # Try with a reasonable similarity floor first; if nothing comes back,
        # relax the threshold so we still surface something useful.
        chunks = vector_retrieve(question, user_id=user_id, limit=6, min_similarity=0.3)
        if not chunks and has_docs:
            chunks = vector_retrieve(question, user_id=user_id, limit=6, min_similarity=0.0)
        payload["contexts"].append({"kind": "documents", "items": chunks})

    if strategy in ("sql", "hybrid"):
        sql_plan = generate_sql(question, datasource_ids=datasource_ids, mode="read")
        payload["contexts"].append({"kind": "sql_plan", "items": [sql_plan]})

    return payload
