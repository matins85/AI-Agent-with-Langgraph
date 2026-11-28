"""Analytics execution — turns query results into summaries + chart specs."""
from __future__ import annotations
from typing import Dict, Any, List

from ._emit import run_node


def analytics_execute(state: Dict[str, Any]) -> Dict[str, Any]:
    """Shape retrieved query results into chart attachments for the frontend."""
    def _work(s):
        attachments: List[Dict[str, Any]] = []
        for e in s.get("executed_queries", []):
            result = e.get("result") or {}
            rows = result.get("rows") or []
            cols = result.get("columns") or []
            if not rows:
                continue

            # Decide if we have chartable data: at least one numeric column and
            # at most a handful of rows.
            numeric_cols = [c for c in cols if _looks_numeric(rows[0].get(c))]
            categorical_cols = [c for c in cols if c not in numeric_cols]

            # Always attach the table
            attachments.append({"kind": "table", "columns": cols, "rows": rows[:200]})

            # If 1 cat + 1 numeric and <= 50 rows → bar chart
            if (len(categorical_cols) == 1 and len(numeric_cols) >= 1
                    and len(rows) <= 50):
                attachments.append({
                    "kind": "bar_chart",
                    "x": categorical_cols[0],
                    "y": numeric_cols[:3],
                    "data": rows[:50],
                })
            # If 1 datetime + 1 numeric → line chart
            elif (any(_looks_datetime(rows[0].get(c)) for c in cols)
                  and len(numeric_cols) >= 1):
                date_col = next(c for c in cols if _looks_datetime(rows[0].get(c)))
                attachments.append({
                    "kind": "line_chart",
                    "x": date_col,
                    "y": numeric_cols[:3],
                    "data": rows[:500],
                })

        return {"attachments": attachments}

    return run_node("analytics_execute",
                    "Building charts and summaries",
                    _work, state)


def _looks_numeric(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _looks_datetime(v) -> bool:
    if not isinstance(v, str):
        return False
    return len(v) >= 10 and v[4] == "-" and v[7] == "-"
