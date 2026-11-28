"""Model Selector — picks which LLM each downstream node should use."""
from __future__ import annotations
from typing import Dict, Any

from ._emit import run_node


def model_selector(state: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve the preferred model IDs for each role, caching the choice in state."""
    def _work(s):
        from llm_models.models import LLMModel, LLMRole

        selected = {}
        for role in (LLMRole.REASONING, LLMRole.SQL, LLMRole.ROUTING, LLMRole.VALIDATION):
            qs = LLMModel.objects.filter(role=role, is_active=True).order_by("priority")
            healthy = [m for m in qs if m.last_health_status in {"healthy", "unknown"}]
            if healthy:
                m = healthy[0]
                selected[role] = {
                    "id": m.id, "name": m.name, "provider": m.provider,
                    "model_id": m.model_id,
                }

        return {"chosen_llms": selected}

    return run_node("model_selector",
                    "Selecting models by role",
                    _work, state)
