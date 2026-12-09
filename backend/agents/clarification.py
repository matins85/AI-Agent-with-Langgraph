"""Asking the user what a word means when the data can't tell us.

Flow:
  1. The data lookup finds the user filtered on a word that matches no
     real value (or several that mean different things).
  2. We ask a specific question listing REAL values as options, and store
     the pending question on the assistant message (attachments).
  3. On the user's next message we try to read it as an answer: an option
     number, an option's text, or another real value of that column.
     If it is an answer it is used in this conversation (and saved as a
     ValueAlias for other conversations only if AGENT_REMEMBER_MEANINGS is on) so nobody is asked
     again in this conversation, and re-run the ORIGINAL question. If it
     isn't a clear pick, the understanding step decides by meaning whether
     it answers the question, asks about it, or is a new request.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ATTACHMENT_TYPE = "clarification"


def clarification_text(c: Dict[str, Any]) -> str:
    if c.get("kind") == "source":
        listed = "\n".join(f"{i}. {o}" for i, o in enumerate(c.get("options") or [], 1))
        return ("I found matching data in more than one place, and the answers differ:\n\n"
                f"{listed}\n\nWhich one should I use? Pick a number or name.")
    term, label, options = c.get("term", ""), c.get("label") or "", c.get("options") or []
    where = f" in {label}" if label else " in the data"
    if options:
        listed = "\n".join(f"{i}. {o}" for i, o in enumerate(options, 1))
        return (f"I couldn't find \"{term}\"{where}, so I don't want to guess. "
                f"These are the closest values I can see:\n\n{listed}\n\n"
                f"Which one did you mean? Pick a number, or type the value you meant.")
    return (f"I couldn't find \"{term}\"{where}, so I don't want to guess. "
            f"What did you mean by \"{term}\"?")


def make_attachment(c: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": ATTACHMENT_TYPE, "resolved": False, "kind": c.get("kind") or "value",
            "source_ids": c.get("source_ids") or {},
            "term": c.get("term"), "column_id": c.get("column_id"),
            "label": c.get("label"), "options": c.get("options") or [],
            "question": c.get("question")}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (s or "").lower())).strip()


def _read_answer(reply: str, pending: Dict[str, Any]) -> List[str]:
    """Return the real values the reply points to, or [] if it isn't an answer."""
    options = pending.get("options") or []
    r = _norm(reply)
    if not r:
        return []
    # Option numbers ("2", "1, 3"): the reply is digits plus at most short
    # connecting words — decided by shape, not by any particular word.
    nums = re.findall(r"\d+", r)
    words = r.split()
    if nums and all(w.isdigit() or len(w) <= 3 for w in words):
        picked = [options[int(n) - 1] for n in nums if 1 <= int(n) <= len(options)]
        if picked:
            return picked
    # Option text, exactly or mentioned in the reply
    exact = [o for o in options if _norm(o) == r]
    if exact:
        return exact
    mentioned = [o for o in options if _norm(o) and re.search(rf"\b{re.escape(_norm(o))}\b", r)]
    if mentioned:
        return mentioned
    # Any other known value of that column, or a live lookup for names.
    col_id = pending.get("column_id")
    if col_id:
        from datasources.models import SchemaColumn
        from datasources.value_hints import known_values
        col = SchemaColumn.objects.filter(pk=col_id).first()
        vals = known_values(col) if col else []
        hit = [v for v in vals if _norm(v) == r]
        if not hit:
            hit = [v for v in vals if _norm(v) and re.search(rf"\b{re.escape(_norm(v))}\b", r)]
        if not hit:
            hit = _live_lookup(col_id, r)
        return hit
    return []


def resolve_pending(conversation, reply: str, user, exclude_message_id=None) -> Optional[Dict[str, Any]]:
    """If the last assistant message asked a clarification, try to resolve it.

    Returns {"question", "term", "values"} when the reply clearly picked
    one of the offered options, {"undecided": True, ...} when it didn't
    (the understanding step then decides by meaning whether it answers
    the question or is a new request), or None when nothing was pending."""
    from conversations.models import Message, MessageRole
    last = (Message.objects.filter(conversation=conversation, role=MessageRole.ASSISTANT)
            .exclude(pk=exclude_message_id).order_by("-created_at").first())
    if not last or not isinstance(last.attachments, list):
        return None
    idx = next((i for i, a in enumerate(last.attachments)
                if isinstance(a, dict) and a.get("type") == ATTACHMENT_TYPE
                and not a.get("resolved")), None)
    if idx is None:
        return None
    pending = last.attachments[idx]
    values = _read_answer(reply, pending)
    attachments = list(last.attachments)
    if pending.get("kind") == "source":
        ids = [pending.get("source_ids", {}).get(v) for v in values]
        ids = [i for i in ids if i]
        if not ids:
            # Not a clear pick: the understanding step decides by meaning.
            return _undecided(last, idx, pending)
        attachments[idx] = {**pending, "resolved": True, "outcome": "answered", "values": values}
        last.attachments = attachments
        last.save(update_fields=["attachments"])
        return {"question": pending.get("question") or "", "term": None,
                "values": [], "datasource_ids": ids}
    if not values:
        # Not one of the options: whether it answers the question or is a
        # new request is decided by meaning in the understanding step.
        return _undecided(last, idx, pending)

    _remember_meaning(pending, values, user)
    attachments[idx] = {**pending, "resolved": True, "outcome": "answered", "values": values}
    last.attachments = attachments
    last.save(update_fields=["attachments"])
    return {"question": pending.get("question") or "", "term": pending.get("term"),
            "values": values}


def _remember_meaning(pending: Dict[str, Any], values: List[str], user) -> None:
    """Save what the user said a word means, for OTHER conversations too.
    Off unless AGENT_REMEMBER_MEANINGS is on: by default an answer is used
    only inside the conversation where it was given."""
    from django.conf import settings
    if not getattr(settings, "AGENT_REMEMBER_MEANINGS", False) or not pending.get("column_id"):
        return
    try:
        from datasources.models import ValueAlias
        from datasources.value_hints import normalize
        ValueAlias.objects.update_or_create(
            column_id=pending["column_id"], alias=normalize(pending.get("term", "")),
            defaults={"values": values, "source": "user",
                      "created_by": user if getattr(user, "pk", None) else None},
        )
    except Exception:
        logger.warning("Could not save confirmed meaning", exc_info=True)


def _undecided(last, idx, pending) -> Dict[str, Any]:
    """The reply wasn't a clear pick. Nothing is changed yet; the
    understanding step reads the reply and decides what it is."""
    return {"undecided": True, "message_id": str(last.pk), "index": idx,
            "pending": pending, "asked": clarification_text(pending)}


def finalize_pending(undecided: Dict[str, Any], reply_kind: str, picked: List[str],
                     reply: str, user, carry_to_message_id=None) -> Optional[Dict[str, Any]]:
    """Close the waiting question using the understanding step's decision.

    reply_kind: "answer" (it gives what was asked), "follow_up" (it asks
    something about the question first — the question moves to this
    turn's reply so the user can still answer it next), "new_request"
    (something else; the question is closed) or "none" (left as is).
    picked: the offered options the user chose, as the model read them.
    Returns the resumed clarification when the message answered it."""
    from conversations.models import Message
    pending = undecided.get("pending") or {}
    try:
        last = Message.objects.get(pk=undecided.get("message_id"))
        attachments = list(last.attachments or [])
        idx = int(undecided.get("index"))
        if idx >= len(attachments) or attachments[idx].get("resolved"):
            return None
    except Exception:
        logger.warning("Pending question no longer found", exc_info=True)
        return None

    def _save(update):
        attachments[idx] = {**pending, "resolved": True, **update}
        last.attachments = attachments
        last.save(update_fields=["attachments"])

    if reply_kind == "new_request":
        _save({"outcome": "dismissed"})
        return None
    if reply_kind == "follow_up":
        if carry_to_message_id:
            try:
                nxt = Message.objects.get(pk=carry_to_message_id)
                nxt.attachments = list(nxt.attachments or []) + [dict(pending, resolved=False)]
                nxt.save(update_fields=["attachments"])
                _save({"outcome": "followed_up"})
            except Exception:
                logger.warning("Could not carry the question forward", exc_info=True)
        return None
    if reply_kind != "answer":
        return None   # no clear decision: leave the question as it was

    options = pending.get("options") or []
    by_norm = {_norm(o): o for o in options}
    chosen = []
    for p in picked or []:
        o = by_norm.get(_norm(str(p)))
        if o and o not in chosen:
            chosen.append(o)

    if pending.get("kind") == "source":
        ids = [pending.get("source_ids", {}).get(v) for v in chosen]
        ids = [i for i in ids if i]
        _save({"outcome": "answered" if ids else "explained", "values": chosen,
               "meaning": reply.strip()})
        out = {"question": pending.get("question") or "", "term": None,
               "values": [], "meaning": "" if ids else reply.strip()}
        if ids:
            out["datasource_ids"] = ids
        return out

    if chosen:
        _remember_meaning(pending, chosen, user)
        _save({"outcome": "answered", "values": chosen})
        return {"question": pending.get("question") or "", "term": pending.get("term"),
                "values": chosen}
    _save({"outcome": "explained", "meaning": reply.strip()})
    return {"question": pending.get("question") or "", "term": pending.get("term"),
            "values": [], "meaning": reply.strip()}


def question_with_answer(resumed: Dict[str, Any]) -> str:
    """The original question plus what the user told us, so the query
    writer sees the meaning directly."""
    q = resumed.get("question") or ""
    term = resumed.get("term") or ""
    if resumed.get("values"):
        meant = ", ".join(repr(v) for v in resumed["values"])
    else:
        meant = resumed.get("meaning") or ""
    return f'{q}\n(By "{term}" I mean: {meant})' if meant else q


def _live_lookup(column_id: int, reply_norm: str) -> List[str]:
    """For name-type columns (values not stored): is the reply a real value?"""
    try:
        from datasources.models import SchemaColumn
        from datasources.connectors import get_connector
        col = SchemaColumn.objects.select_related("table__datasource").get(pk=column_id)
        conn = get_connector(col.table.datasource)
        found = conn.search_values(col.table.schema_name, col.table.table_name,
                                   col.name, [reply_norm], limit=20)
        return [str(v) for v, _ in found if _norm(str(v)) == reply_norm]
    except Exception:
        return []
