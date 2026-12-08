"""mcp-sqlite-analyst: a read-only SQLite analysis core with MCP-style tools.

Zero dependencies -- Python 3.11+ standard library only.

Quick start::

    import sqlite3
    from mcp_sqlite_analyst import SQLiteAnalyst

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'ada')")

    analyst = SQLiteAnalyst(conn)
    print(analyst.list_tables())
    print(analyst.query("SELECT * FROM t WHERE id = ?", [1]).rows)
"""

from __future__ import annotations

from .analyst import HARD_MAX_ROWS, QueryResult, SQLiteAnalyst, validate_readonly_sql
from .errors import (
    AnalystError,
    ReadOnlyViolation,
    ToolError,
    UnknownColumnError,
    UnknownTableError,
    UnsafeQueryError,
)
from .tools import call_tool, list_tools

__version__ = "0.1.0"

__all__ = [
    "SQLiteAnalyst",
    "QueryResult",
    "validate_readonly_sql",
    "list_tools",
    "call_tool",
    "HARD_MAX_ROWS",
    "AnalystError",
    "UnsafeQueryError",
    "ReadOnlyViolation",
    "UnknownTableError",
    "UnknownColumnError",
    "ToolError",
    "__version__",
]
