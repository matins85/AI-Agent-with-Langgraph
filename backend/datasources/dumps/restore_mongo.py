"""Restoring MongoDB dumps (mongodump) into the MongoDB service, as the
restricted user created for this restore.

Reads both mongodump layouts:
  * an archive (--archive, optionally --gzip), following MongoDB's archive
    spec (mongo-tools common/archive/spec.md): magic number, header,
    collection metadata, terminator, then namespace segments - data from
    several collections can be interleaved;
  * a dump folder: <db>/<collection>.bson(.gz) with <collection>.metadata.json(.gz);
  * a single .bson file.

Documents are inserted as raw BSON - never converted to Python and back -
so every value (dates, ids, decimals, binary) arrives exactly as dumped.
Indexes and collection options come from the dump's metadata; views are
created after their source collections. MongoDB's own databases (admin,
local, config), system collections and the oplog are skipped. When two
source databases hold a collection with the same name, both are kept as
"<db>.<collection>".
"""
from __future__ import annotations

import gzip
import io
import os
from typing import BinaryIO, Dict, List, Optional, Tuple

from . import streams
from .base import Ctx, RestoreFailed
from .detect import MONGO_ARCHIVE_MAGIC, Step
from .targets import Target

TERMINATOR = b"\xff\xff\xff\xff"
MAX_DOC = 48 * 1024 * 1024
BATCH_DOCS = 1000
BATCH_BYTES = 8 * 1024 * 1024
SKIP_DBS = {"admin", "local", "config", ""}


class _Term:
    pass


TERM = _Term()


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        b = stream.read(n - len(out))
        if not b:
            break
        out += b
    return bytes(out)


def _next(stream: BinaryIO):
    """The next BSON document (bytes), the terminator, or None at the end."""
    head = _read_exact(stream, 4)
    if not head:
        return None
    if len(head) < 4:
        raise RestoreFailed("The MongoDB dump ends in the middle of a document: it is incomplete.")
    if head == TERMINATOR:
        return TERM
    size = int.from_bytes(head, "little", signed=True)
    if size < 5 or size > MAX_DOC:
        raise RestoreFailed("The MongoDB dump is damaged (a document has an impossible size).")
    rest = _read_exact(stream, size - 4)
    if len(rest) < size - 4:
        raise RestoreFailed("The MongoDB dump ends in the middle of a document: it is incomplete.")
    return head + rest


def _client(t: Target):
    from pymongo import MongoClient
    return MongoClient(host=t.host, port=t.port, username=t.username, password=t.password,
                       authSource="admin", serverSelectionTimeoutMS=15000)


class _Writer:
    """Collects raw documents per collection and inserts them in batches."""

    def __init__(self, db, ctx: Ctx):
        self.db = db
        self.ctx = ctx
        self.buf: Dict[str, List] = {}
        self.size: Dict[str, int] = {}
        self.count = 0

    def add(self, coll: str, raw: bytes) -> None:
        from bson.raw_bson import RawBSONDocument
        self.buf.setdefault(coll, []).append(RawBSONDocument(raw))
        self.size[coll] = self.size.get(coll, 0) + len(raw)
        if len(self.buf[coll]) >= BATCH_DOCS or self.size[coll] >= BATCH_BYTES:
            self.flush(coll)

    def flush(self, coll: Optional[str] = None) -> None:
        from pymongo.errors import BulkWriteError
        for name in ([coll] if coll else list(self.buf)):
            docs = self.buf.pop(name, [])
            self.size.pop(name, None)
            if not docs:
                continue
            try:
                self.db[name].insert_many(docs, ordered=False, bypass_document_validation=True)
                self.count += len(docs)
            except BulkWriteError as exc:
                errors = exc.details.get("writeErrors", [])
                self.count += len(docs) - len(errors)
                for e in errors[:20]:
                    self.ctx.warn(f"{name}: {e.get('errmsg', 'document refused')}")
                if len(errors) > 20:
                    self.ctx.warning_count += len(errors) - 20


def _target_names(namespaces: List[Tuple[str, str]]) -> Dict[Tuple[str, str], str]:
    """Collection name in the target database for each (db, collection)."""
    by_coll: Dict[str, int] = {}
    for db, coll in namespaces:
        by_coll[coll] = by_coll.get(coll, 0) + 1
    return {(db, coll): (coll if by_coll[coll] == 1 else f"{db}.{coll}") for db, coll in namespaces}


def _wanted(db: str, coll: str) -> bool:
    return db not in SKIP_DBS and not coll.startswith("system.") and coll != "oplog"


def _prepare(db, meta_by_ns: Dict[Tuple[str, str], dict], names: Dict[Tuple[str, str], str], ctx: Ctx):
    """Create collections with their options (before data) and return the
    views, which are created at the end."""
    views = []
    for ns, meta in meta_by_ns.items():
        name = names.get(ns)
        if not name:
            continue
        options = dict(meta.get("options") or {})
        if meta.get("type") == "view" or "viewOn" in options:
            views.append((name, options))
            continue
        options.pop("uuid", None)
        if not options:
            continue
        try:
            db.create_collection(name, **options)
        except Exception as exc:
            ctx.warn(f"{name}: created without its original options ({exc})")
    return views


def _index_direction(v):
    """An index key value as current servers accept it, following
    mongorestore's ConvertLegacyIndexKeyValue (mongo-tools
    common/bsonutil/indexes.go): zero, empty text and non-number/non-text
    values mean ascending (1); index types ("2dsphere", "text", ...) stay.
    Numbers become 1 or -1 by sign - what the server does with them, in
    the whole-number form the driver requires."""
    from bson.decimal128 import Decimal128
    if isinstance(v, bool) or v is None:
        return 1
    if isinstance(v, str):
        return v if v else 1
    if isinstance(v, Decimal128):
        v = float(v.to_decimal())
    if isinstance(v, (int, float)):
        return -1 if v < 0 else 1
    return 1


def _finish(db, meta_by_ns, names, views, ctx: Ctx) -> None:
    from pymongo import IndexModel
    for ns, meta in meta_by_ns.items():
        name = names.get(ns)
        if not name or meta.get("type") == "view":
            continue
        models = []
        for ix in meta.get("indexes") or []:
            if ix.get("name") == "_id_":
                continue
            key = [(f, _index_direction(v)) for f, v in (ix.get("key") or {}).items()]
            opts = {k: v for k, v in ix.items() if k not in ("v", "key", "ns", "background")}
            try:
                models.append(IndexModel(key, **opts))
            except Exception as exc:
                ctx.warn(f"{name}: index {ix.get('name')} not created ({exc})")
        if models:
            try:
                db[name].create_indexes(models)
            except Exception:
                for m in models:          # one by one, so one bad index doesn't lose the rest
                    try:
                        db[name].create_indexes([m])
                    except Exception as exc2:
                        ctx.warn(f"{name}: index {m.document.get('name')} not created ({exc2})")
    for name, options in views:
        view_on = options.get("viewOn")
        source = next((n for (d, c), n in names.items() if c == view_on), view_on)
        try:
            db.command("create", name, viewOn=source, pipeline=options.get("pipeline", []))
        except Exception as exc:
            ctx.warn(f"view {name} not created ({exc})")


def _meta(text: str, ctx: Ctx, what: str) -> dict:
    """A collection's metadata (indexes, options). Damaged metadata loses
    only those, not the data, so it is a warning, not a failure."""
    from bson import json_util
    if not text or not text.strip():
        return {}
    try:
        meta = json_util.loads(text)
        return meta if isinstance(meta, dict) else {}
    except ValueError as exc:
        ctx.warn(f"{what}: its index and option details are damaged and were skipped ({exc})")
        return {}


def restore_archive(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    stream, raw = streams.open_layers(step.path, step.layers)
    client = _client(t)
    try:
        from bson import decode as bson_decode
        if _read_exact(stream, 4) != MONGO_ARCHIVE_MAGIC:
            raise RestoreFailed("This is not a MongoDB archive (wrong magic number).")
        first = _next(stream)
        if first is None or first is TERM:
            raise RestoreFailed("The MongoDB archive has no header: it is damaged.")
        header = bson_decode(first)
        if str(header.get("version", "")) not in ("0.1",):
            ctx.warn(f"Archive format version {header.get('version')!r} is newer than expected; "
                     "restoring anyway.")
        meta_by_ns: Dict[Tuple[str, str], dict] = {}
        while True:
            item = _next(stream)
            if item is None:
                raise RestoreFailed("The MongoDB archive ends inside its list of collections.")
            if item is TERM:
                break
            m = bson_decode(item)
            db_name, coll = m.get("db", ""), m.get("collection", "")
            if _wanted(db_name, coll):
                meta = _meta(m.get("metadata", ""), ctx, f"{db_name}.{coll}")
                if m.get("type"):
                    meta["type"] = m["type"]
                meta_by_ns[(db_name, coll)] = meta
        names = _target_names(list(meta_by_ns))
        db = client[t.database]
        views = _prepare(db, meta_by_ns, names, ctx)
        writer = _Writer(db, ctx)
        n = 0
        while True:
            item = _next(stream)
            if item is None:
                break
            if item is TERM:
                continue
            ns_head = bson_decode(item)
            key = (ns_head.get("db", ""), ns_head.get("collection", ""))
            if ns_head.get("EOF"):
                if _next(stream) not in (TERM, None):
                    raise RestoreFailed("The MongoDB archive is damaged (missing terminator).")
                writer.flush(names.get(key))
                continue
            target = names.get(key) if _wanted(*key) else None
            if target is None and _wanted(*key):
                names[key] = target = key[1]           # data with no metadata entry
            while True:
                doc = _next(stream)
                if doc is None or doc is TERM:
                    break
                if target:
                    writer.add(target, doc)
                n += 1
                if n % 5000 == 0:
                    ctx.check()
                    ctx.progress(raw.count / max(size, 1))
        writer.flush()
        _finish(db, meta_by_ns, names, views, ctx)
        if not meta_by_ns and writer.count == 0:
            raise RestoreFailed("The MongoDB archive holds no collections to restore.")
        ctx.info.append(f"{writer.count:,} documents in {len(meta_by_ns)} collection(s).")
    finally:
        stream.close()
        client.close()


def _open_maybe_gz(path: str) -> BinaryIO:
    f = open(path, "rb")
    if f.read(2) == b"\x1f\x8b":
        f.seek(0)
        return io.BufferedReader(gzip.GzipFile(fileobj=f, mode="rb"), 1024 * 1024)
    f.seek(0)
    return f


def _dir_namespaces(root: str) -> Dict[Tuple[str, str], Dict[str, str]]:
    """(db, collection) -> {"bson": path, "meta": path} for a dump folder."""
    found: Dict[Tuple[str, str], Dict[str, str]] = {}
    for path in streams.walk_files(root):
        base = os.path.basename(path)
        folder = os.path.dirname(path)
        db_name = os.path.basename(folder) if os.path.realpath(folder) != os.path.realpath(root) else "restored"
        for suffix, kind in ((".bson.gz", "bson"), (".bson", "bson"),
                             (".metadata.json.gz", "meta"), (".metadata.json", "meta")):
            if base.endswith(suffix):
                coll = base[: -len(suffix)]
                found.setdefault((db_name, coll), {})[kind] = path
                break
    return {ns: v for ns, v in found.items() if _wanted(*ns)}


def restore_directory(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    root = step.path
    if os.path.isfile(root):                       # a single .bson file
        coll = os.path.basename(root).split(".bson")[0] or "restored"
        nss = {("restored", coll): {"bson": root}}
    else:
        nss = _dir_namespaces(root)
    if not nss:
        raise RestoreFailed("The MongoDB dump folder holds no collections to restore.")
    total = sum(os.path.getsize(v["bson"]) for v in nss.values() if "bson" in v) or 1
    client = _client(t)
    try:
        db = client[t.database]
        meta_by_ns = {}
        for ns, files in nss.items():
            if "meta" in files:
                with _open_maybe_gz(files["meta"]) as f:
                    meta_by_ns[ns] = _meta(f.read().decode("utf-8", "replace"), ctx, f"{ns[0]}.{ns[1]}")
            else:
                meta_by_ns[ns] = {}
        names = _target_names(list(nss))
        views = _prepare(db, meta_by_ns, names, ctx)
        writer = _Writer(db, ctx)
        done_bytes, n = 0, 0
        for ns, files in nss.items():
            if "bson" not in files:
                continue
            with _open_maybe_gz(files["bson"]) as f:
                while True:
                    doc = _next(f)
                    if doc is None:
                        break
                    if doc is TERM:
                        raise RestoreFailed(f"{os.path.basename(files['bson'])} is damaged.")
                    writer.add(names[ns], doc)
                    n += 1
                    if n % 5000 == 0:
                        ctx.check()
                        ctx.progress((done_bytes + f.tell() if hasattr(f, "tell") else done_bytes) / total)
            writer.flush(names[ns])
            done_bytes += os.path.getsize(files["bson"])
            ctx.progress(done_bytes / total)
        _finish(db, meta_by_ns, names, views, ctx)
        ctx.info.append(f"{writer.count:,} documents in {len(nss)} collection(s).")
    finally:
        client.close()


def restore(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    if step.kind == "mongo_archive":
        restore_archive(step, t, ctx, size)
    else:
        restore_directory(step, t, ctx, size)
