"""Helper to emit a streaming event from a node + persist an AgentStep.

Every node calls `emit_step` to:
  - Tell the SSE channel we're starting / finishing
  - Save a durable record so the thinking panel can be replayed later
"""
from __future__ import annotations
import time
from typing import Any, Dict, Callable, Optional

from django.utils import timezone

from conversations.models import AgentStep, StepStatus


def emit_step(state: Dict[str, Any], node_name: str, summary: str = "", **extra):
    """Append a streaming step event to the state's events list."""
    state.setdefault("events", []).append({
        "type": "step",
        "node": node_name,
        "status": "running",
        "summary": summary,
        "timestamp": time.time(),
        **extra,
    })


def finish_step(state: Dict[str, Any], node_name: str, status: str = "complete",
                summary: str = "", details: Optional[Dict] = None, **extra):
    """Append the 'complete' half of a step event."""
    state.setdefault("events", []).append({
        "type": "step",
        "node": node_name,
        "status": status,
        "summary": summary,
        "timestamp": time.time(),
        **extra,
    })
    # Also persist to DB for replay
    message_id = state.get("message_id")
    if message_id:
        try:
            AgentStep.objects.create(
                message_id=message_id,
                node_name=node_name,
                status=status,
                summary=summary,
                details=details or {},
                completed_at=timezone.now(),
            )
        except Exception:
            pass  # don't break the pipeline if audit fails


def emit_tool_call(state: Dict[str, Any], tool: str, input_data: Any, output: Any = None):
    state.setdefault("events", []).append({
        "type": "tool_call",
        "tool": tool,
        "input": input_data,
        "output": output,
        "timestamp": time.time(),
    })


def emit_token(state: Dict[str, Any], content: str):
    state.setdefault("events", []).append({
        "type": "token",
        "content": content,
        "timestamp": time.time(),
    })


def run_node(node_name: str, summary: str, fn: Callable[[Dict[str, Any]], Dict[str, Any]],
             state: Dict[str, Any]) -> Dict[str, Any]:
    """Wrap a node's work with timing + event emission.

    Nodes that want finer control (streaming tokens, multiple sub-steps)
    can skip this wrapper and call emit_step/finish_step themselves.
    """
    emit_step(state, node_name, summary)
    try:
        update = fn(state) or {}
        finish_step(state, node_name, "complete", summary, details={"keys": list(update.keys())})
        return update
    except Exception as exc:
        finish_step(state, node_name, "failed", f"{summary} — {exc.__class__.__name__}: {exc}")
        raise
