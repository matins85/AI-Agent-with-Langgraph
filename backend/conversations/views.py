from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Conversation, Message, ApprovalRequest
from .serializers import (
    ConversationSerializer, MessageSerializer, ApprovalRequestSerializer,
)


class ConversationListCreateView(generics.ListCreateAPIView):
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # Pinned first, then most recent activity (like a chat sidebar).
        return (Conversation.objects.filter(user=self.request.user, is_archived=False)
                .order_by("-is_pinned", "-updated_at"))

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class ConversationDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Conversation.objects.filter(user=self.request.user)


class MessageListView(generics.ListAPIView):
    serializer_class = MessageSerializer
    permission_classes = [permissions.IsAuthenticated]
    # A conversation is opened whole; paging at 20 cut long ones short.
    pagination_class = None

    def get_queryset(self):
        return Message.objects.filter(
            conversation_id=self.kwargs["pk"],
            conversation__user=self.request.user,
        ).prefetch_related("steps")


class MessageFeedbackView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        try:
            message = Message.objects.get(pk=pk, conversation__user=request.user)
        except Message.DoesNotExist:
            return Response({"error": "not found"}, status=404)

        rating = request.data.get("rating")
        correction = request.data.get("correction", "")
        if rating is not None:
            message.rating = int(rating)
        if correction:
            message.correction = correction
        message.save(update_fields=["rating", "correction"])

        # TODO: feed this into the agent's learning memory
        return Response({"status": "recorded"})


class ApprovalRequestDetailView(generics.RetrieveUpdateAPIView):
    """Approvals API.

    GET:   read one approval row
    PATCH: the frontend sends {status: "approved" | "rejected", user_edit?, rejection_reason?}

    When status transitions pending → approved we MUST actually run the
    mutation. Previously the PATCH just updated the row and nothing
    happened — the user saw "Approved — executing..." forever. We fix
    that here by invoking `resume_after_approval` synchronously and
    writing a follow-up assistant Message with the result so the
    frontend can show what changed.
    """
    queryset = ApprovalRequest.objects.all()
    serializer_class = ApprovalRequestSerializer
    permission_classes = [permissions.IsAuthenticated]

    def update(self, request, *args, **kwargs):
        self._result_message = None
        response = super().update(request, *args, **kwargs)
        if self._result_message is not None:
            from .serializers import MessageSerializer
            response.data["result_message"] = MessageSerializer(self._result_message).data
        return response

    def perform_update(self, serializer):
        before = self.get_object()
        old_status = before.status
        approval = serializer.save()
        new_status = approval.status

        # Only act on the pending → approved transition. Rejections and
        # repeat PATCHes don't re-run anything.
        if old_status != "pending" or new_status != "approved":
            return

        from agents.graph import resume_after_approval
        try:
            result_state = resume_after_approval(str(approval.id))
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception("Approval execution failed")
            approval.refresh_from_db()
            if approval.status == "approved":
                approval.status = "failed"
                approval.execution_result = {"error": str(exc)[:500]}
                approval.save(update_fields=["status", "execution_result"])
            return

        # Re-read so the serializer picks up status/execution_result set
        # inside execute_mutation.
        approval.refresh_from_db()

        # Create a follow-up assistant message so the chat shows the
        # outcome, not just a silent DB update. The frontend's React
        # Query will invalidate on success and refetch the conversation.
        try:
            mutation_result = result_state.get("mutation_result") or {}
            if mutation_result.get("success"):
                body = (
                    f"Done — the {mutation_result.get('operation', 'change')} "
                    f"was applied. {mutation_result.get('rowcount', 0)} "
                    f"row(s) affected."
                )
            else:
                body = (
                    f"The change was **not** applied. "
                    f"{mutation_result.get('error', 'Unknown error.')}"
                )
            self._result_message = Message.objects.create(
                conversation=approval.message.conversation,
                role="assistant",
                content=body,
                sources=[{
                    "kind": "database",
                    "datasource_name": (approval.target or "").split(":", 1)[0],
                    "query": approval.user_edit or approval.planned_query,
                    "operation": approval.action_type,
                    "rowcount": mutation_result.get("rowcount"),
                }],
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Failed to write follow-up message")
