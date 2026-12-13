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
import concurrent.futures as _futures
import logging
from typing import Any, Dict, List, Optional

from ._emit import run_node

logger = logging.getLogger(__name__)

# What the frontend renderer can draw.
MAP_STYLES = ["points", "cluster", "heatmap", "flows", "shapes", "choropleth"]

CHART_TYPES = [
    "bar", "horizontal_bar", "stacked_bar", "line", "area", "stacked_area",
    "pie", "donut", "scatter", "radar", "funnel", "treemap", "map",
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
  "map_style": "<for type map: one of {map_styles}, else empty>",
  "lat": "<for map: latitude column, else empty>",
  "lon": "<for map: longitude column, else empty>",
  "to_lat": "<for flows: destination latitude column, else empty>",
  "to_lon": "<for flows: destination longitude column, else empty>",
  "geometry": "<for map: column holding shapes (marked 'shape' above), else empty>",
  "region": "<for choropleth without shapes: column of area names, else empty>",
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
- "map" styles (pick the one the user asked for, else what fits the data):
  points (dots at lat/lon; "y" sizes them, "series" colours them),
  cluster (many points grouped when zoomed out), heatmap (density of points,
  "y" optional weight), flows (lines from lat/lon to to_lat/to_lon, "y" sets
  width), shapes (draw the 'shape' column: polygons/lines; "series" or "y"
  colours them), choropleth (areas shaded by the number in "y"; areas come
  from the 'shape' column, or from area names in "region" matched to loaded
  boundaries — {boundaries}).
  "x" = the readable label for each point/area. If the data can't support
  the style asked for, choose the closest one it can and say so in "note".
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
            from datasources.geo import geometry_columns
            shape_cols = set(geometry_columns(cols, rows))
            table_rows = rows if not shape_cols else [
                {k: ("[shape]" if k in shape_cols and v not in (None, "") else v) for k, v in r.items()}
                for r in rows]
            # A split question: each part's table and chart carry its label
            # and position, so they are shown together and in order.
            plan_e = e.get("plan") or {}
            label = plan_e.get("part_label") or ""
            group = {"part": plan_e.get("part_index", 0)} if label else {}
            attachments.append({"kind": "table", "columns": cols, "rows": table_rows,
                                **({"title": label} if label else {}), **group})
            spec = _design_chart(f"{question} — {label}" if label else question,
                                 visual.get("kind", ""), cols, rows)
            if spec:
                if label and not spec.get("title"):
                    spec["title"] = label
                attachments.append({**spec, **group})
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
    from datasources.geo import geometry_columns
    shapes = set(geometry_columns(cols, rows))
    lines = []
    for c in cols:
        if c in shapes:
            lines.append(f"  - {c} (shape: geometry for maps)")
            continue
        kind = "number" if c in numeric else ("date/time" if _looks_datetime(rows[0].get(c)) else "text")
        samples = [str(r.get(c))[:30] for r in rows[:4]]
        lines.append(f"  - {c} ({kind}): {', '.join(samples)}")
    return "\n".join(lines)


# Runs the chart-design call with a hard time limit (a slow call is left
# to finish in the background; the answer does not wait for it).
_CHART_POOL = _futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart")


def _ask_model(question, kind, cols, rows, numeric) -> Optional[dict]:
    try:
        from django.conf import settings
        from agents import llm_call
        from agents.llm_factory import get_llm_for_role
        from agents.nodes.fast_router import _with_output_cap
        from llm_models.models import LLMRole
        _, llm = get_llm_for_role(LLMRole.ROUTING)
        llm = _with_output_cap(llm, int(getattr(settings, "AGENT_CHART_MAX_TOKENS", 600)))
        try:
            # One attempt only: a chart is an extra, the answer must not wait for retries.
            llm = llm.model_copy(update={"max_retries": 0})
        except Exception:
            pass
        prompt = _PROMPT.format(question=question, kind=kind, n=len(rows),
                                columns=_describe_columns(cols, rows, numeric),
                                types=", ".join(CHART_TYPES),
                                map_styles=", ".join(MAP_STYLES),
                                boundaries=_boundaries_summary())
        limit = float(getattr(settings, "AGENT_CHART_TIMEOUT_S", 15))
        from agents.trace import submit, note
        try:
            resp = submit(_CHART_POOL, llm_call.invoke, llm, prompt, "chart design").result(timeout=limit)
        except _futures.TimeoutError:
            note(f"chart: design model took over {limit:.0f}s - used the simple chart instead")
            logger.warning("Chart design took over %ss; using shape-based fallback", limit)
            return None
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


def _coord_ok(rows, col, lo, hi) -> bool:
    """A real coordinate column: numbers inside the valid range, and mostly
    with decimals (counts and codes are whole numbers; coordinates aren't)."""
    vals = [_num(r.get(col)) for r in rows[:500] if r.get(col) not in (None, "")]
    if not vals or any(v is None or not lo <= v <= hi for v in vals):
        return False
    with_decimals = sum(1 for v in vals if abs(v - round(v)) > 1e-9)
    return with_decimals >= 0.5 * len(vals)


def _boundaries_summary() -> str:
    try:
        from datasources.models import MapLayer
        names = list(MapLayer.objects.filter(is_active=True).values_list("name", flat=True)[:10])
        return ("boundaries loaded: " + "; ".join(names)) if names else "no boundaries loaded"
    except Exception:
        return "no boundaries loaded"


def _latlon_ok(rows, lat, lon, cols) -> bool:
    return (lat in cols and lon in cols and lat != lon
            and _coord_ok(rows, lat, -90, 90) and _coord_ok(rows, lon, -180, 180))


def _features_from_rows(rows, geo_col, label, value, group, cap=3000):
    from datasources.geo import parse_geometry
    feats = []
    for r in rows:
        g = parse_geometry(r.get(geo_col))
        if not g:
            continue
        feats.append({"type": "Feature", "geometry": g, "properties": {
            "label": str(r.get(label)) if label else "",
            "value": _num(r.get(value)) if value else None,
            "group": str(r.get(group)) if group else None}})
        if len(feats) >= cap:
            break
    return {"type": "FeatureCollection", "features": feats}


def _features_from_regions(rows, region, label, value, note):
    """Shade loaded boundaries using area names in the data (matched by
    comparing names, not guessed)."""
    from datasources.geo import match_regions
    m = match_regions([r.get(region) for r in rows])
    if not m:
        note(f"chart: no loaded boundaries match the names in {region}")
        return None, ""
    totals: Dict[str, float] = {}
    for r in rows:
        k = str(r.get(region))
        if k in m["by_value"] and value:
            totals[k] = totals.get(k, 0.0) + (_num(r.get(value)) or 0.0)
    feats = []
    for k, f in m["by_value"].items():
        feats.append({"type": "Feature", "geometry": f.get("geometry"), "properties": {
            "label": k, "value": totals.get(k) if value else None, "group": None}})
    msg = ""
    if m["unmatched"]:
        shown = ", ".join(m["unmatched"][:5])
        msg = (f"{len(m['unmatched'])} area name(s) couldn't be found on the map "
               f"({shown}{'…' if len(m['unmatched']) > 5 else ''}).")
    note(f"chart: regions matched to '{m['layer'].name}' by '{m['property']}' "
         f"({int(m['rate'] * 100)}% of names)")
    return {"type": "FeatureCollection", "features": feats}, msg


def _map_spec(spec, cols, rows, numeric, kind, note):
    from datasources.geo import geometry_columns
    style = spec.get("map_style") if spec.get("map_style") in MAP_STYLES else None
    lat, lon = spec.get("lat"), spec.get("lon")
    to_lat, to_lon = spec.get("to_lat"), spec.get("to_lon")
    shapes = geometry_columns(cols, rows)
    geo = spec.get("geometry") if spec.get("geometry") in shapes else (shapes[0] if shapes else None)
    has_points = _latlon_ok(rows, lat, lon, cols)
    has_flows = has_points and _latlon_ok(rows, to_lat, to_lon, cols)
    region = spec.get("region") if spec.get("region") in cols else None
    label = spec.get("x") if spec.get("x") in cols and spec.get("x") not in (lat, lon, geo) else None
    value = next((c for c in (spec.get("y") or []) if c in numeric and c not in (lat, lon, to_lat, to_lon)), None)
    group = spec.get("series") if spec.get("series") in cols and spec.get("series") not in (lat, lon, label, value, geo) else None
    extra_note = ""

    def can(st):
        return {"points": has_points, "cluster": has_points, "heatmap": has_points,
                "flows": has_flows, "shapes": bool(geo),
                "choropleth": bool(value) and (bool(geo) or bool(region))}[st]

    wanted = style
    if not style or not can(style):
        # Closest style the data supports, in a sensible order.
        order = {"choropleth": ["shapes", "points"], "shapes": ["choropleth", "points"],
                 "flows": ["points"], "heatmap": ["points"], "cluster": ["points"]}.get(style or "", [])
        order += ["choropleth" if (region or geo) and value else "", "shapes" if geo else "",
                  "points" if has_points else ""]
        style = next((o for o in order if o and can(o)), None)
        if wanted and style and style != wanted:
            extra_note = f"A {wanted} map needs data this result doesn't have, so a {style} map is shown."
    if not style:
        note("chart: map requested but the result has no coordinates, shapes or matchable area names")
        return None
    if style == "points" and len(rows) > 1500:
        style = "cluster"

    base = {"kind": "chart", "type": "map", "map_style": style, "x": label or "",
            "y": [value] if value else [], "series": group,
            "title": str(spec.get("title") or "")[:120],
            "labels": {k: str(v) for k, v in (spec.get("labels") or {}).items() if k in cols},
            "note": " ".join(x for x in [str(spec.get("note") or ""), extra_note] if x)[:300]}

    if style in ("shapes", "choropleth"):
        if geo:
            fc = _features_from_rows(rows, geo, label or region, value, group)
            msg = ""
        else:
            fc, msg = _features_from_regions(rows, region, label, value, note)
            if fc is None:
                if has_points:
                    style = "points"
                    base["map_style"] = "points"
                    base["note"] = (base["note"] + " No loaded boundaries match these area names, "
                                    "so points are shown.").strip()
                else:
                    return None
        if style in ("shapes", "choropleth"):
            if msg:
                base["note"] = (base["note"] + " " + msg).strip()
            note(f"chart: map {style} areas={len(fc['features'])}" + (f" (asked for {kind!r})" if kind else ""))
            return {**base, "features": fc, "data": []}

    cap = 20000 if style == "heatmap" else 5000
    keep = [c for c in (lat, lon, to_lat, to_lon, label, value, group) if c]
    pts = [{k: r.get(k) for k in keep} for r in rows
           if _num(r.get(lat)) is not None and _num(r.get(lon)) is not None]
    note(f"chart: map {style} points={len(pts)} lat={lat} lon={lon}" + (f" (asked for {kind!r})" if kind else ""))
    return {**base, "lat": lat, "lon": lon,
            "to_lat": to_lat if style == "flows" else None,
            "to_lon": to_lon if style == "flows" else None,
            "data": pts[:cap], "truncated": len(pts) > cap}


def _design_chart(question: str, kind: str, cols: List[str], rows: List[dict]) -> Optional[dict]:
    from agents.trace import note
    numeric = _numeric_cols(cols, rows)
    spec = _ask_model(question, kind, cols, rows, numeric) or {}
    if not numeric and spec.get("type") != "map":
        note("chart: no numeric column in the result, table only")
        return None
    if spec.get("type") == "map":
        m = _map_spec(spec, cols, rows, numeric, kind, note)
        if m:
            return m
        spec["type"] = None
        spec["note"] = (spec.get("note") or "") or \
            "A map needs coordinates, shapes or area names that match loaded boundaries; this result has none, so another chart is shown."
        if not numeric:
            return None
    t = spec.get("type") if spec.get("type") in CHART_TYPES and spec.get("type") != "map" else None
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
