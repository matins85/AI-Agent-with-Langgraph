from rest_framework import serializers
from .models import Conversation, Message, AgentStep, ApprovalRequest


class AgentStepSerializer(serializers.ModelSerializer):
    class Meta:
        model = AgentStep
        fields = ["id", "node_name", "status", "summary", "details",
                  "tool_name", "tool_input", "tool_output",
                  "started_at", "completed_at", "duration_ms"]


class MessageSerializer(serializers.ModelSerializer):
    steps = AgentStepSerializer(many=True, read_only=True)
    approvals = serializers.SerializerMethodField()

    def get_approvals(self, obj):
        """Approval cards for this message, so they survive a reload."""
        from agents.nodes.mutation import approval_event
        return [approval_event(a) for a in obj.approval_requests.all().order_by("created_at")]

    class Meta:
        model = Message
        fields = ["id", "conversation", "role", "content",
                  "original_query", "reformulated_query",
                  "scores", "attachments", "sources", "models_used",
                  "rating", "correction",
                  "steps", "approvals", "created_at"]
        read_only_fields = ["id", "created_at"]


class ConversationSerializer(serializers.ModelSerializer):
    message_count = serializers.SerializerMethodField()
    last_message_at = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = ["id", "title", "summary", "thread_id",
                  "is_archived", "is_pinned",
                  "message_count", "last_message_at",
                  "created_at", "updated_at"]
        read_only_fields = ["id", "thread_id", "created_at", "updated_at"]

    def get_message_count(self, obj):
        return obj.messages.count()

    def get_last_message_at(self, obj):
        last = obj.messages.order_by("-created_at").first()
        return last.created_at if last else None


class ApprovalRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = ApprovalRequest
        fields = ["id", "message", "action_type", "target",
                  "planned_query", "affected_rows_preview", "estimated_affected_count",
                  "status", "user_edit", "rejection_reason",
                  "created_at", "resolved_at", "execution_result"]
        read_only_fields = ["id", "message", "action_type", "target",
                            "planned_query", "affected_rows_preview",
                            "estimated_affected_count", "created_at",
                            "resolved_at", "execution_result"]
