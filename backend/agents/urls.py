from django.urls import path
from .views import ChatStreamView, ChatSendView

urlpatterns = [
    # POST a message, get an SSE stream of agent steps + response tokens
    path("chat/stream", ChatStreamView.as_view(), name="chat-stream"),
    # POST a message and get the finished response (no streaming)
    path("chat/send", ChatSendView.as_view(), name="chat-send"),
]
