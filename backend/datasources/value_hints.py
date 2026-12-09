"""Small helpers for clarification questions and remembered meanings.

Values come from the enriched column statistics (sample values and value
distributions collected during sync / upload). No separate value store.
"""
from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List


def normalize(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v)).strip().lower()


def column_label(col) -> str:
    """A human way to refer to a column (its meaning if we have one)."""
    desc = (col.description or "").strip()
    if desc and len(desc) <= 80:
        return desc
    return col.name.replace("_", " ")


def known_values(col) -> List[str]:
    """Real values we already know for a column, from its statistics."""
    st = col.statistics or {}
    vals: List[str] = []
    for v in list((st.get("distribution") or {}).keys()) + list(st.get("sample_values") or []):
        if isinstance(v, dict):
            v = v.get("value")
        if v is not None and str(v) not in vals:
            vals.append(str(v))
    return vals


def closest_values(word: str, values: List[str], n: int = 8) -> List[str]:
    """Values closest to a word (prefix, then similar spelling, then the rest)."""
    if not values:
        return []
    w = (word or "").lower()
    lower = {v.lower(): v for v in values}
    picked: List[str] = [v for v in values if w and v.lower().startswith(w)]
    for c in difflib.get_close_matches(w, list(lower.keys()), n=n, cutoff=0.5):
        if lower[c] not in picked:
            picked.append(lower[c])
    for v in values:
        if len(picked) >= n:
            break
        if v not in picked:
            picked.append(v)
    return picked[:n]


def aliases_block(table_ids: List[int]) -> str:
    """Meanings users confirmed earlier (answers to clarification questions)
    for columns of these tables, as a prompt block."""
    from django.conf import settings
    if not getattr(settings, "AGENT_REMEMBER_MEANINGS", False):
        return ""   # off: a conversation never uses what was said in another one
    from .models import ValueAlias
    rows = list(ValueAlias.objects.filter(column__table_id__in=table_ids)
                .select_related("column__table")[:100])
    if not rows:
        return ""
    lines = ["Meanings confirmed by users (always apply these):"]
    for a in rows:
        vals = ", ".join(repr(v) for v in (a.values or []))
        lines.append(f'  - "{a.alias}" in {a.column.table.table_name}.{a.column.name} means: {vals}')
    return "\n".join(lines)
