"""Document ingestion pipeline: extract → sanitize → chunk → embed → store."""
import logging
import re
from pathlib import Path
from celery import shared_task
from .models import Document, DocumentChunk

logger = logging.getLogger(__name__)

# Chunking defaults — tuned for the 8k context on nomic-embed-text / llama 3.1.
CHUNK_SIZE = 1000          # characters
CHUNK_OVERLAP = 150        # characters

# File types we will NOT try to read as text. Catching these up front
# gives the user a clear error instead of a cryptic DB NUL-byte failure.
UNSUPPORTED_SUFFIXES = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz",
    ".exe", ".dll", ".so", ".dmg", ".iso", ".bin", ".pkg", ".app",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".svg",
    ".mp3", ".wav", ".flac", ".ogg", ".m4a",
    ".mp4", ".avi", ".mkv", ".mov", ".webm",
    ".sqlite", ".db", ".mdb",
}

# ALL C0 control chars except \t (09), \n (0A), \r (0D), plus NUL (00).
# Postgres rejects NUL in text columns, and the rest produce noise.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")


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

    # ---- Tabular shortcut ------------------------------------------------
    # Excel / CSV / TSV / Parquet / JSON (flat array) go straight into
    # Postgres as real tables so the SQL agent can query them exactly
    # and exhaustively — no text chunks, no embedding noise, no
    # hallucinated counts.
    from .tabular_ingest import is_tabular_candidate
    if is_tabular_candidate(doc.file.path):
        try:
            from .tabular_ingest import ingest_tabular
            summary = ingest_tabular(doc)
            doc.status = "ready"
            doc.chunk_count = summary["row_count"]
            doc.page_count = None
            tables = summary.get("tables") or [summary]
            if len(tables) > 1:
                parts = ", ".join(f"\"{t.get('sheet') or t['table']}\" ({t['row_count']:,} rows)"
                                  for t in tables)
                doc.error_message = (f"Imported {len(tables)} sheets as tables: {parts}. "
                                     f"Ask the agent about this data as you would any database.")
            else:
                doc.error_message = (
                    f"Imported as table "
                    f"{summary['schema']}.{summary['table']} "
                    f"({summary['row_count']:,} rows, "
                    f"{len(summary['columns'])} columns). "
                    f"Ask the agent about this data as you would any database."
                )
            doc.save(update_fields=[
                "status", "chunk_count", "page_count", "error_message",
            ])
            logger.info("Imported %s as %s.%s (%d rows)", doc.title,
                        summary["schema"], summary["table"], summary["row_count"])
            # Fire semantic enrichment for the uploaded table so the agent
            # understands what its columns MEAN, not just their names.
            # Incremental, so it only touches the table we just added.
            try:
                from datasources.tasks import enrich_schema_semantics
                from .tabular_ingest import uploads_datasource
                ds = uploads_datasource()
                if ds:
                    enrich_schema_semantics.delay(str(ds.id))
            except Exception as exc:
                logger.warning("Could not trigger enrichment for upload: %s", exc)
            return {"table": f"{summary['schema']}.{summary['table']}",
                    "rows": summary["row_count"]}
        except Exception as exc:
            logger.exception("Tabular ingest failed for %s", doc.title)
            doc.status = "failed"
            # Our own checks raise ValueError with a plain reason; anything
            # else is unexpected, so say so without a technical dump.
            reason = str(exc) if isinstance(exc, ValueError) else (
                f"something in the file couldn't be stored ({type(exc).__name__}). "
                "The details are in the server log.")
            doc.error_message = f"Couldn't import this file as a table: {reason}"[:500]
            doc.save(update_fields=["status", "error_message"])
            return {"error": str(exc)[:300]}

    try:
        text, page_count = _extract_text(doc.file.path, doc.mime_type)
        text = _sanitize_text(text)
        if not text or not text.strip():
            raise ValueError("No readable text could be extracted from this file.")

        # Parent-child chunking:
        #   PARENT chunks (large) give the LLM full context at prompt time
        #   CHILD chunks (small) give precise retrieval matches
        # Each child remembers its parent's full text.
        parent_chunks = [_sanitize_text(c) for c in _chunk_text(text, size=3000, overlap=400)]
        parent_chunks = [c for c in parent_chunks if c.strip()]

        child_records = []
        for pidx, parent in enumerate(parent_chunks):
            for child in _chunk_text(parent, size=600, overlap=100):
                cs = _sanitize_text(child)
                if cs.strip():
                    child_records.append((cs, parent))

        chunks_text = [c for c, _ in child_records]
        logger.info("Processing %s: %d parents → %d child chunks",
                    doc.title, len(parent_chunks), len(chunks_text))

        from agents.llm_factory import get_embedding_model
        embedder = get_embedding_model()
        DocumentChunk.objects.filter(document=doc).delete()
        try:
            embeddings = embedder.embed_documents(chunks_text)
        except Exception:
            embeddings = [embedder.embed_query(c) for c in chunks_text]

        chunk_objs = [
            DocumentChunk(
                document=doc,
                chunk_index=idx,
                content=chunk_text,
                parent_content=parent_text,
                token_count=max(1, len(chunk_text) // 4),
                embedding=emb,
            )
            for idx, ((chunk_text, parent_text), emb)
            in enumerate(zip(child_records, embeddings))
        ]
        DocumentChunk.objects.bulk_create(chunk_objs)

        doc.chunk_count = len(chunks_text)
        doc.page_count = page_count
        doc.status = "ready"
        doc.save(update_fields=["chunk_count", "page_count", "status"])

        # GraphRAG — extract (s,r,o) triples per PARENT chunk (not child,
        # to minimise LLM calls). Each triple gets its own embedding.
        try:
            _extract_triples_for_document(doc, parent_chunks)
        except Exception as exc:
            logger.warning("Triple extraction failed for %s: %s", doc.title, exc)
        logger.info("Processed %s → %d chunks ready", doc.title, len(chunks_text))
        return {"chunks": len(chunks_text), "pages": page_count}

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
    mime = (mime or "").lower()

    # Reject binary / archive / media formats up front with a clear error.
    # Falling through to read_text(errors="ignore") produces strings full
    # of NUL bytes that Postgres won't accept, and the error the user
    # sees would be a cryptic DB-level complaint.
    if suffix in UNSUPPORTED_SUFFIXES:
        raise ValueError(
            f"{suffix} files are not supported. Supported types: "
            "PDF, DOCX, XLSX, XLS, CSV, TXT, MD."
        )

    if suffix == ".pdf" or "pdf" in mime:
        return _extract_pdf(path)
    if suffix == ".docx" or "wordprocessingml" in mime:
        return _extract_docx(path), None
    if suffix == ".pptx" or "presentationml" in mime:
        return _extract_pptx(path)
    if suffix in {".html", ".htm"} or "html" in mime:
        return _extract_html(path), None
    if suffix == ".json":
        # Nested JSON (tabular would have been handled above) — dump as text
        return Path(path).read_text(encoding="utf-8", errors="ignore"), None
    if suffix in {".xlsx", ".xlsm"} or "spreadsheet" in mime:
        return _extract_xlsx(path)
    if suffix == ".xls" or "excel" in mime or "ms-excel" in mime:
        return _extract_xls(path)
    if suffix == ".csv" or "csv" in mime:
        return _extract_csv(path), None
    if suffix in {".md", ".markdown", ".txt"} or mime.startswith("text/"):
        return p.read_text(encoding="utf-8", errors="ignore"), None

    # Unknown type — peek at the first bytes to decide whether it's safe
    # to read as text. A file that's mostly non-text bytes should be
    # rejected rather than silently stripped to a few scraps of ASCII.
    try:
        head = p.read_bytes()[:4096]
    except Exception as exc:
        raise ValueError(f"Unsupported file type: {mime or suffix}") from exc

    if not head:
        raise ValueError("File is empty.")

    # Very rough heuristic: if more than 10% of the first 4KB is NUL or
    # non-printable control bytes, it's a binary file.
    non_text = sum(1 for b in head if b < 0x09 or (0x0E <= b < 0x20) or b == 0x7F)
    if non_text / len(head) > 0.10:
        raise ValueError(
            f"This looks like a binary file ({mime or suffix}). "
            "Supported types: PDF, DOCX, XLSX, XLS, CSV, TXT, MD."
        )
    return p.read_text(encoding="utf-8", errors="ignore"), None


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


def _extract_xls(path: str) -> tuple[str, int]:
    """Legacy Excel (.xls) — binary format, needs xlrd.

    openpyxl only reads .xlsx; feeding it an .xls produces either a
    BadZipFile error or silent garbage. We use xlrd which was built for
    the OLE2 Compound Document format .xls uses.
    """
    try:
        import xlrd
    except ImportError as exc:
        raise ValueError(
            ".xls (legacy Excel) support needs the `xlrd` package. "
            "Install it in the ingest container, or re-save the file as .xlsx."
        ) from exc

    wb = xlrd.open_workbook(path)
    sheets = []
    for sheet in wb.sheets():
        rows = []
        for r in range(sheet.nrows):
            cells = [
                str(sheet.cell_value(r, c)) if sheet.cell_value(r, c) != "" else ""
                for c in range(sheet.ncols)
            ]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            sheets.append(f"[sheet: {sheet.name}]\n" + "\n".join(rows))
    return "\n\n".join(sheets), wb.nsheets


def _extract_csv(path: str) -> str:
    import csv
    rows = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        for row in reader:
            rows.append(" | ".join(row))
    return "\n".join(rows)


# ======================================================================
# Sanitization — stop NUL bytes and other junk from reaching Postgres
# ======================================================================
def _extract_pptx(path: str) -> tuple[str, int]:
    """One text block per slide, with slide numbers so the LLM can cite them."""
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise ValueError(
            "PPTX support needs the python-pptx package. "
            "Install it in the ingest container, or re-save the file as PDF."
        ) from exc
    pres = Presentation(path)
    slides = []
    for i, slide in enumerate(pres.slides, start=1):
        bits = []
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text.strip():
                bits.append(shape.text.strip())
        if bits:
            slides.append(f"[slide {i}]\n" + "\n".join(bits))
    return "\n\n".join(slides), len(pres.slides)


def _extract_html(path: str) -> str:
    """Visible text only — stripping scripts, styles, nav chrome."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        # Fallback: naive regex strip
        import re as _re
        raw = Path(path).read_text(encoding="utf-8", errors="ignore")
        raw = _re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=_re.S | _re.I)
        raw = _re.sub(r"<style[^>]*>.*?</style>",  " ", raw, flags=_re.S | _re.I)
        return _re.sub(r"<[^>]+>", " ", raw)
    soup = BeautifulSoup(Path(path).read_text(encoding="utf-8", errors="ignore"), "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "aside"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _sanitize_text(text: str) -> str:
    """Strip NUL bytes and other non-printable control chars.

    PostgreSQL text columns reject 0x00 outright. The rest of the C0
    control range (except tab/newline/CR) is almost always extraction
    garbage — invisible on display, breaks tokenizers, and makes diffs
    noisy. Removing them loses nothing.
    """
    if not text:
        return ""
    return _CONTROL_RE.sub("", text)


# ======================================================================
# Chunking
# ======================================================================
def _chunk_text(text: str, size: int = CHUNK_SIZE,
                overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text using LangChain's recursive splitter, which prefers natural breaks."""
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=size,
            chunk_overlap=overlap,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        return [c for c in splitter.split_text(text) if c.strip()]
    except ImportError:
        chunks = []
        i = 0
        while i < len(text):
            chunks.append(text[i:i + size])
            i += size - overlap
        return [c for c in chunks if c.strip()]


def _extract_triples_for_document(doc, parent_chunks):
    """GraphRAG ingest hook: LLM extracts (s,r,o) triples per parent
    chunk, embeds each, persists. Skips silently if the LLM is down —
    document is still ingested and usable via vector/parent chunks."""
    from documents.models import KnowledgeTriple
    from agents.rag.advanced import extract_triples
    from agents.llm_factory import get_embedding_model
    embedder = get_embedding_model()

    KnowledgeTriple.objects.filter(document=doc).delete()
    rows = []
    for parent in parent_chunks:
        triples = extract_triples(parent)
        for t in triples:
            try:
                emb = embedder.embed_query(f"{t['s']} {t['r']} {t['o']}")
            except Exception:
                emb = None
            rows.append(KnowledgeTriple(
                document=doc,
                subject=t["s"][:256],
                relation=t["r"][:128],
                object=t["o"][:256],
                embedding=emb,
            ))
        if len(rows) >= 200:
            KnowledgeTriple.objects.bulk_create(rows)
            rows = []
    if rows:
        KnowledgeTriple.objects.bulk_create(rows)
