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
        return Conversation.objects.filter(user=self.request.user, is_archived=False)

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
    queryset = ApprovalRequest.objects.all()
    serializer_class = ApprovalRequestSerializer
    permission_classes = [permissions.IsAuthenticated]
