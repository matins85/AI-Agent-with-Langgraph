from rest_framework import generics, permissions
from rest_framework.parsers import MultiPartParser, FormParser
from .models import Document
from .serializers import DocumentSerializer


class DocumentListCreateView(generics.ListCreateAPIView):
    serializer_class = DocumentSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return Document.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        doc = serializer.save(user=self.request.user)
        # Infer mime from filename if the browser didn't send one
        if not doc.mime_type and doc.file:
            import mimetypes
            doc.mime_type = mimetypes.guess_type(doc.file.name)[0] or ""
            doc.size_bytes = doc.file.size
            doc.save(update_fields=["mime_type", "size_bytes"])

        from .tasks import process_document
        # Route to the ingest queue — heavier work than the default worker.
        process_document.apply_async(args=[str(doc.id)], queue="ingest")


class DocumentDetailView(generics.RetrieveDestroyAPIView):
    serializer_class = DocumentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Document.objects.filter(user=self.request.user)
