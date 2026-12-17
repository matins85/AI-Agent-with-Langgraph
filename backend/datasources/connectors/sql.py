"""SQLAlchemy-based connector for Postgres, MySQL, SQLite, MSSQL."""
from __future__ import annotations
import warnings
from typing import Tuple, Any, Dict, List, Optional
from urllib.parse import quote_plus

import logging
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SAWarning, SQLAlchemyError
from sqlalchemy.sql import sqltypes

logger = logging.getLogger(__name__)

from datasources.models import DataSource, DataSourceType
from .base import BaseConnector


# ---------------------------------------------------------------------
# Teach SQLAlchemy about the pgvector `vector` type.
#
# When a Postgres datasource has a column of type `vector` (either our
# own documents_documentchunk.embedding, or something the user built in
# their own DB with pgvector), SQLAlchemy's inspector logs:
#     SAWarning: Did not recognize type 'vector' of column 'embedding'
# every time the schema sync runs — one line per column, per table, per
# sync. That's a lot of noise.
#
# Fix: register pgvector's `Vector` under the Postgres dialect's
# ischema_names map so get_columns() knows how to resolve it. Done once
# at import time and it covers every engine we build thereafter.
# ---------------------------------------------------------------------
try:
    from pgvector.sqlalchemy import Vector
    from sqlalchemy.dialects.postgresql.base import PGDialect, ischema_names as _pg_ischema
    _pg_ischema.setdefault("vector", Vector)
    # Some psycopg2/psycopg3 dialect variants have their own ischema_names
    try:
        from sqlalchemy.dialects.postgresql import psycopg2 as _pg_psycopg2
        _pg_psycopg2.dialect.ischema_names.setdefault("vector", Vector)
    except Exception:
        pass
    try:
        from sqlalchemy.dialects.postgresql import psycopg as _pg_psycopg3
        _pg_psycopg3.dialect.ischema_names.setdefault("vector", Vector)
    except Exception:
        pass
except Exception:
    # pgvector not installed for some reason — silence the specific
    # warning so logs stay clean. We lose column-type fidelity on vector
    # columns but introspection still works.
    warnings.filterwarnings(
        "ignore",
        message=r"Did not recognize type 'vector'",
        category=SAWarning,
    )


# PostgreSQL types with no "=" operator (see column_statistics).
_PG_NO_EQUALITY = {"point", "line", "lseg", "box", "path", "polygon", "circle"}


def _type_kind(t) -> Dict[str, Any]:
    """What a column holds, from the SQLAlchemy type object itself:
    "number", "datetime" or "other"; and whether its values must be
    compared as text (no "=" operator: JSON, and any type SQLAlchemy
    doesn't recognise, such as geometry, point or xml)."""
    if isinstance(t, sqltypes.ARRAY):
        kind = "other"
    elif isinstance(t, (sqltypes.Integer, sqltypes.Numeric, sqltypes.Float)):   # Float is separate from Numeric in SQLAlchemy 2.1
        kind = "number"
    elif isinstance(t, (sqltypes.Date, sqltypes.DateTime, sqltypes.Time)):
        kind = "datetime"
    else:
        kind = "other"
    return {"kind": kind,
            "compare_as_text": isinstance(t, (sqltypes.NullType, sqltypes.JSON))}


class SQLConnector(BaseConnector):
    """One SQLAlchemy engine per data source. Pooled by default."""

    def __init__(self, datasource: DataSource):
        super().__init__(datasource)
        self._engine: Optional[Engine] = None

    # ------------------------------------------------------------------
    # Engine lifecycle
    # ------------------------------------------------------------------
    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = self._build_engine()
        return self._engine

    def _build_engine(self) -> Engine:
        if self.datasource.connection_string:
            url = self.datasource.connection_string
        else:
            url = self._build_url()
        # future=True + pool_pre_ping gives us better failure handling
        return create_engine(
            url,
            pool_size=2,
            max_overflow=3,
            pool_pre_ping=True,
            pool_recycle=1800,
            future=True,
        )

    def _build_url(self) -> str:
        ds = self.datasource
        user = quote_plus(ds.username or "")
        pwd = quote_plus(ds.password or "")
        host = ds.host or "localhost"
        port = ds.port or self._default_port()
        db = ds.database_name or ""
        driver = self._sqlalchemy_driver()
        auth = f"{user}:{pwd}@" if user else ""
        return f"{driver}://{auth}{host}:{port}/{db}"

    def _default_port(self) -> int:
        return {
            DataSourceType.POSTGRES: 5432,
            DataSourceType.MYSQL: 3306,
            DataSourceType.MSSQL: 1433,
            DataSourceType.SQLITE: 0,
        }[self.datasource.type]

    def _sqlalchemy_driver(self) -> str:
        return {
            DataSourceType.POSTGRES: "postgresql+psycopg2",
            DataSourceType.MYSQL: "mysql+pymysql",
            DataSourceType.MSSQL: "mssql+pyodbc",
            DataSourceType.SQLITE: "sqlite",
        }[self.datasource.type]

    def close(self):
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None

    # ------------------------------------------------------------------
    # BaseConnector interface
    # ------------------------------------------------------------------
    def test(self) -> Dict[str, Any]:
        try:
            with self.engine.connect() as conn:
                version = conn.execute(text(self._version_sql())).scalar()
            return {"success": True, "version": str(version or "unknown")}
        except SQLAlchemyError as exc:
            return {"success": False, "error": str(exc.__cause__ or exc)[:500]}
        except Exception as exc:
            return {"success": False, "error": f"{exc.__class__.__name__}: {exc}"[:500]}

    def _version_sql(self) -> str:
        if self.datasource.type == DataSourceType.MSSQL:
            return "SELECT @@VERSION"
        if self.datasource.type == DataSourceType.SQLITE:
            return "SELECT sqlite_version()"
        return "SELECT version()"

    def list_tables(self) -> List[Dict[str, str]]:
        """Return every user-facing table across every schema."""
        inspector = inspect(self.engine)
        tables: List[Dict[str, str]] = []
        for schema in self._user_schemas(inspector):
            for name in inspector.get_table_names(schema=schema):
                tables.append({"schema": schema or "", "name": name})
            for name in inspector.get_view_names(schema=schema):
                tables.append({"schema": schema or "", "name": name})
        # Tables and views an add-on installed for its own use (PostGIS's
        # spatial_ref_sys, geometry_columns...) are not the user's data.
        # PostgreSQL records which objects belong to an extension, so they
        # are found by that record, not by name. They stay in the database
        # and keep working; the agent just doesn't pick from them.
        # extra_options {"include_extension_tables": true} keeps them.
        if (self.datasource.type == DataSourceType.POSTGRES
                and not (self.datasource.extra_options or {}).get("include_extension_tables")):
            owned = self._extension_tables()
            tables = [t for t in tables if (t["schema"], t["name"]) not in owned]
        return tables

    def _extension_tables(self) -> set:
        try:
            with self.engine.connect() as conn:
                rows = conn.execute(text(
                    "SELECT n.nspname, c.relname FROM pg_depend d "
                    "JOIN pg_class c ON c.oid = d.objid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE d.classid = 'pg_class'::regclass AND d.deptype = 'e'")).fetchall()
            return {(r[0], r[1]) for r in rows}
        except SQLAlchemyError as exc:
            logger.debug("Could not read extension-owned tables: %s", exc)
            return set()

    def _user_schemas(self, inspector) -> List[Optional[str]]:
        all_schemas = inspector.get_schema_names()
        # Optional scope set on the data source: only these schemas.
        include = (self.datasource.extra_options or {}).get("include_schemas")
        if include:
            return [s for s in all_schemas if s in set(include)]
        if self.datasource.type == DataSourceType.POSTGRES:
            return [s for s in all_schemas
                    if s not in {"information_schema", "pg_catalog", "pg_toast"}
                    and not s.startswith("pg_")]
        if self.datasource.type == DataSourceType.MYSQL:
            return [s for s in all_schemas
                    if s not in {"information_schema", "mysql", "performance_schema", "sys"}]
        if self.datasource.type == DataSourceType.MSSQL:
            return [s for s in all_schemas
                    if s not in {"INFORMATION_SCHEMA", "sys", "guest"}]
        return [None] if self.datasource.type == DataSourceType.SQLITE else all_schemas

    def inspect_table(self, schema: str, table: str) -> Dict[str, Any]:
        inspector = inspect(self.engine)
        schema_arg = schema or None
        # Types SQLAlchemy doesn't know (PostGIS geometry, PostgreSQL's own
        # point/xml, extension types...) come back as "NULL". Their real
        # names are read from the database's catalog below, so the warning
        # SQLAlchemy prints for each one is expected and silenced here.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r"Did not recognize type", category=SAWarning)
            columns = inspector.get_columns(table, schema=schema_arg)
        unknown = [c["name"] for c in columns if isinstance(c["type"], sqltypes.NullType)]
        sqlite = self.datasource.type == DataSourceType.SQLITE
        declared = self._declared_types(schema_arg, table) if (unknown or sqlite) else {}
        if sqlite:
            # SQLite accepts any type name and SQLAlchemy maps names it
            # doesn't know by SQLite's storage rules ("POINT" contains "INT",
            # so it becomes INTEGER). Show the declared name, and treat such
            # a guessed type as unrecognised rather than as a number.
            # A guessed type stays a number only if the stored values
            # really are numbers (SQLite keeps "POINT(1 1)" as text).
            known = {k.upper() for k in self.engine.dialect.ischema_names}
            for c in columns:
                d = declared.get(c["name"], "")
                if not d or d.split("(")[0].strip().upper() in known:
                    continue
                unknown.append(c["name"])
                if not (_type_kind(c["type"])["kind"] == "number"
                        and self._sqlite_all_numbers(table, c["name"])):
                    c["type"] = sqltypes.NullType()
        pk = inspector.get_pk_constraint(table, schema=schema_arg).get("constrained_columns", [])
        fks = inspector.get_foreign_keys(table, schema=schema_arg)
        indexes = inspector.get_indexes(table, schema=schema_arg)

        fk_map: Dict[str, str] = {}
        for fk in fks:
            for local, remote in zip(fk.get("constrained_columns", []),
                                     fk.get("referred_columns", [])):
                ref_schema = fk.get("referred_schema") or ""
                ref_table = fk.get("referred_table")
                prefix = f"{ref_schema}." if ref_schema else ""
                fk_map[local] = f"{prefix}{ref_table}.{remote}"

        return {
            "columns": [
                {
                    "name": c["name"],
                    "type": (declared.get(c["name"]) or "unknown")
                            if c["name"] in unknown else str(c["type"]),
                    **_type_kind(c["type"]),
                    "nullable": bool(c.get("nullable", True)),
                    "default": str(c.get("default")) if c.get("default") is not None else None,
                    "is_primary_key": c["name"] in pk,
                    "is_foreign_key": c["name"] in fk_map,
                    "foreign_key_ref": fk_map.get(c["name"], ""),
                }
                for c in columns
            ],
            "indexes": [
                {"name": i["name"], "columns": i["column_names"], "unique": i.get("unique", False)}
                for i in indexes
            ],
        }

    def _sqlite_all_numbers(self, table: str, column: str, rows: int = 1000) -> bool:
        """True when the first stored values of a SQLite column are all numbers."""
        t, c = table.replace('"', '""'), column.replace('"', '""')
        try:
            with self.engine.connect() as conn:
                return conn.execute(text(
                    f'SELECT 1 FROM (SELECT "{c}" AS v FROM "{t}" WHERE "{c}" IS NOT NULL LIMIT {int(rows)}) '
                    "WHERE typeof(v) NOT IN ('integer', 'real') LIMIT 1")).first() is None
        except SQLAlchemyError:
            return False

    def _declared_types(self, schema: Optional[str], table: str) -> Dict[str, str]:
        """Column type names exactly as the database's own catalog states
        them (e.g. "geometry(Point,4326)"). Used only for columns whose type
        SQLAlchemy could not recognise."""
        kind = self.datasource.type
        try:
            with self.engine.connect() as conn:
                if kind == DataSourceType.POSTGRES:
                    rows = conn.execute(text(
                        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) "
                        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = COALESCE(:s, current_schema()) AND c.relname = :t "
                        "AND a.attnum > 0 AND NOT a.attisdropped"), {"s": schema, "t": table})
                elif kind == DataSourceType.MYSQL:
                    rows = conn.execute(text(
                        "SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = COALESCE(:s, DATABASE()) AND TABLE_NAME = :t"),
                        {"s": schema, "t": table})
                elif kind == DataSourceType.MSSQL:
                    rows = conn.execute(text(
                        "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = COALESCE(:s, SCHEMA_NAME()) AND TABLE_NAME = :t"),
                        {"s": schema, "t": table})
                elif kind == DataSourceType.SQLITE:
                    quoted = table.replace('"', '""')
                    rows = [(r[1], r[2]) for r in conn.execute(text(f'PRAGMA table_info("{quoted}")'))]
                else:
                    return {}
                return {str(r[0]): str(r[1]) for r in rows if r[1]}
        except SQLAlchemyError as exc:
            logger.debug("Could not read declared types for %s: %s", table, exc)
            return {}

    def sample_rows(self, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
        qualified = self._qualify(schema, table)
        sql = f"SELECT * FROM {qualified} LIMIT :lim"
        if self.datasource.type == DataSourceType.MSSQL:
            sql = f"SELECT TOP :lim * FROM {qualified}"
        with self.engine.connect() as conn:
            result = conn.execute(text(sql), {"lim": limit})
            cols = list(result.keys())
            rows = [dict(zip(cols, row)) for row in result.fetchall()]
        return [_coerce_json_safe(r) for r in rows]

    def execute(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        limit: int = 1000,
        read_only: bool = False,
    ) -> Dict[str, Any]:
        # begin() commits when the block finishes (and rolls back on error).
        # With connect() an approved INSERT/UPDATE/DELETE was silently
        # rolled back when the connection closed, so changes never stuck.
        with self.engine.begin() as conn:
            self._guard(conn, read_only)
            result = conn.execute(text(query), parameters or {})
            if result.returns_rows:
                cols = list(result.keys())
                rows = [dict(zip(cols, row)) for row in result.fetchmany(limit)]
                return {
                    "columns": cols,
                    "rows": [_coerce_json_safe(r) for r in rows],
                    "rowcount": result.rowcount if result.rowcount >= 0 else len(rows),
                    "truncated": len(rows) == limit,
                }
            return {"columns": [], "rows": [], "rowcount": result.rowcount, "truncated": False}

    def _guard(self, conn, read_only: bool) -> None:
        """Per-query safety, set at the start of the transaction:
        a time limit (a runaway query can't hang the answer), and for reads
        a read-only transaction (a model-written "read" can never change
        data, whatever it contains)."""
        from django.conf import settings as _settings
        ms = int(float(getattr(_settings, "AGENT_QUERY_TIMEOUT_S", 60)) * 1000)
        kind = self.datasource.type
        try:
            if kind == DataSourceType.POSTGRES:
                if read_only:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text(f"SET LOCAL statement_timeout = {ms}"))
            elif kind == DataSourceType.MYSQL:
                conn.execute(text(f"SET SESSION max_execution_time = {ms}"))
                if read_only:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
            elif kind == DataSourceType.SQLITE and read_only:
                conn.execute(text("PRAGMA query_only = ON"))
        except Exception:
            # A database that doesn't support one of these still runs the
            # query; the single-statement check in execute_sql still applies.
            logger.debug("query guard not applied", exc_info=True)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _qualify(self, schema: str, table: str) -> str:
        quote = '"' if self.datasource.type != DataSourceType.MYSQL else "`"
        parts = []
        if schema:
            parts.append(f"{quote}{schema}{quote}")
        parts.append(f"{quote}{table}{quote}")
        return ".".join(parts)

    def _qcol(self, column: str) -> str:
        return f"`{column}`" if self.datasource.type == DataSourceType.MYSQL else f'"{column}"'

    def sample_distinct(self, schema: str, table: str, column: str, n: int = 200) -> List[Any]:
        """Up to n distinct non-empty values of a column."""
        q, c = self._qualify(schema, table), self._qcol(column)
        n = int(n)
        if self.datasource.type == DataSourceType.MSSQL:
            sql = f"SELECT DISTINCT TOP {n} {c} FROM {q} WHERE {c} IS NOT NULL"
        else:
            sql = f"SELECT DISTINCT {c} FROM {q} WHERE {c} IS NOT NULL LIMIT {n}"
        with self.engine.connect() as conn:
            return [r[0] for r in conn.execute(text(sql)).fetchall()]

    def count_matching(self, schema: str, table: str, column: str, values: List[Any]) -> int:
        """How many of `values` exist in table.column. Compared as text so
        differing column types (number vs text ids) still line up."""
        from sqlalchemy import bindparam
        vals = sorted({str(v) for v in values if v is not None})
        if not vals:
            return 0
        q, c = self._qualify(schema, table), self._qcol(column)
        as_text = {
            DataSourceType.MYSQL: f"CAST({c} AS CHAR)",
            DataSourceType.MSSQL: f"CAST({c} AS NVARCHAR(4000))",
        }.get(self.datasource.type, f"CAST({c} AS TEXT)")
        stmt = text(f"SELECT COUNT(DISTINCT {as_text}) FROM {q} WHERE {as_text} IN :vals") \
            .bindparams(bindparam("vals", expanding=True))
        with self.engine.connect() as conn:
            return int(conn.execute(stmt, {"vals": vals}).scalar() or 0)

    def search_values(self, schema: str, table: str, column: str,
                      terms: List[str], limit: int = 50) -> List[Tuple[Any, int]]:
        """Values that start with any term, or have a word starting with it
        (case-insensitive). Used to find names live instead of storing them."""
        terms = [t for t in terms if t]
        if not terms:
            return []
        q, c = self._qualify(schema, table), self._qcol(column)
        conds, params = [], {}
        for i, t in enumerate(terms):
            esc = t.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            params[f"a{i}"] = f"{esc}%"
            params[f"b{i}"] = f"% {esc}%"
            # '!' as escape character works the same on every SQL dialect.
            conds.append(f"LOWER({c}) LIKE :a{i} ESCAPE '!' OR LOWER({c}) LIKE :b{i} ESCAPE '!'")
        where = " OR ".join(f"({x})" for x in conds)
        lim = int(limit)
        if self.datasource.type == DataSourceType.MSSQL:
            sql = (f"SELECT TOP {lim} {c}, COUNT(*) AS n FROM {q} WHERE {where} "
                   f"GROUP BY {c} ORDER BY n DESC")
        else:
            sql = (f"SELECT {c}, COUNT(*) AS n FROM {q} WHERE {where} "
                   f"GROUP BY {c} ORDER BY n DESC LIMIT {lim}")
        with self.engine.connect() as conn:
            return [(r[0], int(r[1])) for r in conn.execute(text(sql), params).fetchall()]

    def column_statistics(self, schema: str, table: str, column: str,
                          data_type: str, kind: Optional[str] = None,
                          compare_as_text: Optional[bool] = None) -> Dict[str, Any]:
        """Gather min/max/avg/null%/distinct for a single column.

        Kept intentionally conservative — a full ANALYZE is too expensive
        to run on every column for very large tables; we do the fast queries
        only. The nightly profiler can run deeper stats.
        """
        qualified = self._qualify(schema, table)
        column_quoted = f'"{column}"'
        if self.datasource.type == DataSourceType.MYSQL:
            column_quoted = f"`{column}`"

        # Some PostgreSQL types have no "equals" operator (json, xml, the
        # geometric types), so DISTINCT / GROUP BY on them fails. For these
        # statistics their values are compared as text instead.
        value_expr = column_quoted
        dt = data_type.lower().strip()
        if compare_as_text is None:      # caller without inspection details
            compare_as_text = dt in ("json", "xml", "null", "nulltype", "unknown") or dt in _PG_NO_EQUALITY
        if self.datasource.type == DataSourceType.POSTGRES and compare_as_text:
            value_expr = f"CAST({column_quoted} AS text)"

        if kind is not None:
            # Decided from the type SQLAlchemy read, not from the name:
            # "point" or "interval" contain "int" but are not numbers.
            is_numeric, is_datetime = kind == "number", kind == "datetime"
        else:
            is_numeric = any(k in dt for k in ("int", "decimal", "numeric", "float", "double", "real"))
            is_datetime = any(k in dt for k in ("date", "time", "timestamp"))

        stats: Dict[str, Any] = {}
        try:
            with self.engine.connect() as conn:
                total = conn.execute(text(f"SELECT COUNT(*) FROM {qualified}")).scalar() or 0
                nulls = conn.execute(
                    text(f"SELECT COUNT(*) FROM {qualified} WHERE {column_quoted} IS NULL")
                ).scalar() or 0
                stats["row_count"] = total
                stats["null_count"] = nulls
                stats["null_percentage"] = round((nulls / total * 100), 2) if total else 0.0

                if is_numeric and total > 0:
                    agg = conn.execute(text(
                        f"SELECT MIN({column_quoted}), MAX({column_quoted}), AVG({column_quoted}) "
                        f"FROM {qualified}"
                    )).fetchone()
                    if agg:
                        stats.update(min=_j(agg[0]), max=_j(agg[1]), avg=_j(agg[2]))
                elif is_datetime and total > 0:
                    agg = conn.execute(text(
                        f"SELECT MIN({column_quoted}), MAX({column_quoted}) FROM {qualified}"
                    )).fetchone()
                    if agg:
                        stats.update(min=_j(agg[0]), max=_j(agg[1]))
                else:
                    # Counting distinct values reads and sorts the whole
                    # column (seconds per column on tens of millions of
                    # rows). On big tables these value statistics come from
                    # the first rows instead; counts, min and max stay exact.
                    from django.conf import settings as _st
                    cap = int(getattr(_st, "AGENT_STATS_SAMPLE_ROWS", 200000))
                    if cap and total > cap:
                        top = (f"SELECT TOP {cap} {column_quoted} FROM {qualified}"
                               if self.datasource.type == DataSourceType.MSSQL
                               else f"SELECT {column_quoted} FROM {qualified} LIMIT {cap}")
                        qualified = f"({top}) AS _sample"
                        total = min(total, cap)
                        stats["stats_from_sample_rows"] = cap
                    distinct = conn.execute(text(
                        f"SELECT COUNT(DISTINCT {value_expr}) FROM {qualified}"
                    )).scalar() or 0
                    stats["distinct_count"] = distinct
                    # If low-cardinality, grab the distribution
                    if 0 < distinct <= 20 and total > 0:
                        dist = conn.execute(text(
                            f"SELECT {value_expr}, COUNT(*) FROM {qualified} "
                            f"GROUP BY {value_expr} ORDER BY COUNT(*) DESC"
                        )).fetchall()
                        stats["distribution"] = {
                            str(_j(row[0])): round((row[1] / total * 100), 2)
                            for row in dist
                        }
                    elif distinct > 20:
                        # Many distinct values: keep a few real examples so
                        # the AI can see what this column actually holds.
                        ex = conn.execute(text(
                            f"SELECT DISTINCT {value_expr} FROM {qualified} "
                            f"WHERE {column_quoted} IS NOT NULL LIMIT 8"
                        )).fetchall() if self.datasource.type != DataSourceType.MSSQL else conn.execute(text(
                            f"SELECT DISTINCT TOP 8 {column_quoted} FROM {qualified} "
                            f"WHERE {column_quoted} IS NOT NULL"
                        )).fetchall()
                        stats["sample_values"] = [str(_j(r[0]))[:60] for r in ex]
        except SQLAlchemyError:
            # Column-level stats are best-effort — move on if a type doesn't cooperate
            pass
        return stats


def _j(value):
    """Coerce DB values to JSON-serialisable Python. NaN / Inf become
    None because JSON spec doesn't permit them — Postgres jsonb rejects
    the save otherwise."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        import math
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    if isinstance(value, str):
        return value
    # Fallback for date/datetime/decimal/uuid etc.
    try:
        import math
        s = str(value)
        # Catch "nan"/"NaN"/"inf" that leaked through str()
        if s.lower() in ("nan", "inf", "-inf"):
            return None
        return s
    except Exception:
        return None


def _coerce_json_safe(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: _j(v) for k, v in row.items()}
