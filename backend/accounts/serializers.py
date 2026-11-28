from rest_framework import serializers
from .models import User


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id", "email", "username", "first_name", "last_name",
            "preferred_llm_model", "show_agent_thinking",
            "created_at",
        ]
        read_only_fields = ["id", "email", "created_at"]
