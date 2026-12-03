"""
Vector-RAG over documents stored in pgvector.

Chunks live in the `documents.DocumentChunk` model with an `embedding`
VectorField populated by the ingestion pipeline. We query them with
pgvector's cosine distance via Django ORM — no raw SQL to nonexistent
tables, no Postgres log noise.
"""
from __future__ import annotations
import logging
import re
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)

# tabular_ingest.py creates every upload table as `<base>_<8hex>` in the
# `uploads` schema (see documents/tabular_ingest.py:135-137). When the
# same file is re-uploaded, each try makes a new table with a different
# 8-hex suffix. Semantic search then returns all copies as equally
# relevant, and the LLM writes UNION ALL across every copy — producing
# duplicate rows and nonsense counts. We dedupe on this pattern.
_UPLOAD_SUFFIX_RE = re.compile(r"_[0-9a-f]{8}$")


def _upload_base_name(schema: str, table: str) -> Optional[str]:
    """If this looks like one of our upload tables, return its base
    name (what the user called the file); otherwise None."""
    if schema != "uploads":
        return None
    m = _UPLOAD_SUFFIX_RE.search(table or "")
    if not m:
        return None
    return table[: m.start()]


def vector_retrieve(
    query: str,
    user_id: Optional[int] = None,
    limit: int = 6,
    min_similarity: float = 0.3,
    exhaustive: bool = False,
    document_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Return document chunks relevant to `query`.
    `document_ids`: only search these documents (None = all of the user's).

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
        if document_ids is not None:
            qs = qs.filter(document_id__in=document_ids)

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
                "content": (c.parent_content or c.content),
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
                "content": (c.parent_content or c.content),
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
    user_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Semantic table discovery.

    Uses pgvector cosine similarity against the `embedding` field on
    SchemaTable, which was populated by the schema sync job from
    `table_name + description + column_names`. Falls back to keyword
    matching when no embeddings are populated yet (first-time setup).

    Score signals layered on top of similarity:
      - row-count tiebreaker (empty tables aren't what the user means)
    """
    from datasources.models import SchemaTable
    from pgvector.django import CosineDistance

    from django.db.models import Q
    qs = SchemaTable.objects.select_related("datasource").prefetch_related("columns") \
        .filter(datasource__is_active=True)
    # Only sources this user may use (empty allow-list = open to everyone).
    if user_id is not None:
        qs = qs.filter(Q(datasource__allowed_users__isnull=True)
                       | Q(datasource__allowed_users=user_id)).distinct()
    if datasource_ids:
        qs = qs.filter(datasource_id__in=datasource_ids)

    # Try semantic path first.
    has_embeddings = qs.filter(embedding__isnull=False).exists()
    if has_embeddings:
        try:
            from agents.llm_factory import get_embedding_model
            qvec = get_embedding_model().embed_query(query)
            ranked = (
                qs.filter(embedding__isnull=False)
                .annotate(distance=CosineDistance("embedding", qvec))
                .order_by("distance")[: limit * 4]
            )
            scored = []
            for t in ranked:
                sim = 1.0 - float(t.distance)
                score = sim
                if (t.row_count or 0) == 0:
                    score -= 0.05   # empty tables are rarely what's meant
                t._score = round(score, 4)
                scored.append((score, t))
            scored.sort(key=lambda x: -x[0])
            tables = _dedupe_upload_duplicates([t for _, t in scored])
            tables = tables[:limit]
            if tables:
                return _serialise(tables)
        except Exception as exc:
            # Fall through to keyword fallback on any embedding failure
            pass

    # Keyword fallback — used until embeddings exist.
    terms = [t.lower() for t in query.split() if len(t) > 2]
    if not terms:
        return []
    scored: List[Any] = []
    for t in qs:
        name_blob = f"{t.table_name} {t.description or ''}".lower()
        col_blob = " ".join(c.name.lower() for c in t.columns.all())
        hits = sum(1 for term in terms if term in f"{name_blob} {col_blob}")
        if hits == 0:
            continue
        score = hits - (2 if (t.row_count or 0) == 0 else 0)
        t._score = float(score)
        scored.append((score, t))
    scored.sort(key=lambda x: (-x[0], -(x[1].row_count or 0)))
    tables = _dedupe_upload_duplicates([t for _, t in scored])
    return _serialise(tables[:limit])


def _dedupe_upload_duplicates(tables: List[Any]) -> List[Any]:
    """Collapse re-uploads of the same file to a single table.

    When a user re-uploads the same file three times, we get
    three tables: <name>_<8 hex>, <name>_<8 hex>, <name>_<8 hex>.
    They have the same columns and (usually) the same rows. If we hand
    every copy to the LLM, it writes UNION ALL across all three, which
    duplicates every row. So we group by (datasource, upload_base_name)
    and keep the richest one: most rows first, then most recent.

    Non-upload tables are passed through untouched.
    """
    seen_groups: Dict[tuple, Any] = {}
    kept: List[Any] = []
    for t in tables:
        base = _upload_base_name(t.schema_name, t.table_name)
        if base is None:
            kept.append(t)
            continue
        group_key = (t.datasource_id, base)
        prev = seen_groups.get(group_key)
        if prev is None:
            seen_groups[group_key] = t
            kept.append(t)
            continue
        # Pick the richer / newer table as the group's representative.
        prev_rows = prev.row_count or 0
        this_rows = t.row_count or 0
        if (this_rows, t.created_at) > (prev_rows, prev.created_at):
            # Replace the previously-kept representative in-place so the
            # original ordering by score is preserved.
            kept[kept.index(prev)] = t
            seen_groups[group_key] = t
    return kept


def _serialise(tables) -> List[Dict[str, Any]]:
    return [{
        "table_id": t.id,
        "datasource_id": str(t.datasource_id),
        "datasource_name": t.datasource.name,
        "schema": t.schema_name,
        "table": t.table_name,
        "description": t.description,
        "row_count": t.row_count,
        "intelligence": t.intelligence,
        "score": getattr(t, "_score", None),
    } for t in tables]
