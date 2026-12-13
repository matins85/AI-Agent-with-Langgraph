"""Memory update — persist the final response and scores to the Message row."""
from __future__ import annotations
from typing import Dict, Any

from conversations.models import Message
from ._emit import run_node


from common.jsonsafe import to_json_safe

def memory_update(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        message_id = s.get("message_id")
        if not message_id:
            return {}
        try:
            msg = Message.objects.get(pk=message_id)
        except Message.DoesNotExist:
            return {}

        msg.content = s.get("response", msg.content)
        msg.scores = to_json_safe(s.get("scores", {}))
        msg.reformulated_query = s.get("reformulated_message", "")
        # Merge, never overwrite: a pending clarification question (and any
        # approval/chart already saved on this message) must survive, or the
        # agent forgets it asked something by the time the user replies.
        new = list(s.get("attachments") or [])
        kept = [x for x in (msg.attachments or [])
                if isinstance(x, dict) and x.get("type") == "clarification"]
        msg.attachments = to_json_safe(new + kept)
        msg.save(update_fields=["content", "scores", "reformulated_query", "attachments"])
        return {}

    return run_node("memory_update",
                    "Saving to memory",
                    _work, state)
