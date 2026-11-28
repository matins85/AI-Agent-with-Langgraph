"""MongoDB connector."""
from __future__ import annotations
from typing import Any, Dict, List, Optional

from datasources.models import DataSource
from .base import BaseConnector


class MongoConnector(BaseConnector):
    def __init__(self, datasource: DataSource):
        super().__init__(datasource)
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from pymongo import MongoClient
            uri = self.datasource.connection_string
            if not uri:
                auth = ""
                if self.datasource.username:
                    auth = f"{self.datasource.username}:{self.datasource.password}@"
                host = self.datasource.host or "localhost"
                port = self.datasource.port or 27017
                uri = f"mongodb://{auth}{host}:{port}"
            self._client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        return self._client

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
        return {"columns": columns, "indexes": []}

    def sample_rows(self, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
        docs = list(self.db[table].find().limit(limit))
        return [{k: str(v) if hasattr(v, "binary") else v for k, v in d.items()} for d in docs]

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
        import json
        spec = json.loads(query)
        op = spec.get("op")
        collection = self.db[spec["collection"]]

        if op == "find":
            cursor = collection.find(spec.get("filter", {}), spec.get("projection"))
            if spec.get("sort"):
                cursor = cursor.sort(spec["sort"])
            rows = list(cursor.limit(limit))
        elif op == "aggregate":
            rows = list(collection.aggregate(spec["pipeline"]))[:limit]
        elif op == "count":
            count = collection.count_documents(spec.get("filter", {}))
            return {"columns": ["count"], "rows": [{"count": count}], "rowcount": 1, "truncated": False}
        else:
            raise ValueError(f"Unsupported Mongo operation: {op}")

        safe_rows = [{k: str(v) if not isinstance(v, (int, float, str, bool, list, dict, type(None))) else v
                      for k, v in d.items()} for d in rows]
        cols = list(safe_rows[0].keys()) if safe_rows else []
        return {"columns": cols, "rows": safe_rows, "rowcount": len(rows), "truncated": len(rows) == limit}
