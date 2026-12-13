"""
Tabular ingest — Excel/CSV uploads go into Postgres as real tables so
the SQL agent can query them exactly like any connected datasource.

Flow:
    file (.xlsx/.xls/.csv/.tsv/.json/.parquet)
        → sheet_reader: every sheet holding a table → clean headers + types
        → CREATE TABLE in uploads.<slug> (one per sheet)
        → bulk INSERT
        → register SchemaTable so the agent discovers it
        → mark Document.status = "ready" with a pointer to the table

The table lives in the app's own Postgres under the `uploads` schema
(created on first use). No user data touches their connected production
DB unless they explicitly point there.
"""
from __future__ import annotations
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
from django.db import connection, transaction
from django.utils import timezone

from common.jsonsafe import to_json_safe

logger = logging.getLogger(__name__)

UPLOADS_SCHEMA = "uploads"


def _slug(name: str) -> str:
    """Make a safe Postgres identifier out of a filename / column name."""
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "col_" + s
    return s[:50]


def is_tabular_candidate(path: str) -> bool:
    """Quick suffix check without opening the file."""
    s = Path(path).suffix.lower()
    if s in {".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".parquet"}:
        return True
    if s == ".json":
        # Peek at the first non-whitespace char
        try:
            with open(path, encoding="utf-8") as f:
                head = f.read(2048).lstrip()
            return head.startswith("[")  # list → candidate for tabular
        except Exception:
            return False
    return False


def _compute_column_stats(df: pd.DataFrame, col: str, pg_type: str = "") -> Dict[str, Any]:
    """Per-column stats that make the SQL agent data-aware: how many
    distinct values, how often it's empty, example values, and the range
    for numbers and dates. Without this the agent knows a column EXISTS
    but has no idea what's IN it — so it can't filter on real values."""
    s = df[col]
    n = len(s)
    non_null = s.dropna()
    stats: Dict[str, Any] = {
        "null_count": int(n - len(non_null)),
        "null_percentage": round((n - len(non_null)) / n * 100, 1) if n else 0.0,
    }
    try:
        stats["distinct_count"] = int(non_null.nunique())
        # The most common actual values: "this column holds values like X, Y, Z".
        top = non_null.value_counts().head(8).index.tolist()
        stats["sample_values"] = [_json_safe(v) for v in top]
    except Exception:
        pass
    if len(non_null) and pg_type in ("BIGINT", "NUMERIC", "DOUBLE PRECISION",
                                     "DATE", "TIMESTAMP", "TIMESTAMPTZ", "TIME"):
        try:
            stats["min"] = _json_safe(min(non_null))
            stats["max"] = _json_safe(max(non_null))
        except Exception:
            pass
    return stats


def _json_safe(v: Any) -> Any:
    """Convert a pandas/numpy cell to something JSON can hold. NaN/NaT in
    a float column survive a .where(..., None) because a float column
    can't store None — so we convert explicitly here. NaN in JSON would
    crash Postgres' jsonb parser (the 'Token NaN is invalid' error)."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, str):
        return v[:80]
    # Normalise numpy scalar types to native Python for clean JSON.
    if hasattr(v, "item"):
        try:
            return v.item()
        except Exception:
            return str(v)
    return v


def _sample_rows(df: pd.DataFrame, limit: int = 5) -> List[Dict[str, Any]]:
    """First few rows as plain dicts — shows the model the real shape of
    the data so it writes correct queries instead of guessing."""
    head = df.head(limit)
    rows = []
    for _, r in head.iterrows():
        rows.append({c: _json_safe(v) for c, v in r.items()})
    return rows


def ingest_tabular(document) -> Dict[str, Any]:
    """Load the document's file into Postgres table(s) + register schema.

    Every sheet that holds a table becomes its own table (see
    sheet_reader for how headers, names and types are decided — from the
    sheet's structure and the values' shapes, never from words).
    Returns a summary dict the caller can store on the Document row."""
    from .sheet_reader import read_grids, table_from_grid, build_table

    found = []
    for sheet, grid in read_grids(document.file.path, document.mime_type):
        t = table_from_grid(grid)
        if t:
            found.append((sheet, *t))
    if not found:
        raise ValueError("No table was found in this file: it is empty, or holds only "
                         "headers, a title or notes.")

    base = _slug(Path(document.title).stem)[:30].rstrip("_")
    if base.startswith("col_") and len(base) <= 4:
        base = "upload"
    doc_key = uuid.UUID(str(document.id)).hex[:8]
    multi = len(found) > 1
    planned, used = [], set()
    for i, (sheet, _, _) in enumerate(found, 1):
        part = (_slug(sheet)[:20].rstrip("_") if sheet else "") or f"sheet{i}"
        name = f"{base}_{part}_{doc_key}" if multi else f"{base}_{doc_key}"
        while name in used:
            name = f"{base}_{part}{i}_{doc_key}"
        used.add(name)
        planned.append(name)

    source_hash = _file_hash(document.file.path)
    replaced = _drop_previous_copies(document, set(planned), source_hash)

    results = []
    for (sheet, headers, rows), table in zip(found, planned):
        originals, names, types, tuples, frame = build_table(headers, rows)
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{UPLOADS_SCHEMA}"')
            cur.execute(f'DROP TABLE IF EXISTS "{UPLOADS_SCHEMA}"."{table}"')
            col_sql = ", ".join(f'"{n}" {t}' for n, t in zip(names, types))
            cur.execute(f'CREATE TABLE "{UPLOADS_SCHEMA}"."{table}" '
                        f'(_row_id BIGSERIAL PRIMARY KEY, {col_sql})')
            placeholders = ", ".join(
                "%s::jsonb" if t == "JSONB" else "%s" for t in types)
            col_list = ", ".join(f'"{n}"' for n in names)
            insert_sql = (f'INSERT INTO "{UPLOADS_SCHEMA}"."{table}" '
                          f'({col_list}) VALUES ({placeholders})')
            # Batches keep each statement small for big files.
            for start in range(0, len(tuples), 500):
                cur.executemany(insert_sql, tuples[start:start + 500])

        columns = list(zip(names, types))
        _register_schema(document, table, originals, columns, len(tuples),
                         sample_rows=_sample_rows(frame),
                         col_stats={n: _compute_column_stats(frame, n, t) for n, t in columns},
                         source_hash=source_hash, sheet_name=sheet if multi else "")
        results.append({"schema": UPLOADS_SCHEMA, "table": table, "sheet": sheet,
                        "row_count": len(tuples),
                        "columns": [{"original": o, "sql_name": n, "type": t}
                                    for o, (n, t) in zip(originals, columns)]})

    main = max(results, key=lambda r: r["row_count"])
    return {**main, "tables": results,
            "row_count": sum(r["row_count"] for r in results), "replaced": replaced}


def _register_schema(document, table_name: str, original_cols: List[str],
                     columns: List[Tuple[str, str]], row_count: int,
                     sample_rows: List[Dict[str, Any]] | None = None,
                     col_stats: Dict[str, Dict[str, Any]] | None = None,
                     source_hash: str = "", sheet_name: str = ""):
    """Create the SchemaTable + SchemaColumn rows the agent uses to
    find relevant tables. Points at the app's own Postgres via a
    special DataSource row that we create once and reuse."""
    from datasources.models import DataSource, DataSourceType, SchemaTable, SchemaColumn
    from django.conf import settings

    ds = uploads_datasource()
    if ds is None:
        ds, _ = DataSource.objects.get_or_create(
        name="Uploaded Spreadsheets",
        defaults={
            "type": DataSourceType.POSTGRES,
            "description": "Auto-generated tables from uploaded Excel/CSV files.",
            "host": settings.DATABASES["default"]["HOST"],
            "port": int(settings.DATABASES["default"]["PORT"] or 5432),
            "database_name": settings.DATABASES["default"]["NAME"],
            "username": settings.DATABASES["default"]["USER"],
            "password": settings.DATABASES["default"]["PASSWORD"],
            "is_active": True,
            "last_connection_status": "ok",
            "extra_options": {"include_schemas": [UPLOADS_SCHEMA],
                              "is_uploads_store": True},
        },
        )
    _ensure_uploads_scope(ds)
    # Remove any stale registration under this exact name before re-adding.
    SchemaTable.objects.filter(datasource=ds, schema_name=UPLOADS_SCHEMA,
                               table_name=table_name).delete()

    # Pre-compute the semantic embedding so find_relevant_tables finds
    # this table immediately, without waiting for the periodic sync.
    embedding = None
    try:
        from agents.llm_factory import get_embedding_model
        cols = ", ".join(c[0] for c in columns)
        text = (
            f"Table {table_name}. "
            f"Description: imported spreadsheet \"{document.title}\". "
            f"Columns: {cols}."
        )
        embedding = get_embedding_model().embed_query(text)
    except Exception:
        pass

    tbl = SchemaTable.objects.create(
        embedding=embedding,
        datasource=ds,
        schema_name=UPLOADS_SCHEMA,
        table_name=table_name,
        description=(
            f"From uploaded file \"{document.title}\" "
            + (f"(sheet \"{sheet_name}\") " if sheet_name else "")
            +
            f"({row_count:,} rows). Original column headers: "
            f"{', '.join(original_cols[:10])}"
            + (" …" if len(original_cols) > 10 else "")
        ),
        # Store sample rows in intelligence so the SQL prompt can show the
        # model what the data actually looks like.
        # Spreadsheet values (dates, numpy numbers, empty cells) are made
        # JSON-safe first, or saving fails.
        intelligence=to_json_safe({"sample_rows": sample_rows or [],
                      "document_id": str(document.id),
                      "source_hash": source_hash,
                      # Placeholder text above: enrichment should replace it.
                      "description_source": "placeholder"}),
        row_count=row_count,
        last_synced=timezone.now(),
    )
    col_stats = col_stats or {}
    for (sql_name, pg_type), original in zip(columns, original_cols):
        SchemaColumn.objects.create(
            table=tbl,
            name=sql_name,
            data_type=pg_type,
            # Left empty so schema enrichment writes a real meaning here.
            description="",
            is_nullable=True,
            # Per-column stats (sample values, distinct count, range) so
            # the agent knows what values live in each column.
            statistics=to_json_safe({**col_stats.get(sql_name, {}),
                                     "original_header": str(original)}),
        )
    return tbl


# ----------------------------------------------------------------------
# Keeping exactly one table per uploaded file
# ----------------------------------------------------------------------
def _file_hash(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def uploads_datasource():
    """The DataSource that points at upload tables, found by the flag we
    store on it (falls back to the legacy row created before the flag)."""
    from datasources.models import DataSource
    ds = DataSource.objects.filter(extra_options__is_uploads_store=True).first()
    if ds:
        return ds
    from datasources.models import SchemaTable
    st = SchemaTable.objects.filter(schema_name=UPLOADS_SCHEMA).select_related("datasource").first()
    return st.datasource if st else None


def _ensure_uploads_scope(ds) -> None:
    """Limit the uploads source to the uploads schema, so syncing it never
    exposes the app's own internal tables (users, chats, settings)."""
    opts = dict(ds.extra_options or {})
    if opts.get("include_schemas") != [UPLOADS_SCHEMA] or not opts.get("is_uploads_store"):
        opts["include_schemas"] = [UPLOADS_SCHEMA]
        opts["is_uploads_store"] = True
        ds.extra_options = opts
        ds.save(update_fields=["extra_options"])


def drop_upload_table(table_name: str) -> None:
    """Drop a physical upload table and its Schema Intelligence entry."""
    from datasources.models import SchemaTable
    with connection.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS "{UPLOADS_SCHEMA}"."{table_name}"')
    SchemaTable.objects.filter(schema_name=UPLOADS_SCHEMA, table_name=table_name).delete()


def _drop_previous_copies(document, new_tables, source_hash: str) -> List[str]:
    """Before importing, remove tables that are copies of this upload:
    an earlier import of this same document, or an earlier upload of the
    exact same file contents (same bytes). Different files that only share
    a name are left alone."""
    from datasources.models import SchemaTable
    from django.db.models import Q
    q = Q(intelligence__document_id=str(document.id))
    if source_hash:
        q |= Q(intelligence__source_hash=source_hash)
    dropped = []
    for st in SchemaTable.objects.filter(Q(schema_name=UPLOADS_SCHEMA) & q):
        if st.table_name not in new_tables:
            drop_upload_table(st.table_name)
            dropped.append(st.table_name)
    if dropped:
        logger.info("Replaced earlier copies of %s: %s", document.title, dropped)
    return dropped


def drop_tables_for_document(document) -> List[str]:
    """Called when a document is deleted: remove the table(s) it created."""
    from datasources.models import SchemaTable
    names = list(SchemaTable.objects.filter(
        schema_name=UPLOADS_SCHEMA,
        intelligence__document_id=str(document.id),
    ).values_list("table_name", flat=True))
    for n in names:
        drop_upload_table(n)
    return names
