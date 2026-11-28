"""
RAG pipeline diagnostic — run inside the web container:

    docker compose -f docker-compose.dev.yml exec web python manage.py shell < /app/diagnose_rag.py

Walks every stage and tells you exactly where the pipeline breaks.
"""
from __future__ import annotations
import os, sys, traceback

GREEN = "\033[92m"; RED = "\033[91m"; YELLOW = "\033[93m"; RESET = "\033[0m"
def ok(m): print(f"{GREEN}✓{RESET} {m}")
def bad(m): print(f"{RED}✗{RESET} {m}")
def warn(m): print(f"{YELLOW}!{RESET} {m}")
def hdr(m): print(f"\n{'='*60}\n{m}\n{'='*60}")

# ---------------------------------------------------------------- 1. Documents
hdr("1. Documents in DB")
try:
    from documents.models import Document, DocumentChunk
    docs = list(Document.objects.all().order_by("-created_at")[:10])
    if not docs:
        bad("No documents at all in DB.")
        sys.exit(0)
    for d in docs:
        line = f"[{d.status}] id={d.id} user={d.user_id} title={d.title!r} chunks={d.chunk_count}"
        if d.status == "ready" and d.chunk_count > 0: ok(line)
        elif d.status in ("pending", "processing"): warn(line + "  (still working?)")
        else: bad(line + f"  err={d.error_message or '<none>'}")
except Exception as e:
    bad(f"couldn't list docs: {e}")
    traceback.print_exc(); sys.exit(1)

ready = [d for d in docs if d.status == "ready" and d.chunk_count > 0]
if not ready:
    bad("No ready documents with chunks. Pipeline failed BEFORE the agent sees anything.")
    print("\nMost likely cause: embedder failed. Check `docker compose logs celery_ingest --tail=200`")
    sys.exit(0)
doc = ready[0]
ok(f"Using {doc.title!r} (user={doc.user_id}) for diagnosis.")

# ---------------------------------------------------------------- 2. Chunks
hdr("2. DocumentChunk rows")
chunks = list(DocumentChunk.objects.filter(document=doc)[:3])
if not chunks:
    bad(f"Document {doc.id} is 'ready' but has NO chunk rows — chunk_count is lying.")
    sys.exit(0)
for c in chunks:
    has_emb = c.embedding is not None
    emb_len = len(c.embedding) if has_emb else 0
    text_preview = (c.content or "")[:80].replace("\n", " ")
    (ok if has_emb else bad)(f"chunk #{c.chunk_index}  emb={has_emb}  dim={emb_len}  text={text_preview!r}")

if not any(c.embedding is not None for c in chunks):
    bad("No chunk has an embedding. Embedder ran but stored NULL.")
    sys.exit(0)

# ---------------------------------------------------------------- 3. Embedder
hdr("3. Embedder round-trip")
try:
    from agents.llm_factory import get_embedding_model
    embedder = get_embedding_model()
    print(f"embedder class: {type(embedder).__name__}")
    vec = embedder.embed_query("what is this document about?")
    ok(f"embedder returned {len(vec)} dims (chunk stored {emb_len} — these MUST match)")
    if len(vec) != emb_len:
        bad(f"DIMENSION MISMATCH: query={len(vec)}, stored={emb_len}. Vector search will never match.")
        print("Fix: delete and re-upload the document after making sure the same embedding model is used for both.")
except Exception as e:
    bad(f"embedder failed: {e}")
    traceback.print_exc(); sys.exit(1)

# ---------------------------------------------------------------- 4. Vector retrieve
hdr("4. vector_retrieve")
try:
    from agents.rag.vector import vector_retrieve
    for q in ["what is this document about?", "summarize the document",
              doc.title.split(".")[0] if doc.title else "contract"]:
        hits = vector_retrieve(q, user_id=doc.user_id, limit=3, min_similarity=0.0)
        tag = ok if hits else bad
        tag(f"query={q!r}  → {len(hits)} hits")
        for h in hits[:2]:
            print(f"    sim={h.get('similarity', 0):.3f}  {str(h.get('content',''))[:80]!r}")
except Exception as e:
    bad(f"vector_retrieve failed: {e}")
    traceback.print_exc()

# ---------------------------------------------------------------- 5. Classifier
hdr("5. Classifier (post-fix)")
try:
    from agents.rag.hybrid import classify_strategy, _user_has_documents
    has_docs = _user_has_documents(doc.user_id)
    (ok if has_docs else bad)(f"_user_has_documents({doc.user_id}) = {has_docs}")
    for q in ["what is this document about?", "show me the revenue",
              "summarize this", "hello"]:
        s = classify_strategy(q, has_documents=has_docs, has_datasources=False)
        print(f"  {q!r:50s} → {s}")
except Exception as e:
    bad(f"classifier failed: {e}")
    traceback.print_exc()

# ---------------------------------------------------------------- 6. hybrid_retrieve
hdr("6. hybrid_retrieve end-to-end")
try:
    from agents.rag.hybrid import hybrid_retrieve
    out = hybrid_retrieve("what is this document about?", user_id=doc.user_id)
    print(f"strategy = {out.get('strategy')}")
    for ctx in out.get("contexts", []):
        kind = ctx.get("kind")
        items = ctx.get("items") or []
        (ok if items else bad)(f"{kind}: {len(items)} items")
except Exception as e:
    bad(f"hybrid_retrieve failed: {e}")
    traceback.print_exc()

print("\nDone. Share the full output.")
