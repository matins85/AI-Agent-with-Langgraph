"""MongoDB connector."""
from __future__ import annotations
from typing import Any, Dict, List, Optional

from datasources.models import DataSource
from .base import BaseConnector


from common.jsonsafe import to_json_safe

class MongoConnector(BaseConnector):
    def __init__(self, datasource: DataSource):
        super().__init__(datasource)
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from pymongo import MongoClient
            uri = (self.datasource.connection_string or "").strip()
            if not uri:
                uri = self._build_uri()
            self._client = MongoClient(uri, serverSelectionTimeoutMS=10000)
        return self._client

    def _build_uri(self) -> str:
        """Build a connection address from host/port/username/password.

        Hosted clusters publish their servers through a DNS "SRV" record
        and must be reached with mongodb+srv:// (no port). We detect that
        by looking the record up, so it works for any provider; it can
        also be forced with extra_options {"srv": true/false}.
        Username and password are URL-encoded so special characters work.
        """
        from urllib.parse import quote_plus
        ds = self.datasource
        host = (ds.host or "localhost").strip()
        auth = ""
        if ds.username:
            auth = f"{quote_plus(ds.username)}:{quote_plus(ds.password or '')}@"
        opts = ds.extra_options or {}
        use_srv = opts.get("srv")
        if use_srv is None:
            use_srv = _has_srv_record(host)
        if use_srv:
            return f"mongodb+srv://{auth}{host}/?retryWrites=true&w=majority"
        port = ds.port or 27017
        return f"mongodb://{auth}{host}:{port}"

    @property
    def db(self):
        return self.client[self.datasource.database_name or "test"]

    def close(self):
        if self._client is not None:
            self._client.close()
            self._client = None

    def test(self) -> Dict[str, Any]:
        try:
            info = self.client.server_info()
            return {"success": True, "version": info.get("version", "unknown")}
        except Exception as exc:
            return {"success": False, "error": f"{exc.__class__.__name__}: {exc}"[:500]}

    def list_tables(self) -> List[Dict[str, str]]:
        return [{"schema": "", "name": name} for name in self.db.list_collection_names()]

    def inspect_table(self, schema: str, table: str) -> Dict[str, Any]:
        """Mongo has no formal schema; infer it from a sample of docs."""
        from collections import Counter

        sample = list(self.db[table].find().limit(200))
        type_hist: Dict[str, Counter] = {}
        for doc in sample:
            for key, value in doc.items():
                type_hist.setdefault(key, Counter())
                type_hist[key][type(value).__name__] += 1

        columns = []
        for key, counter in type_hist.items():
            total = sum(counter.values())
            most_common_type, count = counter.most_common(1)[0]
            columns.append({
                "name": key,
                "type": most_common_type,
                "nullable": count < total,
                "default": None,
                "is_primary_key": key == "_id",
                "is_foreign_key": False,
                "foreign_key_ref": "",
            })
        try:
            row_count = int(self.db[table].estimated_document_count())
        except Exception:
            row_count = None
        return {"columns": columns, "indexes": [], "row_count": row_count}

    def sample_rows(self, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
        docs = list(self.db[table].find().limit(limit))
        return [to_json_safe(d) for d in docs]

    def sample_distinct(self, schema: str, table: str, column: str, n: int = 200) -> List[Any]:
        """Up to n distinct values of a field (array fields are unwound)."""
        pipeline = [
            {"$match": {column: {"$exists": True, "$ne": None}}},
            {"$unwind": {"path": f"${column}", "preserveNullAndEmptyArrays": False}},
            {"$group": {"_id": f"${column}"}},
            {"$limit": int(n)},
        ]
        return [d["_id"] for d in self.db[table].aggregate(pipeline)]

    def count_matching(self, schema: str, table: str, column: str, values: List[Any]) -> int:
        """How many of `values` exist in collection.field. Ids stored as text
        in one place and as ObjectId in the other are matched both ways."""
        from bson import ObjectId
        variants = []
        for v in values:
            if v is None:
                continue
            variants.append(v)
            if isinstance(v, ObjectId):
                variants.append(str(v))
            elif isinstance(v, str) and ObjectId.is_valid(v):
                variants.append(ObjectId(v))
        if not variants:
            return 0
        found = self.db[table].aggregate([
            {"$match": {column: {"$in": variants}}},
            {"$unwind": {"path": f"${column}", "preserveNullAndEmptyArrays": False}},
            {"$group": {"_id": {"$toString": f"${column}"}}},
        ])
        wanted = {str(v) for v in values if v is not None}
        return sum(1 for d in found if d["_id"] in wanted)

    def execute(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        """
        For Mongo we expect `query` to be a JSON string describing one operation:
            {"op": "find", "collection": "...", "filter": {...}, "projection": {...}}
            {"op": "aggregate", "collection": "...", "pipeline": [...]}
        """
        from bson import json_util
        # Extended JSON so {"$date": ...} and {"$oid": ...} become real
        # dates and ids (plain JSON would compare them as text).
        spec = json_util.loads(query)
        op = spec.get("op")
        collection = self.db[spec["collection"]]
        from django.conf import settings as _settings
        # A time limit, so a heavy operation can't hang the answer.
        ms = int(float(getattr(_settings, "AGENT_QUERY_TIMEOUT_S", 60)) * 1000)

        if op == "find":
            cursor = collection.find(spec.get("filter", {}), spec.get("projection")).max_time_ms(ms)
            if spec.get("sort"):
                srt = spec["sort"]
                cursor = cursor.sort(list(srt.items()) if isinstance(srt, dict) else srt)
            n = min(int(spec.get("limit") or limit), limit)
            rows = list(cursor.limit(n))
        elif op == "aggregate":
            rows = list(collection.aggregate(spec["pipeline"], maxTimeMS=ms))[:limit]
        elif op == "count":
            count = collection.count_documents(spec.get("filter", {}), maxTimeMS=ms)
            return {"columns": ["count"], "rows": [{"count": count}], "rowcount": 1, "truncated": False}
        else:
            raise ValueError(f"Unsupported Mongo operation: {op}")

        safe_rows = [to_json_safe(d) for d in rows]
        cols = list(safe_rows[0].keys()) if safe_rows else []
        return {"columns": cols, "rows": safe_rows, "rowcount": len(rows), "truncated": len(rows) == limit}


def _has_srv_record(host: str) -> bool:
    """True if the host publishes MongoDB servers via a DNS SRV record."""
    if not host or host in ("localhost", "127.0.0.1") or host.replace(".", "").isdigit():
        return False
    try:
        import dns.resolver  # dnspython, installed with pymongo
        dns.resolver.resolve(f"_mongodb._tcp.{host}", "SRV", lifetime=5)
        return True
    except Exception:
        return False
