from rest_framework import serializers
from .models import AuditEvent


class AuditEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = AuditEvent
        fields = ["id", "user", "event_type", "resource_type", "resource_id",
                  "summary", "details", "ip_address", "user_agent", "created_at"]
        read_only_fields = fields
