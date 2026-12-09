"""Geometry helpers for maps.

* parse_geometry: recognise a shape in any common format, by its structure:
  GeoJSON (object or text, geometry or Feature — also how MongoDB stores
  geo fields), WKT text, or PostGIS binary (hex WKB). WKT/WKB need shapely.
* Boundary layers (MapLayer) and region matching: a column of region names
  is matched to the layer + property whose names actually overlap with the
  values (exact after normalising, then close spelling). Nothing guesses
  from column or property names.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings

logger = logging.getLogger(__name__)

_GEOM_TYPES = {"Point", "MultiPoint", "LineString", "MultiLineString",
               "Polygon", "MultiPolygon", "GeometryCollection"}
_WKT_RE = re.compile(r"^\s*(SRID=\d+;\s*)?(MULTI)?(POINT|LINESTRING|POLYGON)|^\s*GEOMETRYCOLLECTION", re.I)
_HEX_RE = re.compile(r"^[0-9a-fA-F]{18,}$")


def parse_geometry(v: Any) -> Optional[Dict[str, Any]]:
    """Return a GeoJSON geometry dict, or None if v isn't a shape."""
    if v is None:
        return None
    if isinstance(v, dict):
        if v.get("type") == "Feature":
            return parse_geometry(v.get("geometry"))
        if v.get("type") in _GEOM_TYPES and ("coordinates" in v or "geometries" in v):
            return v
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        return _from_wkb(bytes(v))
    if isinstance(v, str):
        s = v.strip()
        if s.startswith("{"):
            try:
                return parse_geometry(json.loads(s))
            except ValueError:
                return None
        if _WKT_RE.match(s):
            return _from_wkt(re.sub(r"^\s*SRID=\d+;\s*", "", s))
        if _HEX_RE.match(s) and len(s) % 2 == 0:
            return _from_wkb(bytes.fromhex(s))
    return None


def _from_wkt(s: str):
    try:
        from shapely import wkt
        from shapely.geometry import mapping
        return dict(mapping(wkt.loads(s)))
    except Exception:
        return None


def _from_wkb(b: bytes):
    try:
        from shapely import wkb
        from shapely.geometry import mapping
        return dict(mapping(wkb.loads(b)))
    except Exception:
        return None


def geometry_columns(cols: List[str], rows: List[dict]) -> List[str]:
    """Columns whose values are (almost all) shapes."""
    out = []
    for c in cols:
        vals = [r.get(c) for r in rows[:200] if r.get(c) not in (None, "")]
        if vals and sum(1 for v in vals if parse_geometry(v)) >= 0.8 * len(vals):
            out.append(c)
    return out


# ----------------------------------------------------------------------
# Boundary layers
# ----------------------------------------------------------------------
def norm_name(s: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", str(s or "").lower())).strip()


def to_feature_collection(data: Any) -> Dict[str, Any]:
    """Accept a FeatureCollection, a Feature, a list of Features or a bare
    geometry, and return a FeatureCollection (raises ValueError otherwise)."""
    if isinstance(data, str):
        data = json.loads(data)
    if isinstance(data, list):
        data = {"type": "FeatureCollection", "features": data}
    if isinstance(data, dict) and data.get("type") == "Feature":
        data = {"type": "FeatureCollection", "features": [data]}
    if isinstance(data, dict) and data.get("type") in _GEOM_TYPES:
        data = {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": data, "properties": {}}]}
    if not (isinstance(data, dict) and data.get("type") == "FeatureCollection"
            and isinstance(data.get("features"), list) and data["features"]):
        raise ValueError("Not a GeoJSON FeatureCollection with features.")
    return data


def text_properties(fc: Dict[str, Any]) -> List[str]:
    """Properties that hold a text value in (almost) every feature."""
    feats = fc.get("features") or []
    counts: Dict[str, int] = {}
    for f in feats:
        for k, v in (f.get("properties") or {}).items():
            if isinstance(v, str) and v.strip():
                counts[k] = counts.get(k, 0) + 1
    return [k for k, n in counts.items() if n >= 0.9 * len(feats)]


def save_layer(name: str, source: str, data: Any):
    from .models import MapLayer
    fc = to_feature_collection(data)
    return MapLayer.objects.create(name=name, source=source[:300], geojson=fc,
                                   name_properties=text_properties(fc),
                                   feature_count=len(fc["features"]))


def match_regions(values: List[Any]) -> Optional[Dict[str, Any]]:
    """Find the boundary layer + property whose names match these values.

    Returns {layer, property, by_value: {original value -> feature}, rate,
    unmatched: [...]} or None when nothing matches well enough
    (MAP_REGION_MIN_MATCH, default 0.6)."""
    from .models import MapLayer
    min_rate = float(getattr(settings, "MAP_REGION_MIN_MATCH", 0.6))
    fuzzy = float(getattr(settings, "MAP_REGION_FUZZY", 0.88))
    distinct = list({str(v): v for v in values if v not in (None, "")}.values())
    if not distinct:
        return None
    best = None
    for layer in MapLayer.objects.filter(is_active=True):
        feats = (layer.geojson or {}).get("features") or []
        for prop in layer.name_properties or text_properties(layer.geojson or {}):
            index: Dict[str, Any] = {}
            for f in feats:
                n = norm_name((f.get("properties") or {}).get(prop))
                if n:
                    index.setdefault(n, f)
            if not index:
                continue
            names = list(index.keys())
            by_value, unmatched = {}, []
            for v in distinct:
                n = norm_name(v)
                f = index.get(n)
                if f is None:
                    close = difflib.get_close_matches(n, names, n=1, cutoff=fuzzy)
                    f = index[close[0]] if close else None
                if f is None:
                    unmatched.append(str(v))
                else:
                    by_value[str(v)] = f
            rate = len(by_value) / len(distinct)
            if best is None or rate > best["rate"]:
                best = {"layer": layer, "property": prop, "by_value": by_value,
                        "rate": rate, "unmatched": unmatched}
    if best and best["rate"] >= min_rate:
        return best
    return None


def import_geoboundaries(iso3: str, level: str) -> Any:
    """Download open administrative boundaries from geoBoundaries
    (https://www.geoboundaries.org) for a country (ISO3 code) and level
    (ADM0..ADM5), simplified for web maps, and save them as a layer."""
    import httpx
    iso3, level = iso3.upper(), level.upper()
    meta_url = f"https://www.geoboundaries.org/api/current/gbOpen/{iso3}/{level}/"
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        meta = client.get(meta_url)
        meta.raise_for_status()
        info = meta.json()
        if isinstance(info, list):
            info = info[0]
        url = info.get("simplifiedGeometryGeoJSON") or info.get("gjDownloadURL")
        if not url:
            raise ValueError("geoBoundaries did not return a download link.")
        data = client.get(url)
        data.raise_for_status()
    name = f"{info.get('boundaryName') or iso3} {level} ({info.get('boundarySource') or 'geoBoundaries'})"
    return save_layer(name, url, data.json())
