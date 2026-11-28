from rest_framework import generics, permissions, status
from rest_framework.views import APIView
from rest_framework.response import Response
from .models import LLMModel
from .serializers import LLMModelSerializer


class LLMModelListCreateView(generics.ListCreateAPIView):
    queryset = LLMModel.objects.all()
    serializer_class = LLMModelSerializer
    permission_classes = [permissions.IsAdminUser]
    filterset_fields = ["provider", "role", "is_active"]


class LLMModelDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = LLMModel.objects.all()
    serializer_class = LLMModelSerializer
    permission_classes = [permissions.IsAdminUser]


class LLMModelHealthView(APIView):
    """Trigger an immediate health check for one model."""
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, pk):
        from .tasks import check_single_model_health
        check_single_model_health.delay(pk)
        return Response({"status": "scheduled"}, status=status.HTTP_202_ACCEPTED)
