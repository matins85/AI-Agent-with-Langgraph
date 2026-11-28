from django.contrib import admin
from .models import Conversation, Message, AgentStep, ApprovalRequest


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "is_archived", "is_pinned", "created_at", "updated_at")
    list_filter = ("is_archived", "is_pinned")
    search_fields = ("title", "summary", "user__email")


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ("conversation", "role", "created_at", "rating")
    list_filter = ("role",)
    search_fields = ("content",)


@admin.register(AgentStep)
class AgentStepAdmin(admin.ModelAdmin):
    list_display = ("message", "node_name", "status", "duration_ms", "started_at")
    list_filter = ("node_name", "status")


@admin.register(ApprovalRequest)
class ApprovalRequestAdmin(admin.ModelAdmin):
    list_display = ("action_type", "target", "status", "estimated_affected_count", "created_at")
    list_filter = ("status", "action_type")
