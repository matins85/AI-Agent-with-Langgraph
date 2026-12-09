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
    subjects: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Tables relevant to the question (see find_tables_and_concepts)."""
    return find_tables_and_concepts(query, datasource_ids, limit, user_id, subjects)[0]


def find_tables_and_concepts(
    query: str,
    datasource_ids: Optional[List[str]] = None,
    limit: int = 5,
    user_id: Optional[int] = None,
    subjects: Optional[List[str]] = None,
    ideas: Optional[List[str]] = None,
):
    """Returns (tables, concept_map).

    Tables are found by meaning (question + each subject). Each idea in
    the question (subjects, conditions, what to calculate) is also matched
    against COLUMN fingerprints — built from column names, meanings and
    real values — so an idea finds the column that holds it even when the
    column is named differently. Tables holding the best column matches
    are pulled in, and the concept map tells the query writer where each
    idea most likely lives.
    """
    # Details of the table matching:
    # Semantic table discovery.
    #
    # Uses pgvector cosine similarity against the `embedding` field on
    # SchemaTable, which was populated by the schema sync job from
    # `table_name + description + column_names`. Falls back to keyword
    # matching when no embeddings are populated yet (first-time setup).
    #
    # Score signals layered on top of similarity:
    # - row-count tiebreaker (empty tables aren't what the user means)
    #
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

    # Tables are matched by meaning (embedding). Tables that have no
    # embedding yet (new source still syncing, or embedding failed) are
    # matched by words instead and still compete — they must never be
    # invisible. Missing embeddings are queued for repair.
    import logging as _logging
    _log = _logging.getLogger(__name__)
    scored: List[Any] = []
    concept_map: List[Dict[str, Any]] = []
    embedded = qs.filter(embedding__isnull=False)
    if embedded.exists():
        try:
            from agents.llm_factory import get_embedding_model
            # One search for the whole question plus one per thing it
            # mentions, embedded in a single request. Each mentioned thing
            # is guaranteed its best tables, so a question that ties several
            # kinds of records together doesn't lose the less obvious ones.
            queries = [query] + [x for x in (subjects or []) if x and x != query][:6]
            emb = get_embedding_model()
            vecs = _embed_with_retry(emb, queries)
            best: Dict[int, Any] = {}
            guaranteed: List[int] = []
            for qi, qvec in enumerate(vecs):
                hits = list(embedded.annotate(distance=CosineDistance("embedding", qvec))
                            .order_by("distance")[: limit * 3])
                for rank, t in enumerate(hits):
                    score = 1.0 - float(t.distance)
                    if (t.row_count or 0) == 0:
                        score -= 0.05   # empty tables are rarely what's meant
                    if t.id not in best or score > best[t.id]._score:
                        t._score = round(score, 4)
                        best[t.id] = t
                    if qi > 0 and rank < 2 and t.id not in guaranteed:
                        guaranteed.append(t.id)
            # Concept search is extra: if it fails, keep the table matches.
            try:
                concept_map = _match_ideas_to_columns(
                    emb, list(dict.fromkeys([x for x in (subjects or []) + (ideas or []) if x]))[:10]
                    or [query], qs, best, guaranteed)
            except Exception:
                _log.warning("Concept search failed; continuing with table matches", exc_info=True)
                from agents.trace import note
                note("concept search FAILED - continued without it")
            scored = [(t._score, t) for t in best.values()]
            # Make sure each subject's top tables survive the cut below.
            for t_id in guaranteed:
                if t_id in best:
                    best[t_id]._guaranteed = True
        except Exception as exc:
            _log.warning("Semantic table search failed; using word matching", exc_info=True)
            from agents.trace import note
            note(f"table search: meaning search FAILED ({type(exc).__name__}) - fell back to word matching")
            embedded = qs.none()

    missing = qs.filter(embedding__isnull=True) if scored else qs
    missing_list = list(missing[:500])
    if missing_list:
        _queue_embedding_repair([t.datasource_id for t in missing_list if t.embedding is None])
        terms = {w for w in re.findall(r"\w+", " ".join([query] + list(subjects or [])).lower())
                 if len(w) > 2}
        if terms:
            for t in missing_list:
                blob = " ".join([t.table_name, t.description or ""]
                                + [c.name for c in t.columns.all()]
                                + [c.description or "" for c in t.columns.all()]).lower()
                words = set(re.findall(r"\w+", blob.replace("_", " "))) | set(re.findall(r"\w+", blob))
                hits = len(terms & words)
                if hits == 0:
                    continue
                # Scale to the same 0..1 range as similarity so both kinds compete.
                score = 0.35 + 0.5 * hits / len(terms)
                if (t.row_count or 0) == 0:
                    score -= 0.05
                t._score = round(score, 4)
                scored.append((score, t))

    scored.sort(key=lambda x: (-x[0], -(x[1].row_count or 0)))
    ordered = _dedupe_upload_duplicates([t for _, t in scored])
    keep = [t for t in ordered if getattr(t, "_guaranteed", False)][:limit]
    for t in ordered:
        if len(keep) >= limit:
            break
        if t not in keep:
            keep.append(t)
    keep.sort(key=lambda t: -(t._score or 0))
    bridges = _bridge_tables(keep, qs)
    keep += bridges
    try:
        from agents.trace import note
        note("tables: " + ", ".join(f"{t.table_name}({getattr(t, '_score', '?')})" for t in keep[:8])
             + (f" +bridges {[b.table_name for b in bridges]}" if bridges else ""))
        if not embedded.exists() and scored:
            note("tables found by WORD MATCHING only (no meaning fingerprints used)")
    except Exception:
        pass
    return _serialise(keep), concept_map


def _match_ideas_to_columns(emb, ideas: List[str], tables_qs, best: Dict[int, Any],
                            guaranteed: List[int]) -> List[Dict[str, Any]]:
    """Match each idea to column fingerprints. Adds the matched columns'
    tables to `best` (and guarantees the top one per idea)."""
    from django.conf import settings
    from datasources.models import SchemaColumn
    from datasources.value_hints import known_values
    from pgvector.django import CosineDistance
    per_idea = int(getattr(settings, "COLUMN_MATCHES_PER_IDEA", 4))
    floor = float(getattr(settings, "COLUMN_MATCH_MIN_SIMILARITY", 0.3))
    spread = float(getattr(settings, "COLUMN_MATCH_SPREAD", 0.12))
    cols_qs = SchemaColumn.objects.filter(table__in=tables_qs, embedding__isnull=False) \
        .select_related("table")
    if not ideas or not cols_qs.exists():
        return []
    vecs = _embed_with_retry(emb, ideas)
    concept_map = []
    for idea, v in zip(ideas, vecs):
        hits = list(cols_qs.annotate(distance=CosineDistance("embedding", v))
                    .order_by("distance")[:per_idea])
        if not hits:
            continue
        top = 1.0 - float(hits[0].distance)
        matches = []
        for rank, c in enumerate(hits):
            sim = 1.0 - float(c.distance)
            if sim < floor or sim < top - spread:
                continue
            t = c.table
            matches.append({
                "table_id": t.id, "schema": t.schema_name, "table": t.table_name,
                "column": c.name, "score": round(sim, 3),
                "values": known_values(c)[:8],
                "meaning": (c.description or "")[:100],
            })
            if t.id not in best or sim > getattr(best[t.id], "_score", 0):
                t._score = round(sim, 4)
                best[t.id] = t
            if rank == 0 and t.id not in guaranteed:
                guaranteed.append(t.id)
        if matches:
            concept_map.append({"idea": idea, "matches": matches})
    return concept_map


def _embed_with_retry(emb, texts: List[str]):
    """Embed texts; one retry after a short pause, because a busy local
    embedding model (e.g. during enrichment) fails transiently and the
    fallback (word matching) gives very different tables."""
    import time
    for attempt in range(2):
        try:
            return emb.embed_documents(texts) if len(texts) > 1 else [emb.embed_query(texts[0])]
        except Exception:
            if attempt == 1:
                raise
            time.sleep(1.5)


def _bridge_tables(selected: List[Any], qs, max_add: int = 2) -> List[Any]:
    """Tables that connect two or more of the selected tables (verified
    links), so a query can join them even if the question never names
    the table in between."""
    try:
        from collections import Counter
        from datasources.relationships import linked_table_ids
        chosen = {t.id for t in selected}
        counts = Counter()
        for t in selected:
            for other in set(linked_table_ids(t.intelligence or {})):
                if other not in chosen:
                    counts[other] += 1
        ids = [i for i, n in counts.most_common() if n >= 2][:max_add]
        if not ids:
            return []
        bridges = list(qs.filter(id__in=ids))
        for b in bridges:
            b._score = round(min((t._score or 0) for t in selected) - 0.01, 4)
        return bridges
    except Exception:
        return []


def _queue_embedding_repair(datasource_ids) -> None:
    """Ask the background worker to embed tables that have no embedding.
    At most once every few minutes per source."""
    try:
        from django.core.cache import cache
        from datasources.tasks import embed_missing_tables
        for ds_id in set(str(d) for d in datasource_ids):
            if cache.add(f"embed-repair:{ds_id}", 1, timeout=300):
                embed_missing_tables.delay(ds_id)
    except Exception:
        pass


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
