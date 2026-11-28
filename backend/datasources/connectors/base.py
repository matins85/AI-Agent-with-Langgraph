"""
Base connector interface + a factory that returns the right implementation
for a given DataSource.

Connectors own the low-level transport (SQLAlchemy engine, pymongo client,
HTTP session) and expose a small uniform API:
    - test()                    → {"success": bool, "error": str, "version": str}
    - list_tables()             → [{"schema": str, "name": str}]
    - inspect_table(schema, table) → raw column metadata (dict)
    - sample_rows(schema, table, limit) → list of dicts
    - execute(query, parameters, limit) → {"columns": [...], "rows": [...]}
"""
from __future__ import annotations
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from datasources.models import DataSource, DataSourceType


class BaseConnector(ABC):
    def __init__(self, datasource: DataSource):
        self.datasource = datasource

    @abstractmethod
    def test(self) -> Dict[str, Any]:
        ...

    @abstractmethod
    def list_tables(self) -> List[Dict[str, str]]:
        ...

    @abstractmethod
    def inspect_table(self, schema: str, table: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def sample_rows(self, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    def execute(
        self,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        limit: int = 1000,
    ) -> Dict[str, Any]:
        ...

    def close(self):
        """Release any underlying connections. Default no-op."""
        pass


def get_connector(datasource: DataSource) -> BaseConnector:
    """Factory: return the connector for a given data source type."""
    from .sql import SQLConnector
    from .mongo import MongoConnector
    from .rest import RestConnector

    sql_types = {
        DataSourceType.POSTGRES,
        DataSourceType.MYSQL,
        DataSourceType.MSSQL,
        DataSourceType.SQLITE,
    }
    if datasource.type in sql_types:
        return SQLConnector(datasource)
    if datasource.type == DataSourceType.MONGODB:
        return MongoConnector(datasource)
    if datasource.type in {DataSourceType.REST_API, DataSourceType.GRAPHQL_API}:
        return RestConnector(datasource)
    raise NotImplementedError(f"No connector for data source type: {datasource.type}")
