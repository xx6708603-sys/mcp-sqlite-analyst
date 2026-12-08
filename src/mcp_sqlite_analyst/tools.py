"""MCP-style tool definitions and dispatch.

Each tool is described the way a Model Context Protocol server advertises
it -- ``name``, ``description`` and a JSON-Schema ``inputSchema`` -- so the
list can be dropped into an MCP server's ``tools/list`` response, and
:func:`call_tool` can back its ``tools/call`` handler.
"""

from __future__ import annotations

import copy
from typing import Any, Mapping

from .errors import AnalystError, ToolError

__all__ = ["TOOLS", "list_tools", "call_tool"]

_FILTER_SCHEMA = {
    "type": "array",
    "description": "Structured filters; values are always bound as parameters.",
    "items": {
        "type": "object",
        "properties": {
            "column": {"type": "string"},
            "op": {
                "type": "string",
                "enum": ["=", "!=", "<>", "<", "<=", ">", ">=", "LIKE",
                         "NOT LIKE", "IN", "NOT IN", "IS NULL",
                         "IS NOT NULL", "BETWEEN"],
                "default": "=",
            },
            "value": {},
        },
        "required": ["column"],
        "additionalProperties": False,
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_tables",
        "description": "List tables (optionally views) in the database.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_views": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "describe_table",
        "description": "Describe a table's columns: name, type, nullability, default, primary key.",
        "inputSchema": {
            "type": "object",
            "properties": {"table": {"type": "string"}},
            "required": ["table"],
            "additionalProperties": False,
        },
    },
    {
        "name": "foreign_keys",
        "description": "List foreign-key relationships declared on a table.",
        "inputSchema": {
            "type": "object",
            "properties": {"table": {"type": "string"}},
            "required": ["table"],
            "additionalProperties": False,
        },
    },
    {
        "name": "schema_overview",
        "description": "Full schema snapshot: every table with columns, foreign keys and row count.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "query",
        "description": (
            "Run a single read-only SELECT (or WITH ... SELECT) query. "
            "Writes, DDL, PRAGMA, ATTACH and multiple statements are rejected. "
            "Pass values via params (? placeholders or :name) -- never inline them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string"},
                "params": {
                    "description": "List for ? placeholders or object for :name placeholders.",
                },
                "max_rows": {"type": "integer", "minimum": 1},
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aggregate",
        "description": "GROUP BY aggregation with validated columns and parameterized filters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string"},
                "group_by": {"type": "array", "items": {"type": "string"}},
                "measures": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "func": {
                                "type": "string",
                                "enum": ["count", "count_distinct", "sum", "avg", "min", "max"],
                            },
                            "column": {"type": "string"},
                            "alias": {"type": "string"},
                        },
                        "required": ["func"],
                        "additionalProperties": False,
                    },
                },
                "filters": _FILTER_SCHEMA,
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["table", "group_by", "measures"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pivot",
        "description": "Pivot a value column by row_key x column_key using an aggregate function.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string"},
                "row_key": {"type": "string"},
                "column_key": {"type": "string"},
                "value_column": {"type": "string"},
                "agg": {
                    "type": "string",
                    "enum": ["count", "count_distinct", "sum", "avg", "min", "max"],
                    "default": "sum",
                },
                "filters": _FILTER_SCHEMA,
            },
            "required": ["table", "row_key", "column_key", "value_column"],
            "additionalProperties": False,
        },
    },
    {
        "name": "export_csv",
        "description": "Run a read-only query and return the result as CSV text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string"},
                "params": {},
                "max_rows": {"type": "integer", "minimum": 1},
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES = {t["name"] for t in TOOLS}


def list_tools() -> list[dict[str, Any]]:
    """Return a deep copy of the MCP-style tool definitions."""
    return copy.deepcopy(TOOLS)


def _require(args: Mapping[str, Any], *keys: str) -> None:
    missing = [k for k in keys if k not in args or args[k] is None]
    if missing:
        raise ToolError(f"missing required argument(s): {', '.join(missing)}")


def call_tool(analyst: Any, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
    """Dispatch an MCP-style tool call against *analyst*.

    Returns JSON-serializable data.  Raises :class:`ToolError` for unknown
    tools, missing arguments, or any analyst-level failure (including
    read-only violations), with the underlying message preserved.
    """
    args: dict[str, Any] = dict(arguments or {})
    if name not in _TOOL_NAMES:
        raise ToolError(f"unknown tool: {name!r}")

    try:
        if name == "list_tables":
            return {"tables": analyst.list_tables(bool(args.get("include_views", False)))}
        if name == "describe_table":
            _require(args, "table")
            return analyst.describe_table(args["table"])
        if name == "foreign_keys":
            _require(args, "table")
            return analyst.foreign_keys(args["table"])
        if name == "schema_overview":
            return analyst.schema_overview()
        if name == "query":
            _require(args, "sql")
            result = analyst.query(
                args["sql"], args.get("params"), max_rows=args.get("max_rows")
            )
            return result.to_dict()
        if name == "aggregate":
            _require(args, "table", "group_by", "measures")
            result = analyst.aggregate(
                args["table"],
                args["group_by"],
                args["measures"],
                filters=args.get("filters"),
                limit=args.get("limit"),
            )
            return result.to_dict()
        if name == "pivot":
            _require(args, "table", "row_key", "column_key", "value_column")
            return analyst.pivot(
                args["table"],
                args["row_key"],
                args["column_key"],
                args["value_column"],
                agg=args.get("agg", "sum"),
                filters=args.get("filters"),
            )
        if name == "export_csv":
            _require(args, "sql")
            return analyst.query_to_csv(
                args["sql"], args.get("params"), max_rows=args.get("max_rows")
            )
    except ToolError:
        raise
    except AnalystError as exc:
        raise ToolError(str(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raise ToolError(f"unhandled tool: {name!r}")  # pragma: no cover
