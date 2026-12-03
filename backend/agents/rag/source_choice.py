"""Choosing WHICH data source a question should run against.

Evidence, all taken from the user's own data and conversation:
  - how well each source's tables match the question (enriched meanings),
  - the source's own name appearing in the question,
  - the source used for the previous answer in this conversation
    (follow-up questions usually continue on the same data).
No built-in preference for any kind of source.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from django.conf import settings


def _norm(s: str) -> str:
    return " " + re.sub(r"[^\w]+", " ", (s or "").lower()).replace("_", " ").strip() + " "


def rank_sources(question: str, tables: List[Dict[str, Any]],
                 prefer_ds_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Group matched tables by data source and score each source."""
    name_bonus = float(getattr(settings, "AGENT_SOURCE_NAME_BONUS", 0.3))
    follow_bonus = float(getattr(settings, "AGENT_SOURCE_FOLLOWUP_BONUS", 0.05))
    q = _norm(question)
    by_ds: Dict[str, Dict[str, Any]] = {}
    for t in tables:
        ds = by_ds.setdefault(t["datasource_id"], {
            "datasource_id": t["datasource_id"], "name": t.get("datasource_name") or "",
            "tables": [], "best": None,
        })
        ds["tables"].append(t)
        sc = t.get("score")
        if sc is not None and (ds["best"] is None or sc > ds["best"]):
            ds["best"] = sc
    out = []
    for ds in by_ds.values():
        score = ds["best"] or 0.0
        reasons = []
        name = _norm(ds["name"]).strip()
        if len(name) >= 3 and f" {name} " in q:
            score += name_bonus
            reasons.append("named in question")
        if prefer_ds_id and str(ds["datasource_id"]) == str(prefer_ds_id):
            score += follow_bonus
            reasons.append("used for previous answer")
        out.append({**ds, "score": round(score, 4), "reasons": reasons})
    out.sort(key=lambda d: -d["score"])
    return out


def sources_to_try(ranked: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The best source, plus the runner-up when it is too close to call."""
    if not ranked:
        return []
    margin = float(getattr(settings, "AGENT_SOURCE_MARGIN", 0.04))
    picks = [ranked[0]]
    if len(ranked) > 1 and ranked[0]["score"] - ranked[1]["score"] <= margin:
        picks.append(ranked[1])
    return picks


def previous_source(conversation_id: Optional[str], exclude_message_id=None) -> Optional[str]:
    """Data source used by the last answer in this conversation, if any."""
    if not conversation_id:
        return None
    try:
        from conversations.models import Message, MessageRole
        last = (Message.objects.filter(conversation_id=conversation_id, role=MessageRole.ASSISTANT)
                .exclude(pk=exclude_message_id).exclude(sources=[])
                .order_by("-created_at").first())
        for src in (last.sources or []) if last else []:
            if isinstance(src, dict) and src.get("kind") == "database" and src.get("datasource_id"):
                return str(src["datasource_id"])
    except Exception:
        return None
    return None
