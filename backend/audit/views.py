from rest_framework import generics, permissions
from .models import AuditEvent
from .serializers import AuditEventSerializer


class AuditEventListView(generics.ListAPIView):
    serializer_class = AuditEventSerializer
    permission_classes = [permissions.IsAdminUser]
    filterset_fields = ["event_type", "resource_type", "user"]

    def get_queryset(self):
        return AuditEvent.objects.all()
