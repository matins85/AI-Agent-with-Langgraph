from django.db.models import Q
from rest_framework import generics, permissions, status
from rest_framework.views import APIView
from rest_framework.response import Response

from .models import DataSource, SchemaTable
from .serializers import DataSourceSerializer, SchemaTableSerializer


def _accessible_datasources(user):
    """Rows the given user is allowed to see.

    DataSource has an `allowed_users` M2M; an empty list means "open to
    everyone". Staff/superusers see everything. This is the single filter
    both list and detail views use so the rules stay consistent.
    """
    if user.is_superuser or user.is_staff:
        return DataSource.objects.all()
    return DataSource.objects.filter(
        Q(allowed_users__isnull=True) | Q(allowed_users=user)
    ).distinct()


class DataSourceListCreateView(generics.ListCreateAPIView):
    serializer_class = DataSourceSerializer
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["type", "is_active"]

    def get_queryset(self):
        return _accessible_datasources(self.request.user)

    def perform_create(self, serializer):
        """Save the new data source AND immediately schedule a schema sync
        so the user doesn't have to manually click 'Sync schema' after
        every connection. Also runs a quick connection test so the UI
        reflects reality on first render instead of 'untested'."""
        ds = serializer.save()
        from .tasks import sync_schema, test_connection
        # Fire-and-forget connection probe (updates last_connection_status)
        try:
            test_connection(str(ds.id))
        except Exception:
            # Don't block creation if the probe itself blows up — the
            # status just stays 'untested' until the user clicks Test.
            pass
        # Kick off the actual schema introspection on the maintenance queue
        sync_schema.delay(str(ds.id))


class DataSourceDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = DataSourceSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return _accessible_datasources(self.request.user)

    def perform_update(self, serializer):
        """If connection details changed, re-sync the schema in the
        background since the old introspection may now be wrong."""
        ds = serializer.save()
        changed = {"host", "port", "database_name", "username",
                   "password", "connection_string", "type"} & set(serializer.validated_data.keys())
        if changed:
            from .tasks import sync_schema
            sync_schema.delay(str(ds.id))


class DataSourceTestConnectionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from .tasks import test_connection
        result = test_connection(pk)
        return Response(result)


class DataSourceSyncSchemaView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from .tasks import sync_schema
        sync_schema.delay(pk)
        return Response({"status": "scheduled"}, status=status.HTTP_202_ACCEPTED)


class SchemaTableListView(generics.ListAPIView):
    serializer_class = SchemaTableSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return SchemaTable.objects.filter(datasource_id=self.kwargs["pk"])


class SchemaTableDetailView(generics.RetrieveUpdateAPIView):
    queryset = SchemaTable.objects.all()
    serializer_class = SchemaTableSerializer
    permission_classes = [permissions.IsAuthenticated]
