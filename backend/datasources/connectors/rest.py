"""Generic REST / GraphQL connector.

For REST/GraphQL sources we don't have a 'schema' in the DB sense —
the admin registers each endpoint as a 'table' with a JSON payload
describing the request shape. Schema intelligence collects endpoints,
expected parameters, and response shape from the 'extra_options' field.
"""
from __future__ import annotations
from typing import Any, Dict, List, Optional
import httpx

from datasources.models import DataSource
from .base import BaseConnector


class RestConnector(BaseConnector):
    def __init__(self, datasource: DataSource):
        super().__init__(datasource)

    def _base_url(self) -> str:
        return self.datasource.connection_string or self.datasource.host

    def _client(self) -> httpx.Client:
        headers = self.datasource.extra_options.get("headers", {}) if self.datasource.extra_options else {}
        if self.datasource.password:
            # Treat password as bearer token for API sources
            headers.setdefault("Authorization", f"Bearer {self.datasource.password}")
        return httpx.Client(timeout=15.0, headers=headers, follow_redirects=True)

    def test(self) -> Dict[str, Any]:
        try:
            with self._client() as c:
                r = c.get(self._base_url())
            return {"success": r.status_code < 500, "version": f"HTTP {r.status_code}"}
        except Exception as exc:
            return {"success": False, "error": f"{exc.__class__.__name__}: {exc}"[:500]}

    def list_tables(self) -> List[Dict[str, str]]:
        """Each registered endpoint in extra_options['endpoints'] becomes a 'table'."""
        endpoints = (self.datasource.extra_options or {}).get("endpoints", [])
        return [{"schema": "", "name": e.get("name", e.get("path", ""))} for e in endpoints]

    def inspect_table(self, schema: str, table: str) -> Dict[str, Any]:
        endpoint = self._find_endpoint(table)
        if not endpoint:
            return {"columns": [], "indexes": []}
        return {
            "columns": [
                {"name": p.get("name"), "type": p.get("type", "string"),
                 "nullable": not p.get("required", False),
                 "default": p.get("default"),
                 "is_primary_key": False, "is_foreign_key": False, "foreign_key_ref": ""}
                for p in endpoint.get("parameters", [])
            ],
            "indexes": [],
        }

    def sample_rows(self, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
        # Not applicable to REST
        return []

    def execute(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        """
        `query` is the endpoint name; parameters are the query/body args.
        """
        endpoint = self._find_endpoint(query)
        if not endpoint:
            return {"columns": [], "rows": [], "rowcount": 0, "truncated": False,
                    "error": f"Unknown endpoint: {query}"}

        method = endpoint.get("method", "GET").upper()
        url = self._base_url().rstrip("/") + "/" + endpoint["path"].lstrip("/")

        with self._client() as c:
            if method == "GET":
                r = c.get(url, params=parameters)
            else:
                r = c.request(method, url, json=parameters)

        try:
            payload = r.json()
        except Exception:
            payload = {"raw": r.text[:5000]}

        rows = payload if isinstance(payload, list) else [payload]
        cols = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else ["value"]
        return {
            "columns": cols,
            "rows": rows[:limit],
            "rowcount": len(rows),
            "truncated": len(rows) > limit,
        }

    def _find_endpoint(self, name: str) -> Optional[Dict[str, Any]]:
        endpoints = (self.datasource.extra_options or {}).get("endpoints", [])
        for e in endpoints:
            if e.get("name") == name or e.get("path") == name:
                return e
        return None
