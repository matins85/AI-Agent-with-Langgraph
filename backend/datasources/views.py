from rest_framework import generics, permissions, status
from rest_framework.views import APIView
from rest_framework.response import Response

from .models import DataSource, SchemaTable
from .serializers import DataSourceSerializer, SchemaTableSerializer


class DataSourceListCreateView(generics.ListCreateAPIView):
    queryset = DataSource.objects.all()
    serializer_class = DataSourceSerializer
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["type", "is_active"]


class DataSourceDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = DataSource.objects.all()
    serializer_class = DataSourceSerializer
    permission_classes = [permissions.IsAuthenticated]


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
