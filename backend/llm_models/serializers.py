from rest_framework import serializers
from .models import LLMModel


class LLMModelSerializer(serializers.ModelSerializer):
    class Meta:
        model = LLMModel
        fields = [
            "id", "name", "provider", "model_id", "role", "priority",
            "base_url", "temperature", "max_tokens", "context_window",
            "system_prompt", "is_active",
            "last_health_check", "last_health_status", "last_latency_ms",
            "total_calls", "total_tokens_in", "total_tokens_out",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "last_health_check", "last_health_status", "last_latency_ms",
            "total_calls", "total_tokens_in", "total_tokens_out",
            "created_at", "updated_at",
        ]
        extra_kwargs = {
            "api_key": {"write_only": True, "required": False},
        }
