"""
RAG strategies used by the agent.

    vector  — semantic search against uploaded documents (pgvector)
    sql     — text-to-SQL with Schema Intelligence context
    hybrid  — pick-or-combine based on the query
"""
from .vector import vector_retrieve
from .sql import generate_sql, execute_sql
from .hybrid import hybrid_retrieve

__all__ = ["vector_retrieve", "generate_sql", "execute_sql", "hybrid_retrieve"]
