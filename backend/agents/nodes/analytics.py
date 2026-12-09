"""Analytics — turns query results into a table and a chart spec.

The chart TYPE and which columns go where are decided by a model that
reads the user's request and the actual result (column names, types,
sample rows). Users can ask for any kind of chart in any words; the model
maps that to the closest chart the frontend can draw (CHART_TYPES is the
renderer's capability list, not a list of words to look for). Every
choice is then checked against the real result before it is sent. If the
model is unavailable, a simple shape-based fallback is used.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from ._emit import run_node

logger = logging.getLogger(__name__)

# What the frontend renderer can draw.
CHART_TYPES = [
    "bar", "horizontal_bar", "stacked_bar", "line", "area", "stacked_area",
    "pie", "donut", "scatter", "radar", "funnel", "treemap",
]

_PROMPT = """You design one chart for a data agent's answer. Respond with JSON only.

User's request: "{question}"
Kind of chart the user asked for (their words, may be empty): "{kind}"

Result to chart ({n} rows). Columns with type and sample values:
{columns}

Chart types available: {types}

Return:
{{
  "type": "<one of the available types>",
  "x": "<column for categories / labels / time>",
  "y": ["<numeric column(s) to plot>"],
  "series": "<column whose values should become separate series, or empty>",
  "title": "<short plain-English title, no column names>",
  "labels": {{"<column>": "<plain-English label>"}},
  "top_n": <max categories to show before grouping the rest as Other, or null>,
  "note": "<if the requested kind isn't available, one short plain sentence saying which was used instead; else empty>"
}}
Rules:
- If the user named a kind, choose the available type closest to it.
- If they didn't, choose what fits the data's job: comparing amounts across
  categories -> bar/horizontal_bar (horizontal when labels are long or many);
  change over time -> line/area; parts of one whole with few parts -> pie/donut;
  relationship between two numbers -> scatter.
- Use only column names listed above. "y" columns must be numeric.
- All "y" columns share ONE axis, so only combine measures of the same unit
  and similar size. If the measures differ (e.g. a rate and a count), plot
  the one the question is mainly about; the table shows the rest.
- Pie/donut take exactly one y column; set top_n to keep slices readable.
- Never put an id/code column on an axis when a readable label column exists.
"""


def analytics_execute(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        attachments: List[Dict[str, Any]] = []
        plan = s.get("question_plan") or {}
        visual = plan.get("visual") or {}
        question = s.get("reformulated_message") or s.get("raw_message", "")
        for e in s.get("executed_queries", []):
            result = e.get("result") or {}
            rows = result.get("rows") or []
            if not rows:
                continue
            cols = result.get("columns") or list(rows[0].keys())
            attachments.append({"kind": "table", "columns": cols, "rows": rows})
            spec = _design_chart(question, visual.get("kind", ""), cols, rows)
            if spec:
                attachments.append(spec)
        return {"attachments": attachments}

    return run_node("analytics_execute", "Building charts and summaries", _work, state)


# ----------------------------------------------------------------------
def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _numeric_cols(cols: List[str], rows: List[dict]) -> List[str]:
    out = []
    sample = rows[:50]
    for c in cols:
        vals = [r.get(c) for r in sample if r.get(c) not in (None, "")]
        if vals and all(_num(v) is not None for v in vals) and not all(isinstance(v, bool) for v in vals):
            out.append(c)
    return out


def _looks_datetime(v) -> bool:
    return isinstance(v, str) and len(v) >= 10 and v[4] == "-" and v[7] == "-"


def _describe_columns(cols, rows, numeric) -> str:
    lines = []
    for c in cols:
        kind = "number" if c in numeric else ("date/time" if _looks_datetime(rows[0].get(c)) else "text")
        samples = [str(r.get(c))[:30] for r in rows[:4]]
        lines.append(f"  - {c} ({kind}): {', '.join(samples)}")
    return "\n".join(lines)


def _ask_model(question, kind, cols, rows, numeric) -> Optional[dict]:
    try:
        from django.conf import settings
        from agents import llm_call
        from agents.llm_factory import get_llm_for_role
        from agents.nodes.fast_router import _with_output_cap
        from llm_models.models import LLMRole
        _, llm = get_llm_for_role(LLMRole.ROUTING)
        llm = _with_output_cap(llm, int(getattr(settings, "AGENT_CHART_MAX_TOKENS", 600)))
        prompt = _PROMPT.format(question=question, kind=kind, n=len(rows),
                                columns=_describe_columns(cols, rows, numeric),
                                types=", ".join(CHART_TYPES))
        resp = llm_call.invoke(llm, prompt, "chart design")
        raw = resp.content if hasattr(resp, "content") else str(resp)
        start, end = raw.find("{"), raw.rfind("}")
        return json.loads(raw[start:end + 1]) if start != -1 and end != -1 else None
    except Exception:
        logger.warning("Chart design call failed; using shape-based fallback", exc_info=True)
        return None


def _is_id_like(c, rows) -> bool:
    import re
    rx = re.compile(r"^(?:[0-9a-fA-F]{16,}|[0-9a-fA-F-]{36})$")
    vals = [str(r.get(c)) for r in rows[:20] if r.get(c) not in (None, "")]
    return bool(vals) and all(rx.match(v) for v in vals)


def _same_scale(rows, cols) -> List[str]:
    """Keep only measures of a similar size as the first (one shared axis)."""
    def peak(c):
        return max((abs(_num(r.get(c)) or 0) for r in rows), default=0) or 1e-9
    base = peak(cols[0])
    return [c for c in cols if 0.1 <= peak(c) / base <= 10]


def _fallback(cols, rows, numeric) -> Optional[dict]:
    """Shape-based choice when no model is available."""
    labels = [c for c in cols if c not in numeric and not _is_id_like(c, rows)] \
        or [c for c in cols if c not in numeric]
    if not numeric or not labels:
        return None
    x = next((c for c in labels if _looks_datetime(rows[0].get(c))), None)
    if x:
        return {"type": "line", "x": x, "y": _same_scale(rows, numeric)[:3]}
    return {"type": "bar", "x": labels[0], "y": _same_scale(rows, numeric)[:3]}


def _design_chart(question: str, kind: str, cols: List[str], rows: List[dict]) -> Optional[dict]:
    from agents.trace import note
    numeric = _numeric_cols(cols, rows)
    if not numeric:
        note("chart: no numeric column in the result, table only")
        return None
    spec = _ask_model(question, kind, cols, rows, numeric) or {}
    t = spec.get("type") if spec.get("type") in CHART_TYPES else None
    x = spec.get("x") if spec.get("x") in cols else None
    y = [c for c in (spec.get("y") or []) if c in numeric and c != x]
    series = spec.get("series") if spec.get("series") in cols and spec.get("series") not in (x, *y) else None
    if not (t and x and y):
        fb = _fallback(cols, rows, numeric)
        if not fb:
            note("chart: nothing chartable")
            return None
        t, x, y = t or fb["type"], x or fb["x"], y or fb["y"]
        if x in y:
            y = [c for c in y if c != x] or fb["y"]
        note(f"chart: model choice incomplete, used fallback ({t})")
    if len(y) > 1:
        kept = _same_scale(rows, y)
        if len(kept) < len(y):
            note(f"chart: dropped {[c for c in y if c not in kept]} (different scale; kept in table)")
        y = kept
    if t in ("pie", "donut", "funnel", "treemap"):
        y = y[:1]
        series = None
    top_n = spec.get("top_n")
    top_n = int(top_n) if isinstance(top_n, (int, float)) and top_n > 0 else None
    labels = {k: str(v) for k, v in (spec.get("labels") or {}).items() if k in cols}
    cap = 1000
    note(f"chart: {t} x={x} y={y}" + (f" series={series}" if series else "")
         + (f" (asked for {kind!r})" if kind else ""))
    return {
        "kind": "chart", "type": t, "x": x, "y": y, "series": series,
        "title": str(spec.get("title") or "")[:120], "labels": labels,
        "top_n": top_n, "note": str(spec.get("note") or "")[:200],
        "data": rows[:cap], "truncated": len(rows) > cap,
    }
