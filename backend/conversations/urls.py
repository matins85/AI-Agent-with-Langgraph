from django.urls import path
from .views import (
    ConversationListCreateView, ConversationDetailView,
    MessageListView, MessageFeedbackView,
    ApprovalRequestDetailView,
)

urlpatterns = [
    path("", ConversationListCreateView.as_view(), name="conversation-list"),
    path("<uuid:pk>", ConversationDetailView.as_view(), name="conversation-detail"),
    path("<uuid:pk>/messages", MessageListView.as_view(), name="conversation-messages"),
    path("messages/<uuid:pk>/feedback", MessageFeedbackView.as_view(), name="message-feedback"),
    path("approvals/<uuid:pk>", ApprovalRequestDetailView.as_view(), name="approval-detail"),
]
