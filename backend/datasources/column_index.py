"""Meaning fingerprints for tables and columns.

A column's fingerprint is built from its name, its table, the meaning
written by schema enrichment, and real example values. That lets an idea
in a question ("creator category", "auction success") find the column
that holds it even when the column is named something else — the match
can come from the meaning or from the values themselves.

Nothing here knows any domain words; it only arranges the schema's own
names, descriptions and values into text to embed.
"""
from __future__ import annotations

import logging
from typing import Iterable, List

from django.conf import settings

logger = logging.getLogger(__name__)


def _human(name: str) -> str:
    from .relationships import name_parts
    return " ".join(name_parts(name)) or name


def column_profile(col, table) -> str:
    from .value_hints import known_values
    vals = known_values(col)[: int(getattr(settings, "COLUMN_PROFILE_VALUES", 12))]
    parts = [f"{_human(col.name)} ({col.name}) in {_human(table.table_name)}."]
    if (col.description or "").strip():
        parts.append(f"Meaning: {col.description.strip()}.")
    if (table.description or "").strip():
        parts.append(f"Table holds: {table.description.strip()[:160]}.")
    parts.append(f"Type: {col.data_type}.")
    if vals:
        parts.append("Example values: " + ", ".join(str(v)[:40] for v in vals) + ".")
    return " ".join(parts)


def table_profile(table) -> str:
    """Table fingerprint text: name, description, and each column with its
    meaning and a few real values (not just column names)."""
    from .value_hints import known_values
    per_col = int(getattr(settings, "TABLE_PROFILE_VALUES_PER_COLUMN", 3))
    lines = [f"Table {_human(table.table_name)} ({table.table_name})."]
    if (table.description or "").strip():
        lines.append(f"Description: {table.description.strip()}.")
    cols = []
    for c in table.columns.all():
        bit = _human(c.name)
        if (c.description or "").strip():
            bit += f" — {c.description.strip()[:80]}"
        vals = known_values(c)[:per_col]
        if vals:
            bit += " [" + ", ".join(str(v)[:30] for v in vals) + "]"
        cols.append(bit)
    lines.append("Columns: " + "; ".join(cols) + ".")
    return " ".join(lines)[:6000]


def embed_table(table) -> None:
    from agents.llm_factory import get_embedding_model
    table.embedding = get_embedding_model().embed_query(table_profile(table))
    type(table).objects.filter(pk=table.pk).update(embedding=table.embedding)


def index_columns(tables: Iterable, force: bool = False) -> int:
    """Embed columns of these tables that have no fingerprint (or all, with
    force), in batches."""
    from agents.llm_factory import get_embedding_model
    from .models import SchemaColumn
    batch = int(getattr(settings, "COLUMN_INDEX_BATCH", 64))
    todo = []
    for t in tables:
        cols = t.columns.all() if force else t.columns.filter(embedding__isnull=True)
        todo.extend((c, t) for c in cols)
    if not todo:
        return 0
    emb = get_embedding_model()
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        try:
            vecs = emb.embed_documents([column_profile(c, t) for c, t in chunk])
        except Exception:
            logger.warning("Column fingerprinting failed for a batch", exc_info=True)
            continue
        for (c, _), v in zip(chunk, vecs):
            c.embedding = v
        SchemaColumn.objects.bulk_update([c for c, _ in chunk], ["embedding"])
        done += len(chunk)
    return done


def refresh_table(table) -> None:
    """After a table's meanings change: new table fingerprint, and new
    column fingerprints (old ones no longer describe the column)."""
    try:
        embed_table(table)
    except Exception:
        logger.warning("Table fingerprint failed for %s", table.table_name, exc_info=True)
    table.columns.update(embedding=None)
    index_columns([table])


def tables_missing_fingerprints(qs) -> List:
    from django.db.models import Q
    return list(qs.filter(Q(embedding__isnull=True) | Q(columns__embedding__isnull=True)).distinct())
