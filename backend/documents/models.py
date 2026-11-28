"""Uploaded documents and their chunks for RAG."""
import uuid
from django.db import models
from django.conf import settings
from pgvector.django import VectorField


class Document(models.Model):
    """A user-uploaded document (PDF, DOCX, etc.)"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="documents",
        help_text="Owner of this document.",
    )

    title = models.CharField(
        max_length=256,
        help_text="Display title for the document — usually the filename, user-editable.",
    )
    file = models.FileField(
        upload_to="documents/%Y/%m/",
        help_text="The uploaded file. Stored under MEDIA_ROOT/documents/YYYY/MM/.",
    )
    mime_type = models.CharField(
        max_length=128, blank=True,
        help_text="Detected on upload. Decides which extractor runs in the processing pipeline.",
    )
    size_bytes = models.BigIntegerField(
        default=0,
        help_text="File size in bytes. Used for quota tracking.",
    )

    # Processing state
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("processing", "Processing"),
        ("ready", "Ready"),
        ("failed", "Failed"),
    ]
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default="pending",
        help_text="Lifecycle: pending → processing → ready (or failed). "
                  "Only 'ready' documents are searchable by the agent.",
    )
    error_message = models.TextField(
        blank=True,
        help_text="If processing failed, the error. Empty otherwise.",
    )

    # Metadata
    page_count = models.IntegerField(
        null=True, blank=True,
        help_text="Number of pages for PDFs; sheet count for XLSX; null for plain text.",
    )
    chunk_count = models.IntegerField(
        default=0,
        help_text="How many retrievable chunks were created after processing.",
    )

    tags = models.JSONField(
        default=list, blank=True,
        help_text="User-assigned tags for filtering retrieval, e.g. ['policy', '2026', 'HR'].",
    )
    extracted_entities = models.JSONField(
        default=list, blank=True,
        help_text="People, companies, dates, amounts extracted during processing. "
                  "Fed into the knowledge graph for graph-RAG queries.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "documents_document"
        ordering = ["-created_at"]


class DocumentChunk(models.Model):
    """One chunk of a document. Embeddings stored separately in pgvector."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        Document, on_delete=models.CASCADE, related_name="chunks",
        help_text="The source document this chunk came from.",
    )

    chunk_index = models.IntegerField(
        help_text="Zero-based position in the document. Lets us reconstruct context "
                  "by fetching neighbouring chunks.",
    )
    content = models.TextField(
        help_text="The chunk's text content as it will be fed to the LLM.",
    )
    token_count = models.IntegerField(
        default=0,
        help_text="Approximate token count. Used to budget context window usage during retrieval.",
    )

    # Where in the source document this came from
    page_number = models.IntegerField(
        null=True, blank=True,
        help_text="Page this chunk came from (PDFs only). Shown in citations.",
    )
    section = models.CharField(
        max_length=256, blank=True,
        help_text="Section heading this chunk falls under, e.g. '3.2 Refund Policy'. "
                  "Improves citation quality.",
    )

    # Metadata used during retrieval
    metadata = models.JSONField(
        default=dict, blank=True,
        help_text="Chunk-level metadata (headings, bounding boxes, speaker names, etc.) "
                  "preserved for display in citations.",
    )

    # Vector embedding of content. 768 dims matches nomic-embed-text (the default
    # local Ollama embedding model). If you switch to a different embedder you'll
    # need to adjust dimensions and re-embed existing chunks.
    embedding = VectorField(
        dimensions=768, null=True, blank=True,
        help_text="pgvector embedding of `content`. Populated by the ingestion pipeline.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "documents_chunk"
        ordering = ["document", "chunk_index"]
        unique_together = [("document", "chunk_index")]
        indexes = [
            models.Index(fields=["document", "chunk_index"]),
        ]
