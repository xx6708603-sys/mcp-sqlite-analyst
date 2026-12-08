"""Exception types for mcp-sqlite-analyst."""

from __future__ import annotations


class AnalystError(Exception):
    """Base class for all analyst errors."""


class UnsafeQueryError(AnalystError):
    """Raised when a query is rejected by the read-only safety checks."""


class ReadOnlyViolation(UnsafeQueryError):
    """Raised when a query attempts to modify the database."""


class UnknownTableError(AnalystError):
    """Raised when a referenced table or view does not exist."""


class UnknownColumnError(AnalystError):
    """Raised when a referenced column does not exist on a table."""


class ToolError(AnalystError):
    """Raised when an MCP-style tool call is invalid or fails."""
