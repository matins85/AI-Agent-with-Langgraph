"""Document ingestion pipeline: extract → chunk → embed → store in pgvector."""
import logging
from pathlib import Path
from celery import shared_task
from .models import Document, DocumentChunk

logger = logging.getLogger(__name__)

# Chunking defaults — tuned for the 8k context on nomic-embed-text / llama 3.1.
CHUNK_SIZE = 1000          # characters
CHUNK_OVERLAP = 150        # characters


@shared_task
def process_document(document_id: str):
    """Extract text from the uploaded file, chunk, embed, and persist."""
    try:
        doc = Document.objects.get(pk=document_id)
    except Document.DoesNotExist:
        logger.warning("process_document: document %s not found", document_id)
        return {"error": "not found"}

    doc.status = "processing"
    doc.error_message = ""
    doc.save(update_fields=["status", "error_message"])

    try:
        text, page_count = _extract_text(doc.file.path, doc.mime_type)
        if not text or not text.strip():
            raise ValueError("No text could be extracted from this file.")

        chunks = _chunk_text(text)
        logger.info("Processing %s: extracted %d chars → %d chunks",
                    doc.title, len(text), len(chunks))

        from agents.llm_factory import get_embedding_model
        embedder = get_embedding_model()

        # Wipe any prior chunks for this document (idempotent re-processing)
        DocumentChunk.objects.filter(document=doc).delete()

        # Batch embed for efficiency — most providers support a list input.
        try:
            embeddings = embedder.embed_documents(chunks)
        except Exception:
            embeddings = [embedder.embed_query(c) for c in chunks]

        chunk_objs = [
            DocumentChunk(
                document=doc,
                chunk_index=idx,
                content=chunk_text,
                token_count=max(1, len(chunk_text) // 4),  # rough estimate
                embedding=emb,
            )
            for idx, (chunk_text, emb) in enumerate(zip(chunks, embeddings))
        ]
        DocumentChunk.objects.bulk_create(chunk_objs)

        doc.chunk_count = len(chunks)
        doc.page_count = page_count
        doc.status = "ready"
        doc.save(update_fields=["chunk_count", "page_count", "status"])
        logger.info("Processed %s → %d chunks ready", doc.title, len(chunks))
        return {"chunks": len(chunks), "pages": page_count}

    except Exception as exc:
        logger.exception("Failed to process %s", doc.title)
        doc.status = "failed"
        doc.error_message = f"{exc.__class__.__name__}: {exc}"[:500]
        doc.save(update_fields=["status", "error_message"])
        return {"error": str(exc)[:300]}


# ======================================================================
# Extraction — one path per supported mime type
# ======================================================================
def _extract_text(path: str, mime: str) -> tuple[str, int | None]:
    """Return (text, page_count). page_count is None when not applicable."""
    p = Path(path)
    suffix = p.suffix.lower()

    if suffix == ".pdf" or "pdf" in mime:
        return _extract_pdf(path)
    if suffix == ".docx" or "wordprocessingml" in mime:
        return _extract_docx(path), None
    if suffix in {".xlsx", ".xlsm"} or "spreadsheet" in mime:
        return _extract_xlsx(path)
    if suffix == ".csv" or "csv" in mime:
        return _extract_csv(path), None
    if suffix in {".md", ".markdown", ".txt"} or mime.startswith("text/"):
        return p.read_text(encoding="utf-8", errors="ignore"), None

    # Last-ditch: try to read as text
    try:
        return p.read_text(encoding="utf-8", errors="ignore"), None
    except Exception as exc:
        raise ValueError(f"Unsupported file type: {mime or suffix}") from exc


def _extract_pdf(path: str) -> tuple[str, int]:
    from pypdf import PdfReader
    reader = PdfReader(path)
    pages = []
    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        if text.strip():
            pages.append(f"[page {i + 1}]\n{text}")
    return "\n\n".join(pages), len(reader.pages)


def _extract_docx(path: str) -> str:
    from docx import Document as DocxDocument
    doc = DocxDocument(path)
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    # Tables
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells)
            if row_text.strip():
                parts.append(row_text)
    return "\n".join(parts)


def _extract_xlsx(path: str) -> tuple[str, int]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    sheets = []
    for name in wb.sheetnames:
        ws = wb[name]
        rows = []
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) if c is not None else "" for c in row]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            sheets.append(f"[sheet: {name}]\n" + "\n".join(rows))
    return "\n\n".join(sheets), len(wb.sheetnames)


def _extract_csv(path: str) -> str:
    import csv
    rows = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        for row in reader:
            rows.append(" | ".join(row))
    return "\n".join(rows)


# ======================================================================
# Chunking
# ======================================================================
def _chunk_text(text: str) -> list[str]:
    """Split text using LangChain's recursive splitter, which prefers natural breaks."""
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=CHUNK_SIZE,
            chunk_overlap=CHUNK_OVERLAP,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        return [c for c in splitter.split_text(text) if c.strip()]
    except ImportError:
        # Simple sliding-window fallback
        chunks = []
        i = 0
        while i < len(text):
            chunks.append(text[i:i + CHUNK_SIZE])
            i += CHUNK_SIZE - CHUNK_OVERLAP
        return [c for c in chunks if c.strip()]
