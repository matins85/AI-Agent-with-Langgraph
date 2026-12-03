"""
Tabular ingest — Excel/CSV uploads go into Postgres as real tables so
the SQL agent can query them exactly like any connected datasource.

Flow:
    file (.xlsx/.xls/.csv)
        → pandas DataFrame (type inference)
        → CREATE TABLE in uploads.<slug>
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

logger = logging.getLogger(__name__)

UPLOADS_SCHEMA = "uploads"


def _slug(name: str) -> str:
    """Make a safe Postgres identifier out of a filename / column name."""
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "col_" + s
    return s[:50]


def _dtype_to_pg(series: pd.Series) -> str:
    dt = series.dtype
    if pd.api.types.is_bool_dtype(dt):     return "BOOLEAN"
    if pd.api.types.is_integer_dtype(dt):  return "BIGINT"
    if pd.api.types.is_float_dtype(dt):    return "DOUBLE PRECISION"
    if pd.api.types.is_datetime64_any_dtype(dt): return "TIMESTAMP"
    # Fallback for strings / mixed / object dtype
    return "TEXT"


def _read_with_smart_header(reader, **kwargs) -> pd.DataFrame:
    """Try header=0, and if most columns come out as 'Unnamed: N' (meaning
    the first row was blank and the real headers are below), scan the
    first 10 rows for one that looks like a header row and use it."""
    df = reader(**kwargs)
    unnamed = sum(1 for c in df.columns if str(c).startswith("Unnamed"))
    if unnamed > len(df.columns) / 2:
        # Re-read raw and find the header row
        raw = reader(header=None, **kwargs)
        for i in range(min(10, len(raw))):
            row = raw.iloc[i]
            # Header candidate: all values are non-null strings, no numeric types
            non_null = row.dropna()
            if len(non_null) >= len(row) * 0.7 and all(
                isinstance(v, str) and v.strip() for v in non_null
            ):
                df = reader(header=i, **kwargs)
                break
    return df


def _read_excel_best_sheet(path: str, engine: str) -> pd.DataFrame:
    """Read an Excel file that may have several sheets. We load every
    sheet and keep the one with the most data rows — the common case
    where sheet 1 is a cover/summary/notes page and the real table is on
    a later sheet would otherwise silently lose all the data. Logs how
    many sheets were found so multi-sheet files are visible in the log."""
    all_sheets = pd.read_excel(path, sheet_name=None, engine=engine, header=None)
    if not all_sheets:
        raise ValueError("Excel file has no sheets.")
    if len(all_sheets) > 1:
        logger.info("Excel has %d sheets (%s) — using the largest.",
                    len(all_sheets), ", ".join(list(all_sheets)[:8]))
    # Pick the sheet with the most non-empty rows.
    best_name = max(
        all_sheets,
        key=lambda nm: all_sheets[nm].dropna(how="all").shape[0],
    )
    # Re-read that one sheet WITH smart header detection.
    return _read_with_smart_header(
        pd.read_excel, io=path, engine=engine, sheet_name=best_name,
    )


def _load_frame(path: str, mime: str) -> pd.DataFrame:
    suffix = Path(path).suffix.lower()
    if suffix in {".xlsx", ".xlsm"} or "spreadsheet" in (mime or ""):
        return _read_excel_best_sheet(path, engine="openpyxl")
    if suffix == ".xls":
        return _read_excel_best_sheet(path, engine="xlrd")
    if suffix == ".csv" or "csv" in (mime or ""):
        return _read_with_smart_header(pd.read_csv, filepath_or_buffer=path)
    if suffix == ".tsv":
        return _read_with_smart_header(pd.read_csv, filepath_or_buffer=path, sep="\t")
    if suffix == ".parquet":
        return pd.read_parquet(path)
    if suffix == ".json":
        # Smart JSON: tabular if it's a list of flat objects.
        import json as _json
        with open(path, encoding="utf-8") as f:
            data = _json.load(f)
        if isinstance(data, list) and data and isinstance(data[0], dict) and \
                all(isinstance(v, (str, int, float, bool, type(None)))
                    for v in data[0].values()):
            return pd.DataFrame(data)
        raise ValueError("JSON isn't a flat list-of-objects; use vector RAG")
    raise ValueError(f"tabular_ingest doesn't handle {suffix}")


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


def _compute_column_stats(df: pd.DataFrame, col: str) -> Dict[str, Any]:
    """Per-column stats that make the SQL agent data-aware: how many
    distinct values, how often it's null, example values, and the range
    for numbers. Without this the agent knows a column EXISTS but has no
    idea what's IN it — so it can't filter on real values."""
    s = df[col]
    n = len(s)
    non_null = s.dropna()
    stats: Dict[str, Any] = {
        "null_count": int(n - len(non_null)),
        "null_percentage": round((n - len(non_null)) / n * 100, 1) if n else 0.0,
        "distinct_count": int(non_null.nunique()),
    }
    # Example values — the single most useful signal. Show up to 8 of the
    # most common actual values so the model learns "this column holds values like X, Y, Z"
    # and can filter correctly.
    try:
        top = non_null.value_counts().head(8).index.tolist()
        stats["sample_values"] = [_json_safe(v) for v in top]
    except Exception:
        pass
    # Numeric range helps with "greater than", "between", "highest".
    if pd.api.types.is_numeric_dtype(s) and len(non_null):
        try:
            stats["min"] = float(non_null.min())
            stats["max"] = float(non_null.max())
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
    """Load the document's file into a Postgres table + register schema.

    Returns a summary dict the caller can store on the Document row.
    """
    df = _load_frame(document.file.path, document.mime_type)
    if df.empty:
        raise ValueError("Spreadsheet is empty.")

    # Normalise column names and drop entirely-empty columns
    df = df.dropna(axis=1, how="all")
    original_cols = list(df.columns)
    df.columns = [_slug(str(c)) for c in df.columns]
    # Deduplicate collisions ("foo", "foo" → "foo", "foo_2")
    seen: Dict[str, int] = {}
    new_cols: List[str] = []
    for c in df.columns:
        n = seen.get(c, 0) + 1
        seen[c] = n
        new_cols.append(c if n == 1 else f"{c}_{n}")
    df.columns = new_cols

    # One stable table per document: filename slug + the document's own id.
    # Re-processing the same document replaces its table instead of adding
    # another copy with a new random suffix.
    base = _slug(Path(document.title).stem) or "upload"
    doc_key = uuid.UUID(str(document.id)).hex[:8]
    table = f"{base}_{doc_key}"
    columns = [(c, _dtype_to_pg(df[c])) for c in df.columns]
    source_hash = _file_hash(document.file.path)

    replaced = _drop_previous_copies(document, table, source_hash)

    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{UPLOADS_SCHEMA}"')
        cur.execute(f'DROP TABLE IF EXISTS "{UPLOADS_SCHEMA}"."{table}"')
        col_sql = ", ".join(f'"{n}" {t}' for n, t in columns)
        cur.execute(
            f'CREATE TABLE "{UPLOADS_SCHEMA}"."{table}" '
            f'(_row_id BIGSERIAL PRIMARY KEY, {col_sql})'
        )

        # Bulk insert in batches of 500 so a huge file doesn't blow the
        # single-statement size limit or hold the lock too long.
        records = df.where(pd.notnull(df), None).to_dict("records")
        placeholders = ", ".join(["%s"] * len(df.columns))
        col_list = ", ".join('"' + n + '"' for n, _ in columns)
        insert_sql = (
            f'INSERT INTO "{UPLOADS_SCHEMA}"."{table}" '
            f'({col_list}) VALUES ({placeholders})'
        )
        batch: List[Tuple] = []
        for rec in records:
            batch.append(tuple(rec.get(c) for c in df.columns))
            if len(batch) >= 500:
                cur.executemany(insert_sql, batch)
                batch.clear()
        if batch:
            cur.executemany(insert_sql, batch)

    # Compute data-awareness: sample rows + per-column stats. This is what
    # lets the agent actually answer questions about the data's CONTENT,
    # not just its column names.
    sample_rows = _sample_rows(df)
    col_stats = {c: _compute_column_stats(df, c) for c in df.columns}

    # Register the table with Schema Intelligence so the SQL agent
    # discovers it on its next relevant-tables scan.
    _register_schema(document, table, original_cols, columns, len(df),
                     sample_rows=sample_rows, col_stats=col_stats,
                     source_hash=source_hash)

    return {
        "schema": UPLOADS_SCHEMA,
        "table": table,
        "columns": [{"original": o, "sql_name": n, "type": t}
                    for o, (n, t) in zip(original_cols, columns)],
        "row_count": int(len(df)),
        "replaced": replaced,
    }


def _register_schema(document, table_name: str, original_cols: List[str],
                     columns: List[Tuple[str, str]], row_count: int,
                     sample_rows: List[Dict[str, Any]] | None = None,
                     col_stats: Dict[str, Dict[str, Any]] | None = None,
                     source_hash: str = ""):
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
            f"({row_count:,} rows). Original column headers: "
            f"{', '.join(original_cols[:10])}"
            + (" …" if len(original_cols) > 10 else "")
        ),
        # Store sample rows in intelligence so the SQL prompt can show the
        # model what the data actually looks like.
        intelligence={"sample_rows": sample_rows or [],
                      "document_id": str(document.id),
                      "source_hash": source_hash,
                      # Placeholder text above: enrichment should replace it.
                      "description_source": "placeholder"},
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
            statistics={**col_stats.get(sql_name, {}), "original_header": str(original)},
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


def _drop_previous_copies(document, new_table: str, source_hash: str) -> List[str]:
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
        if st.table_name != new_table:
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
