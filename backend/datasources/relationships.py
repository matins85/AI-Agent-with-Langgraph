"""Discover how tables (or MongoDB collections) connect, from the data.

Many databases don't declare their links (MongoDB never does), so the
agent can't know which field ties one kind of record to another unless a
user explains it. Here we find links the way a person would:

  1. Candidates: a field whose name resembles another table's name (names
     are split into parts — snake_case, camelCase, digits — and compared by
     spelling similarity; no fixed word lists), a field with the same name
     as another table's key, a field whose written meaning names another
     table, or a field whose values have the same shape as another table's
     long unique-style key values. Declared foreign keys are always kept.
  2. Proof: sample real values of the field and check how many exist in
     the other table's key. Only links whose values actually match are
     kept (AGENT_REL_MIN_MATCH, default 80%).

Results are stored on the tables' intelligence ("relationships" and
"referenced_by") and shown to the query writer.
"""
from __future__ import annotations

import difflib
import logging
import re
from typing import Any, Dict, List, Tuple

from django.conf import settings

from common.jsonsafe import to_json_safe

logger = logging.getLogger(__name__)


def name_parts(name: str) -> List[str]:
    """Split an identifier into lower-case parts: snake, camel, digits."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    return [p for p in re.split(r"[^A-Za-z0-9]+", s.lower()) if p]


def name_affinity(column: str, table: str) -> float:
    """How much a column name resembles a table name (0..1)."""
    cp, tp = name_parts(column), name_parts(table)
    if not cp or not tp:
        return 0.0
    best = 0.0
    joined_t = "".join(tp)
    # The table name as a whole vs. runs of the column's parts.
    for i in range(len(cp)):
        for j in range(i + 1, len(cp) + 1):
            run = "".join(cp[i:j])
            best = max(best, difflib.SequenceMatcher(None, run, joined_t).ratio())
    # Any single meaningful part of the table name.
    for t in tp:
        if len(t) < 3:
            continue
        for c in cp:
            if len(c) >= 3:
                best = max(best, difflib.SequenceMatcher(None, c, t).ratio())
    return best


def _samples(col) -> List[str]:
    """A few stored values of a column, from its saved statistics."""
    st = col.statistics or {}
    vals = (st.get("sample_values") or st.get("top_values")
            or list((st.get("distribution") or {}).keys()) or [])
    return [str(v) for v in vals if v is not None and str(v).strip()][:20]


def _id_shape(values: List[str]):
    """(average length) when the values look like long, unique-style ids
    — not plain counting numbers and not text with spaces; else None.
    Judged from the values themselves, not from type names."""
    if len(values) < 3:
        return None
    if any(v.isdigit() or " " in v.strip() for v in values):
        return None
    avg = sum(len(v) for v in values) / len(values)
    return avg if avg >= 8 else None


def _same_id_shape(col, key) -> bool:
    """The key holds long unique-style ids, and this column's values look
    the same (similar length). Only then can a value check be trusted
    without any hint from the names; the check itself proves the link."""
    k_len = _id_shape(_samples(key))
    c_len = _id_shape(_samples(col))
    return bool(k_len and c_len and abs(k_len - c_len) <= 0.2 * k_len)


def description_affinity(description: str, table: str) -> float:
    """How much a column's written meaning (from schema enrichment) names
    another table — e.g. a column described as identifying a kind of
    record that is the other table. Compares words, no fixed lists."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", (description or "").lower()) if len(w) >= 3]
    return max((name_affinity(w, table) for w in words[:40]), default=0.0)


def _key_columns(table) -> List[Any]:
    """Columns that identify a row: primary keys, or columns whose values
    are (almost) all different."""
    keys = []
    rows = table.row_count or 0
    for c in table.columns.all():
        st = c.statistics or {}
        distinct = st.get("distinct_count")
        if c.is_primary_key:
            keys.append(c)
        elif rows and distinct and distinct >= 0.98 * rows:
            keys.append(c)
    return keys


def _candidates(tables) -> List[Tuple[Any, Any, Any, float, bool]]:
    """(table, column, target_table, target_key, score, declared) candidates."""
    min_aff = float(getattr(settings, "AGENT_REL_MIN_NAME_AFFINITY", 0.8))
    per_col = int(getattr(settings, "AGENT_REL_TARGETS_PER_COLUMN", 3))
    keys = {t.id: _key_columns(t) for t in tables}
    by_qualified = {}
    for t in tables:
        by_qualified[f"{t.schema_name}.{t.table_name}".lower()] = t
        by_qualified[t.table_name.lower()] = t
    out = []
    for a in tables:
        for col in a.columns.all():
            if col.is_primary_key:
                continue
            # Declared links first.
            if col.is_foreign_key and col.foreign_key_ref:
                parts = col.foreign_key_ref.split(".")
                tgt = by_qualified.get(".".join(parts[:-1]).lower()) or by_qualified.get(
                    (parts[-2] if len(parts) >= 2 else "").lower())
                if tgt is not None:
                    kcol = next((k for k in tgt.columns.all() if k.name == parts[-1]), None)
                    if kcol is not None:
                        out.append((a, col, tgt, kcol, 1.0, True))
                        continue
            scored = []
            for b in tables:
                if b.id == a.id:
                    continue
                for k in keys.get(b.id, []):
                    same_name = col.name.lower() == k.name.lower() and not k.is_primary_key
                    aff = 1.0 if same_name else name_affinity(col.name, b.table_name)
                    worth_checking = aff >= min_aff
                    if not worth_checking:
                        # The name doesn't say where it points. Still
                        # worth checking when its meaning names the other
                        # table, or when both hold long unique-style ids
                        # of the same shape — those only match if they
                        # really refer to each other.
                        d_aff = description_affinity(col.description, b.table_name)
                        if d_aff >= min_aff:
                            aff, worth_checking = d_aff * 0.95, True
                        elif k.is_primary_key and _same_id_shape(col, k):
                            aff, worth_checking = 0.5, True
                    if worth_checking:
                        scored.append((aff, b, k))
            scored.sort(key=lambda x: -x[0])
            for aff, b, k in scored[:per_col]:
                out.append((a, col, b, k, aff, False))
    # Strongest evidence first, so the check limit never drops a likely link.
    out.sort(key=lambda x: (not x[5], -x[4]))
    return out


def discover_relationships(datasource) -> Dict[str, int]:
    """Find and store verified links between this source's tables."""
    from datasources.connectors import get_connector
    from datasources.models import SchemaTable

    min_match = float(getattr(settings, "AGENT_REL_MIN_MATCH", 0.8))
    sample_n = int(getattr(settings, "AGENT_REL_SAMPLE_VALUES", 200))
    max_checks = int(getattr(settings, "AGENT_REL_MAX_CHECKS", 400))

    tables = list(SchemaTable.objects.filter(datasource=datasource).prefetch_related("columns"))
    if len(tables) < 2:
        return {"checked": 0, "found": 0}
    connector = get_connector(datasource)
    if not hasattr(connector, "sample_distinct"):
        return {"checked": 0, "found": 0}

    links: Dict[int, List[Dict[str, Any]]] = {t.id: [] for t in tables}
    back: Dict[int, List[Dict[str, Any]]] = {t.id: [] for t in tables}
    samples: Dict[Tuple[int, str], List[Any]] = {}
    checked = 0
    try:
        for a, col, b, k, aff, declared in _candidates(tables)[:max_checks]:
            rate = 1.0 if declared else None
            if rate is None:
                key = (a.id, col.name)
                try:
                    if key not in samples:
                        samples[key] = connector.sample_distinct(
                            a.schema_name, a.table_name, col.name, sample_n)
                    vals = samples[key]
                    if len(vals) < 3:
                        continue
                    matched = connector.count_matching(b.schema_name, b.table_name, k.name, vals)
                    checked += 1
                    rate = matched / len(vals)
                except Exception as exc:
                    logger.debug("Link check %s.%s -> %s.%s skipped: %s",
                                 a.table_name, col.name, b.table_name, k.name, exc)
                    continue
            if rate < min_match:
                continue
            links[a.id].append({"column": col.name, "to_table_id": b.id, "to_schema": b.schema_name,
                                "to_table": b.table_name, "to_column": k.name,
                                "match": round(rate, 3), "declared": declared})
            back[b.id].append({"column": k.name, "from_table_id": a.id, "from_schema": a.schema_name,
                               "from_table": a.table_name, "from_column": col.name,
                               "match": round(rate, 3), "declared": declared})
    finally:
        try:
            connector.close()
        except Exception:
            pass

    found = 0
    for t in tables:
        intel = dict(t.intelligence or {})
        # Keep only the best link per column (a column points at one table).
        best: Dict[str, Dict[str, Any]] = {}
        for l in links[t.id]:
            if l["column"] not in best or l["match"] > best[l["column"]]["match"]:
                best[l["column"]] = l
        intel["relationships"] = list(best.values())
        intel["referenced_by"] = back[t.id]
        found += len(best)
        SchemaTable.objects.filter(pk=t.pk).update(intelligence=to_json_safe(intel))
    logger.info("Relationships for %s: %d checked, %d links", datasource.name, checked, found)
    return {"checked": checked, "found": found}


def linked_table_ids(table_intel: Dict[str, Any]) -> List[int]:
    """Ids of tables this table links to or is linked from."""
    ids = [l.get("to_table_id") for l in table_intel.get("relationships") or []]
    ids += [l.get("from_table_id") for l in table_intel.get("referenced_by") or []]
    return [i for i in ids if i]
