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
) -> List[Dict[str, Any]]:
    """Return the top `limit` document chunks most similar to the query."""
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
        chunks = (
            qs.annotate(distance=CosineDistance("embedding", query_vec))
            .order_by("distance")[: limit * 2]
        )
        results: List[Dict[str, Any]] = []
        for c in chunks:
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
    Keyword scan over Schema Intelligence (table names, descriptions, columns).

    Lets the agent find relevant tables before writing SQL. Swap in pgvector
    semantic search when the schema-embeddings table is populated.
    """
    from datasources.models import SchemaTable
    from django.db.models import Q

    terms = [t.lower() for t in query.split() if len(t) > 2]
    if not terms:
        return []

    qs = SchemaTable.objects.select_related("datasource")
    if datasource_ids:
        qs = qs.filter(datasource_id__in=datasource_ids)

    q = Q()
    for term in terms:
        q |= (
            Q(table_name__icontains=term)
            | Q(description__icontains=term)
            | Q(columns__name__icontains=term)
        )
    matches = qs.filter(q).distinct()[:limit]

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
        for t in matches
    ]
