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
import time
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

# Token-coalescing thresholds. The LLM can emit 50-200 tokens/second.
# Sending one SSE frame per token is pure overhead: ~30 bytes of framing,
# a JSON encode, a thread-boundary crossing, and a network write — per
# token. Batching tokens into ~40 frames/second (every 25ms) keeps the
# perceived stream speed identical (the frontend already batches at 60fps
# via rAF) but roughly 5x less CPU and syscall work on the backend.
_TOKEN_FLUSH_MS = 25
_TOKEN_FLUSH_CHARS = 48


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
        #
        # Token events are coalesced into bursts (see _TOKEN_FLUSH_MS /
        # _TOKEN_FLUSH_CHARS) to cut SSE overhead ~5x. Non-token events
        # flush immediately so steps / tool_calls / approvals stay snappy.
        def _produce_events():
            try:
                # Warm-up comment — some proxies won't send bytes until
                # they see the first payload. SSE comment lines start with `:`.
                yield ": ok\n\n"
                yield _sse("open", {"conversation_id": conversation_id})

                token_buf: list = []
                last_flush = time.perf_counter()

                def _flush_tokens():
                    nonlocal token_buf, last_flush
                    if token_buf:
                        combined = "".join(token_buf)
                        token_buf = []
                        last_flush = time.perf_counter()
                        return _sse("token", {"type": "token",
                                              "content": combined})
                    return None

                for event in run_agent_stream(
                    user=request.user,
                    conversation_id=conversation_id,
                    message=message,
                    sources=request.data.get("sources"),
                ):
                    if event["type"] == "token":
                        token_buf.append(event.get("content", ""))
                        now = time.perf_counter()
                        time_up = (now - last_flush) * 1000 >= _TOKEN_FLUSH_MS
                        size_up = sum(len(t) for t in token_buf) >= _TOKEN_FLUSH_CHARS
                        if time_up or size_up:
                            frame = _flush_tokens()
                            if frame:
                                yield frame
                    else:
                        # A non-token event is a milestone the UI needs
                        # immediately — flush pending tokens first, then
                        # send the event.
                        frame = _flush_tokens()
                        if frame:
                            yield frame
                        yield _sse(event["type"], event)

                # Drain any trailing tokens before closing.
                frame = _flush_tokens()
                if frame:
                    yield frame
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
