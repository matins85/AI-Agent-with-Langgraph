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


def _load_frame(path: str, mime: str) -> pd.DataFrame:
    suffix = Path(path).suffix.lower()
    if suffix in {".xlsx", ".xlsm"} or "spreadsheet" in (mime or ""):
        return _read_with_smart_header(pd.read_excel, io=path, engine="openpyxl")
    if suffix == ".xls":
        return _read_with_smart_header(pd.read_excel, io=path, engine="xlrd")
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

    # Build a unique table name: filename slug + 8-char suffix
    base = _slug(Path(document.title).stem) or "upload"
    table = f"{base}_{uuid.uuid4().hex[:8]}"
    columns = [(c, _dtype_to_pg(df[c])) for c in df.columns]

    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{UPLOADS_SCHEMA}"')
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

    # Register the table with Schema Intelligence so the SQL agent
    # discovers it on its next relevant-tables scan.
    _register_schema(document, table, original_cols, columns, len(df))

    return {
        "schema": UPLOADS_SCHEMA,
        "table": table,
        "columns": [{"original": o, "sql_name": n, "type": t}
                    for o, (n, t) in zip(original_cols, columns)],
        "row_count": int(len(df)),
    }


def _register_schema(document, table_name: str, original_cols: List[str],
                     columns: List[Tuple[str, str]], row_count: int) -> None:
    """Create the SchemaTable + SchemaColumn rows the agent uses to
    find relevant tables. Points at the app's own Postgres via a
    special DataSource row that we create once and reuse."""
    from datasources.models import DataSource, DataSourceType, SchemaTable, SchemaColumn
    from django.conf import settings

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
        },
    )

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
        row_count=row_count,
        last_synced=timezone.now(),
    )
    for (sql_name, pg_type), original in zip(columns, original_cols):
        SchemaColumn.objects.create(
            table=tbl,
            name=sql_name,
            data_type=pg_type,
            description=f"Original header: \"{original}\"",
            is_nullable=True,
        )
