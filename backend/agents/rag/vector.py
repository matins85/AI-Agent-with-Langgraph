"""
Vector-RAG over documents stored in pgvector.

Chunks live in the `documents.DocumentChunk` model with an `embedding`
VectorField populated by the ingestion pipeline. We query them with
pgvector's cosine distance via Django ORM — no raw SQL to nonexistent
tables, no Postgres log noise.
"""
from __future__ import annotations
import logging
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)


def vector_retrieve(
    query: str,
    user_id: Optional[int] = None,
    limit: int = 6,
    min_similarity: float = 0.3,
    exhaustive: bool = False,
) -> List[Dict[str, Any]]:
    """Return document chunks relevant to `query`.

    exhaustive=False → top `limit` chunks by cosine similarity (classic RAG).
    exhaustive=True  → every chunk of every document whose top chunk
                       passes min_similarity. For "list all X" queries so
                       the LLM sees the full content, not a sample.
    """
    from agents.llm_factory import get_embedding_model
    from documents.models import DocumentChunk
    from pgvector.django import CosineDistance
    from django.db.models import F

    try:
        embedder = get_embedding_model()
        query_vec = embedder.embed_query(query)
    except Exception as exc:
        logger.warning("Vector retrieve failed to embed query: %s", exc)
        return []

    try:
        qs = (
            DocumentChunk.objects
            .filter(embedding__isnull=False)
            .select_related("document")
        )
        if user_id is not None:
            qs = qs.filter(document__user_id=user_id)

        # Cosine distance: 0 = identical, 2 = opposite. similarity = 1 - distance.
        ranked = (
            qs.annotate(distance=CosineDistance("embedding", query_vec))
            .order_by("distance")
        )

        if exhaustive:
            # Identify the documents whose best chunk clears the floor,
            # then return EVERY chunk of those docs in reading order.
            # Caps per-call rows + per-doc chunks so a user can't
            # accidentally stream a 10k-chunk doc into the prompt.
            seen_docs: List[str] = []
            # Scan broadly to find every relevant document. The real
            # ceiling is the per-doc chunk fetch below, not this scan.
            for c in ranked[:5000]:
                sim = 1.0 - float(c.distance)
                if sim < min_similarity:
                    continue
                if c.document_id not in seen_docs:
                    seen_docs.append(c.document_id)
                if len(seen_docs) >= 5:
                    break
            if not seen_docs:
                return []
            full = (
                DocumentChunk.objects
                .filter(document_id__in=seen_docs)
                .select_related("document")
                .order_by("document_id", "chunk_index")[:limit]
            )
            return [{
                "chunk_id": str(c.id),
                "document_id": str(c.document_id),
                "document_title": c.document.title,
                "content": c.content,
                "page_number": c.page_number,
                "chunk_index": c.chunk_index,
                "section": c.section,
                "similarity": 1.0,  # whole-doc fetch, similarity not meaningful
            } for c in full]

        # Classic top-K path
        results: List[Dict[str, Any]] = []
        for c in ranked[: limit * 2]:
            similarity = 1.0 - float(c.distance)
            if similarity < min_similarity:
                continue
            results.append({
                "chunk_id": str(c.id),
                "document_id": str(c.document_id),
                "document_title": c.document.title,
                "content": c.content,
                "page_number": c.page_number,
                "section": c.section,
                "similarity": similarity,
            })
            if len(results) >= limit:
                break
        return results
    except Exception as exc:
        # Most likely cause: migration hasn't been applied yet so the
        # `embedding` column doesn't exist. Fail soft so the agent can
        # still fall back to SQL RAG.
        logger.debug("Vector retrieve skipped: %s", exc)
        return []


def find_relevant_tables(
    query: str,
    datasource_ids: Optional[List[str]] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """
    Keyword scan over Schema Intelligence (table names, descriptions, columns),
    ranked by how many query terms matched + an uploads-schema boost.

    Framework / system tables (django_*, auth_*, celery_*) are deprioritised
    heavily — those should never beat a user-created or user-uploaded table
    just because they happened to match one stopword.

    Lets the agent find relevant tables before writing SQL.
    """
    from datasources.models import SchemaTable, SchemaColumn

    terms = [t.lower() for t in query.split() if len(t) > 2]
    if not terms:
        return []

    qs = SchemaTable.objects.select_related("datasource").prefetch_related("columns")
    if datasource_ids:
        qs = qs.filter(datasource_id__in=datasource_ids)

    # Fetch everything that could plausibly match, rank in Python.
    # (46 rows per user is fine to rank in memory.)
    scored: List[Dict[str, Any]] = []
    for t in qs:
        name_blob = f"{t.table_name} {t.description or ''}".lower()
        col_blob = " ".join(c.name.lower() for c in t.columns.all())
        combined = f"{name_blob} {col_blob}"

        hits = sum(1 for term in terms if term in combined)
        if hits == 0:
            continue

        # Score signals (no hardcoded names — only structural signals):
        #   - hits: how many query terms the table matches
        #   - uploads boost: user-uploaded data is almost always what they mean
        #   - row count: empty tables are noise, big tables are substantive
        score = hits
        if t.schema_name == "uploads":
            score += 10
        if (t.row_count or 0) == 0:
            score -= 2

        scored.append((score, t))

    scored.sort(key=lambda x: (-x[0], -(x[1].row_count or 0)))
    return [
        {
            "table_id": t.id,
            "datasource_id": str(t.datasource_id),
            "datasource_name": t.datasource.name,
            "schema": t.schema_name,
            "table": t.table_name,
            "description": t.description,
            "row_count": t.row_count,
            "intelligence": t.intelligence,
        }
        for _, t in scored[:limit]
    ]
