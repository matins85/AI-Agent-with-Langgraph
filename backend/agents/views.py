"""
SSE endpoint for streaming LangGraph agent events to the frontend.

The frontend opens a POST (or GET with query params) to /agents/chat/stream
and receives Server-Sent Events as the graph runs:

    event: step
    data: {"node": "router", "status": "running", "summary": "Classifying..."}

    event: step
    data: {"node": "router", "status": "complete", "decision": "analytics"}

    event: tool_call
    data: {"tool": "sql_query", "input": {...}}

    event: token
    data: {"content": "Based "}

    event: complete
    data: {"message_id": "..."}
"""
import json
import logging
from django.http import StreamingHttpResponse, JsonResponse
from rest_framework.views import APIView
from rest_framework import permissions

from .graph import run_agent_stream, run_agent_sync

logger = logging.getLogger(__name__)


def _sse(event: str, data: dict) -> str:
    """Format a payload as a Server-Sent Event frame."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


class ChatStreamView(APIView):
    """POST a user message, get back an SSE stream of agent events."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        conversation_id = request.data.get("conversation_id")
        message = request.data.get("message", "")

        if not message:
            return JsonResponse({"error": "message is required"}, status=400)

        def event_generator():
            try:
                # Warm-up comment — some proxies won't send bytes until
                # they see the first payload. SSE comment lines start with `:`.
                yield ": ok\n\n"
                yield _sse("open", {"conversation_id": conversation_id})
                for event in run_agent_stream(
                    user=request.user,
                    conversation_id=conversation_id,
                    message=message,
                ):
                    yield _sse(event["type"], event)
                yield _sse("close", {})
            except Exception as exc:
                logger.exception("Agent stream failed")
                yield _sse("error", {"message": str(exc)})

        response = StreamingHttpResponse(event_generator(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        # X-Accel-Buffering disables nginx response buffering in prod. Harmless in dev.
        response["X-Accel-Buffering"] = "no"
        # NOTE: do NOT set Connection: keep-alive — it's a hop-by-hop header; WSGI refuses it.
        return response


class ChatSendView(APIView):
    """POST a user message, get the complete response once ready."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        conversation_id = request.data.get("conversation_id")
        message = request.data.get("message", "")

        if not message:
            return JsonResponse({"error": "message is required"}, status=400)

        result = run_agent_sync(
            user=request.user,
            conversation_id=conversation_id,
            message=message,
        )
        return JsonResponse(result)
