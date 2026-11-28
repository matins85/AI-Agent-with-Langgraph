from rest_framework import serializers
from .models import Document


class DocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Document
        fields = ["id", "title", "file", "mime_type", "size_bytes",
                  "status", "error_message", "page_count", "chunk_count",
                  "tags", "created_at", "updated_at"]
        read_only_fields = ["id", "mime_type", "size_bytes", "status",
                            "error_message", "page_count", "chunk_count",
                            "created_at", "updated_at"]
