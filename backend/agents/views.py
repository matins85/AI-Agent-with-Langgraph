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
from asgiref.sync import sync_to_async
from django.http import StreamingHttpResponse, JsonResponse
from rest_framework.views import APIView
from rest_framework import permissions

from .graph import run_agent_stream, run_agent_sync

logger = logging.getLogger(__name__)

# Sentinel value for "generator exhausted", used with the 2-arg form of
# next() so StopIteration doesn't have to be marshalled across the thread
# boundary (which asyncio handles awkwardly).
_DONE = object()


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

        # --- the SYNCHRONOUS event producer -------------------------------
        # run_agent_stream calls Django ORM + LangGraph + Ollama; all of
        # those are synchronous, so the producer must stay sync too.
        def _produce_events():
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

        # --- ASYNC bridge -------------------------------------------------
        # Under ASGI/uvicorn, StreamingHttpResponse can only flush per-yield
        # when its iterable is an ASYNC iterator. Giving it a plain sync
        # generator makes Django run the WHOLE thing in a worker thread
        # and send the response all at once — which is exactly the
        # buffering we're trying to escape, and what caused the warning:
        #   "StreamingHttpResponse must consume synchronous iterators in
        #    order to serve them asynchronously."
        #
        # The async wrapper here pulls one item from the sync producer at
        # a time via sync_to_async, yielding it to the event loop between
        # each pull. That means every token the LLM emits is flushed to
        # the socket within a few ms of being produced, instead of waiting
        # for the whole response to finish.
        async def event_generator():
            sync_gen = _produce_events()
            pull = sync_to_async(next, thread_sensitive=True)
            while True:
                item = await pull(sync_gen, _DONE)
                if item is _DONE:
                    break
                yield item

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
