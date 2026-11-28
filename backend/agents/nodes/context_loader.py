"""Load conversation history and any referenced past conversations."""
from __future__ import annotations
from typing import Dict, Any, List

from conversations.models import Conversation, Message
from ._emit import run_node


def context_loader(state: Dict[str, Any]) -> Dict[str, Any]:
    """Load the last N messages from the active conversation into state."""
    def _work(s):
        conv_id = s.get("conversation_id")
        history: List[Dict[str, str]] = []
        if conv_id:
            qs = (Message.objects
                  .filter(conversation_id=conv_id)
                  .exclude(id=s.get("message_id"))
                  .order_by("-created_at")[:20])
            history = list(reversed([
                {"role": m.role, "content": m.content} for m in qs
            ]))
        return {"history": history}

    return run_node("context_loader",
                    "Loading conversation history",
                    _work, state)
