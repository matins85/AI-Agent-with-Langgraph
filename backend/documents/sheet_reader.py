"""Read any spreadsheet-like file into clean tables, whatever people put in it.

Every decision here is made from the STRUCTURE of the sheet and the SHAPE of
the values — never from particular words — so it works for any language and
any subject:

  * finding the header row: the first row that is about as wide as the data
    (a title or "generated on" line above it is one or two cells wide);
  * a sheet with no header at all: columns get position names;
  * column names: made safe for the database, duplicates numbered, blank or
    non-Latin headers named by position;
  * column types: a column gets a type only if EVERY value fits it, so
    nothing is changed or lost — codes with leading zeros, mixed columns and
    anything ambiguous (like 02/11/2026, which could be either day or month
    first) stay as text, exactly as typed;
  * CSV/TSV: the text encoding and the separator are detected; uneven rows
    are padded instead of failing;
  * Excel: every sheet that holds a table is imported (each as a table);
  * JSON: nested objects are flattened into columns, lists kept as JSON;
  * more columns than the database allows: the extra ones are kept together
    in one JSON column instead of failing.
"""
from __future__ import annotations

import csv
import datetime as dt
import decimal
import io
import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any, List, Optional, Tuple

import numpy as np
import pandas as pd

# Postgres allows at most 1600 columns AND about 8 KB per row (a number
# takes 8 bytes and can't be moved out of the row). 300 real columns stay
# well inside both; any further columns are kept together in one JSON column.
MAX_REAL_COLUMNS = 300
OVERFLOW_COLUMN = "more_columns"
_INT64 = (-(2 ** 63), 2 ** 63 - 1)


# ----------------------------------------------------------------------
# Reading raw grids (no header decisions yet)
# ----------------------------------------------------------------------
def read_grids(path: str, mime: str = "") -> List[Tuple[str, pd.DataFrame]]:
    """[(sheet name, raw grid)] — a grid is every cell as stored, no header."""
    suffix = Path(path).suffix.lower()
    if suffix in {".xlsx", ".xlsm"} or "spreadsheet" in (mime or ""):
        return _excel_grids(path, "openpyxl")
    if suffix == ".xls":
        return _excel_grids(path, "xlrd")
    if suffix in {".csv", ".tsv", ".txt"} or "csv" in (mime or ""):
        return [("", _text_grid(path, "\t" if suffix == ".tsv" else None))]
    if suffix == ".parquet":
        df = pd.read_parquet(path)
        return [("", _frame_to_grid(df))]
    if suffix == ".json":
        return [("", _frame_to_grid(_json_frame(path)))]
    raise ValueError(f"This file type ({suffix or 'unknown'}) can't be read as a table.")


def _excel_grids(path: str, engine: str) -> List[Tuple[str, pd.DataFrame]]:
    sheets = pd.read_excel(path, sheet_name=None, engine=engine, header=None, dtype=object)
    return [(str(name), grid) for name, grid in sheets.items()]


def _decode(raw: bytes) -> str:
    """Text of a file in whatever encoding it was saved in."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")      # never fails: every byte is a character


def _text_grid(path: str, sep: Optional[str]) -> pd.DataFrame:
    with open(path, "rb") as f:
        text = _decode(f.read())
    text = text.replace("\x00", "")
    if sep is None:
        sample = text[:65536]
        try:
            sep = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            # Pick the candidate that splits lines most consistently.
            lines = [l for l in sample.splitlines()[:50] if l.strip()]
            best, best_score = ",", -1.0
            for cand in (",", ";", "\t", "|"):
                counts = [l.count(cand) for l in lines]
                if counts and max(counts) > 0:
                    score = sum(c == counts[0] for c in counts) / len(counts) + (counts[0] > 0)
                    if score > best_score:
                        best, best_score = cand, score
            sep = best
    rows = list(csv.reader(io.StringIO(text), delimiter=sep))
    width = max((len(r) for r in rows), default=0)
    rows = [r + [None] * (width - len(r)) for r in rows]          # uneven rows: pad
    grid = pd.DataFrame(rows, dtype=object)
    return grid.map(lambda v: None if v is None or (isinstance(v, str) and not v.strip()) else v)


def _json_frame(path: str) -> pd.DataFrame:
    with open(path, "rb") as f:
        data = json.loads(_decode(f.read()))
    records = _largest_record_list(data)
    if records is None:
        raise ValueError("This JSON file doesn't contain a list of records to turn into a table.")
    df = pd.json_normalize(records, sep=".")
    return df


def _largest_record_list(data: Any) -> Optional[list]:
    """The biggest list of objects in the JSON (the file itself, or one
    of its top-level fields such as a wrapper around the records)."""
    if isinstance(data, list) and data and all(isinstance(x, dict) for x in data[:50]):
        return data
    if isinstance(data, dict):
        lists = [v for v in data.values()
                 if isinstance(v, list) and v and all(isinstance(x, dict) for x in v[:50])]
        if lists:
            return max(lists, key=len)
        return [data]
    return None


def _frame_to_grid(df: pd.DataFrame) -> pd.DataFrame:
    """A frame that already has headers, as a grid with the header as row 0."""
    header = pd.DataFrame([list(df.columns)], dtype=object)
    body = df.astype(object).where(pd.notnull(df), None)
    body.columns = range(len(df.columns))
    return pd.concat([header, body], ignore_index=True)


# ----------------------------------------------------------------------
# Cleaning a grid into a table
# ----------------------------------------------------------------------
def _native(v: Any) -> Any:
    """numpy scalars (from JSON/Parquet frames) as plain Python values."""
    if isinstance(v, np.generic):
        return v.item()
    return v


def _is_blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    if isinstance(v, str) and not v.strip():
        return True
    try:
        return bool(pd.isna(v)) if not isinstance(v, (list, dict, tuple)) else False
    except (TypeError, ValueError):
        return False


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool)


def find_header_row(grid: pd.DataFrame, scan: int = 25) -> Optional[int]:
    """Index of the header row, or None when the sheet has no header.

    The header is the first row that is about as wide as the table itself
    (titles and notes above a table fill only a cell or two). If that row
    holds no text at all — only numbers or dates — it is data, not a header."""
    top = grid.iloc[:max(scan * 4, 100)]
    widths = [sum(not _is_blank(v) for v in top.iloc[i]) for i in range(len(top))]
    if not widths or max(widths) == 0:
        return None
    full = max(widths)
    for i in range(min(scan, len(grid))):
        if widths[i] >= max(1, 0.6 * full):
            cells = [v for v in grid.iloc[i] if not _is_blank(v)]
            # Words make a header; numbers and dates (even written as text) are data.
            has_text = any(isinstance(v, str) and _to_float(v) is None and _to_int(v) is None
                           and _to_datetime(v) is None for v in cells)
            return i if has_text else None
    return None


def _ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _header_text(v: Any) -> str:
    if _is_blank(v):
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dt.datetime, dt.date)):
        return v.date().isoformat() if isinstance(v, dt.datetime) and not (v.hour or v.minute) \
            else v.isoformat()
    return " ".join(str(v).split())


def column_names(headers: List[str]) -> List[str]:
    """Safe, unique database column names for the given headers. Blank
    headers and headers with no Latin letters/digits get position names."""
    names, seen = [], set()
    for pos, h in enumerate(headers, 1):
        s = re.sub(r"[^a-z0-9_]+", "_", _ascii_fold(h).lower()).strip("_")
        if not s:
            s = f"column_{pos}"
        elif not s[0].isalpha():
            s = f"c_{s}"
        s = s[:50].rstrip("_")
        base, n = s, 2
        while s in seen or s == OVERFLOW_COLUMN:
            s = f"{base}_{n}"
            n += 1
        seen.add(s)
        names.append(s)
    return names


def table_from_grid(grid: pd.DataFrame):
    """(original headers, data rows as lists) from a raw grid, or None if
    the grid holds no table (empty, or a single note)."""
    grid = grid.map(_native)
    blank = grid.map(_is_blank)
    grid = grid.loc[~blank.all(axis=1), ~blank.all(axis=0)]
    if grid.empty:
        return None
    grid = grid.reset_index(drop=True)
    h = find_header_row(grid)
    if h is None:
        headers = [""] * grid.shape[1]
        body = grid
    else:
        headers = [_header_text(v) for v in grid.iloc[h]]
        body = grid.iloc[h + 1:]
    rows = [[None if _is_blank(v) else v for v in r] for r in body.itertuples(index=False)]
    rows = [r for r in rows if any(v is not None for v in r)]
    if not rows:
        return None
    # Columns that are empty in the data and have no header carry nothing.
    keep = [j for j in range(len(headers)) if headers[j] or any(r[j] is not None for r in rows)]
    return [headers[j] for j in keep], [[r[j] for j in keep] for r in rows]


# ----------------------------------------------------------------------
# Column types: a type only when EVERY value fits it
# ----------------------------------------------------------------------
_INT_TEXT = re.compile(r"[+-]?(0|[1-9]\d*)")
_FLOAT_TEXT = re.compile(r"[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ISO_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?")


def _to_int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else None
    if isinstance(v, str) and _INT_TEXT.fullmatch(v.strip()):
        return int(v.strip())
    return None


def _to_float(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float, decimal.Decimal)):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, str):
        s = v.strip()
        # Leading zeros ("007", "00.5") mean a code, keep as text.
        if _FLOAT_TEXT.fullmatch(s) and not re.match(r"[+-]?0\d", s):
            f = float(s)
            return f if math.isfinite(f) else None
    return None


def _to_datetime(v: Any) -> Optional[dt.datetime]:
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else v.to_pydatetime()
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        s = v.strip()
        if _ISO_DATETIME.fullmatch(s) or _ISO_DATE.fullmatch(s):   # unambiguous forms only
            try:
                return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                return None
    return None


def _text(v: Any) -> str:
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v).replace("\x00", "")


def decide_column(values: List[Any]) -> Tuple[str, List[Any]]:
    """(Postgres type, converted values) for one column. A type is chosen
    only when every non-empty value fits it; otherwise text, as typed."""
    present = [v for v in values if v is not None]
    if not present:
        return "TEXT", [None] * len(values)

    def convert(fn):
        out = []
        for v in values:
            if v is None:
                out.append(None)
                continue
            c = fn(v)
            if c is None:
                return None
            out.append(c)
        return out

    if all(isinstance(v, bool) for v in present):
        return "BOOLEAN", values
    ints = convert(_to_int)
    if ints is not None:
        nums = [x for x in ints if x is not None]
        fits = all(_INT64[0] <= x <= _INT64[1] for x in nums)
        return ("BIGINT", ints) if fits else ("NUMERIC", [None if x is None else decimal.Decimal(x) for x in ints])
    floats = convert(_to_float)
    if floats is not None:
        return "DOUBLE PRECISION", floats
    if all(isinstance(v, dt.time) and not isinstance(v, dt.datetime) for v in present):
        return "TIME", values
    if all(isinstance(v, (dt.timedelta, pd.Timedelta)) for v in present):
        return "INTERVAL", [None if v is None else pd.Timedelta(v).to_pytimedelta() for v in values]
    dts = convert(_to_datetime)
    if dts is not None:
        real = [x for x in dts if x is not None]
        aware = [x.tzinfo is not None for x in real]
        if any(aware):
            # Mixed or zoned: store as moments in time (naive ones read as UTC).
            dts = [None if x is None else (x if x.tzinfo else x.replace(tzinfo=dt.timezone.utc)) for x in dts]
            return "TIMESTAMPTZ", dts
        if all(x.hour == x.minute == x.second == x.microsecond == 0 for x in real):
            return "DATE", [None if x is None else x.date() for x in dts]
        return "TIMESTAMP", dts
    return "TEXT", [None if v is None else _text(v) for v in values]


def build_table(headers: List[str], rows: List[List[Any]]):
    """(original headers, column names, Postgres types, rows as tuples,
    frame for statistics). Columns beyond what the database allows are
    kept together in one JSON column."""
    overflow_headers: List[str] = []
    if len(headers) > MAX_REAL_COLUMNS:
        overflow_headers = headers[MAX_REAL_COLUMNS:]
        over_vals = [r[MAX_REAL_COLUMNS:] for r in rows]
        headers, rows = headers[:MAX_REAL_COLUMNS], [r[:MAX_REAL_COLUMNS] for r in rows]
    names = column_names(headers)
    types, cols = [], []
    for j in range(len(headers)):
        t, vals = decide_column([r[j] for r in rows])
        types.append(t)
        cols.append(vals)
    originals = [h or n for h, n in zip(headers, names)]
    if overflow_headers:
        over_names = [h or f"column_{MAX_REAL_COLUMNS + i + 1}" for i, h in enumerate(overflow_headers)]
        packed = [json.dumps({k: (None if v is None else _text(v)) for k, v in zip(over_names, vals)},
                             ensure_ascii=False) for vals in over_vals]
        names.append(OVERFLOW_COLUMN)
        types.append("JSONB")
        cols.append(packed)
        originals.append(f"({len(overflow_headers)} more columns, kept together)")
    tuples = list(zip(*cols)) if cols else []
    frame = pd.DataFrame({n: pd.Series(c, dtype=object) for n, c in zip(names, cols)})
    return originals, names, types, tuples, frame
