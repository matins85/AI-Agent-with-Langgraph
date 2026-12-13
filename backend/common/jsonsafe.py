"""Make any value safe to store in a JSON field.

Database rows can hold dates, times, decimals, UUIDs, bytes, MongoDB ids,
sets and NaN — none of which plain JSON accepts. Everything that saves
data values into a JSON field goes through to_json_safe().
"""
from __future__ import annotations

import base64
import datetime as _dt
import decimal
import math
import uuid
from typing import Any


def to_json_safe(value: Any, _depth: int = 0) -> Any:
    if _depth > 50:
        return str(value)
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        if value != value:      # an empty date from pandas (NaT) is not equal to itself
            return None
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, decimal.Decimal):
        f = float(value)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        b = bytes(value)
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(b).decode("ascii")
    if isinstance(value, dict):
        return {str(k): to_json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json_safe(v, _depth + 1) for v in value]
    # MongoDB's internal Timestamp: a moment in time.
    as_dt = getattr(value, "as_datetime", None)
    if callable(as_dt):
        try:
            return as_dt().isoformat()
        except Exception:
            pass
    # numpy scalars, MongoDB ObjectId/Decimal128, etc.
    for attr in ("item", "to_decimal"):
        fn = getattr(value, attr, None)
        if callable(fn):
            try:
                return to_json_safe(fn(), _depth + 1)
            except Exception:
                pass
    return str(value)
