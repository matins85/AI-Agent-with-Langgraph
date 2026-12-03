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

    def perform_destroy(self, instance):
        """Delete the document row AND clean up what Django cascade won't.

        Cascade handles:
            - DocumentChunk rows (FK on_delete=CASCADE)
        We handle here:
            - The uploaded file on disk under MEDIA_ROOT/documents/YYYY/MM/,
              which Django leaves behind when a FileField row is deleted.
              Without this the media volume grows forever.

        If a `process_document` task is still running when the user hits
        delete, it will fail cleanly on the next file read (tasks.py's
        outer try/except catches FileNotFoundError and marks the doc as
        failed — and by then the row doesn't exist anyway, so the final
        .save() is a no-op).
        """
        file_field = instance.file
        # Drop the database table this upload created, so it can't come
        # back as a ghost copy on the next sync.
        try:
            from .tabular_ingest import drop_tables_for_document
            drop_tables_for_document(instance)
        except Exception:
            import logging
            logging.getLogger(__name__).warning(
                "Could not drop upload table for document %s", instance.pk, exc_info=True)
        instance.delete()
        # Delete the file AFTER the row is gone so a mid-transaction
        # rollback doesn't leave us with no row AND no file.
        if file_field and file_field.name:
            try:
                file_field.storage.delete(file_field.name)
            except Exception:
                # Storage backend may already have purged it, or the file
                # was never actually written. Not worth failing the request.
                pass
