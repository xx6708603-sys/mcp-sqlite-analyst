"""Read-only SQLite analysis core.

Safety model (defense in depth):

1. **Connection layer** -- file databases are opened with SQLite's
   ``mode=ro`` URI flag, so the engine itself refuses writes.
2. **Authorizer layer** -- an ``sqlite3`` authorizer callback denies every
   write/DDL action (INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, ATTACH,
   PRAGMA, ...).  ``load_extension`` is denied as well.  The only PRAGMAs
   allowed are the internal introspection ones issued by this module.
3. **SQL validation layer** -- user SQL is scanned (with string literals
   and comments stripped) before execution: only a single ``SELECT`` or
   ``WITH ... SELECT`` statement is accepted, and any write/DDL keyword
   rejects the query.  This catches multi-statement smuggling even before
   the authorizer would.

All user-supplied *values* go through bound parameters (``?`` / ``:name``),
never string interpolation, so classic SQL injection payloads are treated
as plain data.  Identifiers (table/column names) used by the structured
helpers are validated against the live schema and quoted, never trusted.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Mapping, Sequence, TextIO
from urllib.parse import quote

from .errors import (
    AnalystError,
    ReadOnlyViolation,
    UnknownColumnError,
    UnknownTableError,
    UnsafeQueryError,
)

__all__ = ["SQLiteAnalyst", "QueryResult", "validate_readonly_sql", "HARD_MAX_ROWS"]

#: Absolute ceiling for any single query, regardless of caller requests.
HARD_MAX_ROWS = 10_000

#: Keywords that mark a statement as not read-only.
_FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE",
        "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX", "ANALYZE",
        "TRUNCATE", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
        "GRANT", "REVOKE", "INTO", "LOAD_EXTENSION",
    }
)

_AGG_FUNCS = {
    "count": "COUNT",
    "count_distinct": "COUNT(DISTINCT {col})",
    "sum": "SUM",
    "avg": "AVG",
    "min": "MIN",
    "max": "MAX",
}

_FILTER_OPS = {
    "=", "!=", "<>", "<", "<=", ">", ">=", "LIKE", "NOT LIKE",
    "IN", "NOT IN", "IS NULL", "IS NOT NULL", "BETWEEN",
}

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# ---------------------------------------------------------------------------
# SQL validation helpers
# ---------------------------------------------------------------------------

def _strip_literals_and_comments(sql: str) -> str:
    """Return *sql* with string literals, quoted identifiers and comments
    removed, so keyword/semicolon scanning cannot be fooled by (or falsely
    trigger on) literal contents."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        two = sql[i : i + 2]
        if two == "--":  # line comment
            j = sql.find("\n", i)
            i = n if j == -1 else j
        elif two == "/*":  # block comment
            j = sql.find("*/", i + 2)
            i = n if j == -1 else j + 2
            out.append(" ")
        elif ch in ("'", '"', "`"):  # quoted literal / identifier
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if sql[j : j + 2] == ch * 2:  # escaped quote
                        j += 2
                        continue
                    break
                j += 1
            out.append(" ? ")
            i = j + 1
        elif ch == "[":  # bracket-quoted identifier
            j = sql.find("]", i + 1)
            out.append(" ? ")
            i = n if j == -1 else j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> str:
    """Validate that *sql* is a single read-only SELECT statement.

    Returns the original SQL on success; raises :class:`UnsafeQueryError`
    (or its :class:`ReadOnlyViolation` subclass) otherwise.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeQueryError("SQL must be a non-empty string")

    cleaned = _strip_literals_and_comments(sql)

    # Multi-statement check: after removing one optional trailing semicolon,
    # any remaining ';' means more than one statement.
    body = cleaned.strip()
    if body.endswith(";"):
        body = body[:-1].strip()
    if ";" in body:
        raise UnsafeQueryError("multiple statements are not allowed")

    tokens = [t.upper() for t in _TOKEN_RE.findall(body)]
    if not tokens:
        raise UnsafeQueryError("could not parse SQL statement")

    first = tokens[0]
    if first not in ("SELECT", "WITH"):
        raise ReadOnlyViolation(
            f"only SELECT queries are allowed, got statement starting with {first!r}"
        )
    if first == "WITH" and "SELECT" not in tokens:
        raise ReadOnlyViolation("WITH clause must end in a SELECT")

    bad = _FORBIDDEN_KEYWORDS.intersection(tokens)
    if bad:
        raise ReadOnlyViolation(
            f"forbidden keyword(s) in read-only query: {', '.join(sorted(bad))}"
        )
    return sql


def _quote_ident(name: str) -> str:
    """Quote an already-validated identifier for safe embedding in SQL."""
    return '"' + name.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------

@dataclass
class QueryResult:
    """Result of a read-only query.

    ``rows`` is a list of dicts keyed by column name.  If a query selects
    two columns with the same name, the later one wins in the dict form;
    use :meth:`SQLiteAnalyst.export_csv` (which works on raw tuples) when
    duplicate column names matter.
    """

    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "rows": [dict(r) for r in self.rows],
            "row_count": self.row_count,
            "truncated": self.truncated,
        }


# ---------------------------------------------------------------------------
# Analyst
# ---------------------------------------------------------------------------

class SQLiteAnalyst:
    """Read-only analyst over a SQLite database.

    Parameters
    ----------
    source:
        Either a filesystem path (opened read-only via ``mode=ro``), the
        string ``":memory:"`` for an empty in-memory database, or an
        existing :class:`sqlite3.Connection`.  Passing a connection is the
        way to analyze an in-memory database you seeded yourself: create
        and populate it first, then hand it over -- from that moment the
        authorizer blocks all writes through this analyst.
    max_rows:
        Default row cap for queries (hard ceiling :data:`HARD_MAX_ROWS`).
    timeout_seconds:
        Per-query wall-clock budget enforced with a progress handler.
    """

    def __init__(
        self,
        source: str | Path | sqlite3.Connection = ":memory:",
        *,
        max_rows: int = 1000,
        timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(max_rows, int) or max_rows <= 0:
            raise ValueError("max_rows must be a positive integer")
        self.max_rows = min(max_rows, HARD_MAX_ROWS)
        self.timeout_seconds = float(timeout_seconds)
        self._internal = False  # True while issuing introspection PRAGMAs
        self._owns_connection = False

        if isinstance(source, sqlite3.Connection):
            self._conn = source
        elif isinstance(source, (str, Path)) and str(source) == ":memory:":
            self._conn = sqlite3.connect(":memory:")
            self._owns_connection = True
        elif isinstance(source, (str, Path)):
            path = Path(source).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"database file not found: {path}")
            uri = "file:" + quote(str(path.resolve())) + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
            self._owns_connection = True
        else:
            raise TypeError("source must be a path, ':memory:' or sqlite3.Connection")

        self._conn.set_authorizer(self._authorizer)

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        if self._owns_connection:
            self._conn.close()

    def __enter__(self) -> "SQLiteAnalyst":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- authorizer ----------------------------------------------------------

    def _authorizer(self, action: int, arg1: Any, arg2: Any, db: Any, trigger: Any) -> int:
        allowed = {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_TRANSACTION,
        }
        if action in allowed:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            # Deny extension loading; allow ordinary scalar/aggregate funcs.
            if str(arg2).lower() == "load_extension":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and self._internal:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    # -- low-level execution -------------------------------------------------

    def _effective_limit(self, max_rows: int | None) -> int:
        if max_rows is None:
            return self.max_rows
        if not isinstance(max_rows, int) or max_rows <= 0:
            raise ValueError("max_rows must be a positive integer")
        return min(max_rows, HARD_MAX_ROWS)

    @staticmethod
    def _normalize_params(params: Any) -> tuple | dict:
        if params is None:
            return ()
        if isinstance(params, Mapping):
            return dict(params)
        if isinstance(params, (list, tuple)):
            return tuple(params)
        raise TypeError("params must be None, a list/tuple, or a dict")

    def _run(
        self,
        sql: str,
        params: Any = None,
        max_rows: int | None = None,
        *,
        validate: bool = True,
    ) -> tuple[list[str], list[tuple], bool]:
        """Execute SQL and return (columns, raw rows, truncated)."""
        if validate:
            validate_readonly_sql(sql)
        limit = self._effective_limit(max_rows)
        bound = self._normalize_params(params)

        deadline = time.monotonic() + self.timeout_seconds

        def _progress() -> int:
            return 1 if time.monotonic() > deadline else 0

        self._conn.set_progress_handler(_progress, 1000)
        try:
            cursor = self._conn.execute(sql, bound)
            columns = [d[0] for d in (cursor.description or [])]
            fetched = cursor.fetchmany(limit + 1)
        except sqlite3.Error as exc:
            raise AnalystError(f"query failed: {exc}") from exc
        finally:
            self._conn.set_progress_handler(None, 0)

        truncated = len(fetched) > limit
        return columns, fetched[:limit], truncated

    def _internal_query(self, sql: str, params: Any = None) -> list[tuple]:
        """Run an introspection statement (PRAGMA / sqlite_master)."""
        self._internal = True
        try:
            cursor = self._conn.execute(sql, self._normalize_params(params))
            return cursor.fetchall()
        except sqlite3.Error as exc:
            raise AnalystError(f"introspection failed: {exc}") from exc
        finally:
            self._internal = False

    # -- schema introspection --------------------------------------------------

    def list_tables(self, include_views: bool = False) -> list[dict[str, Any]]:
        """List tables (and optionally views) with their type."""
        types = ("table", "view") if include_views else ("table",)
        placeholders = ", ".join("?" for _ in types)
        rows = self._internal_query(
            "SELECT name, type FROM sqlite_master "
            f"WHERE type IN ({placeholders}) AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name",
            types,
        )
        return [{"name": name, "type": typ} for name, typ in rows]

    def _require_table(self, table: str) -> str:
        names = {t["name"] for t in self.list_tables(include_views=True)}
        if table not in names:
            raise UnknownTableError(f"unknown table or view: {table!r}")
        return table

    def describe_table(self, table: str) -> dict[str, Any]:
        """Return column metadata for *table*."""
        self._require_table(table)
        rows = self._internal_query(f"PRAGMA table_info({_quote_ident(table)})")
        columns = [
            {
                "cid": cid,
                "name": name,
                "type": decl or "",
                "notnull": bool(notnull),
                "default": default,
                "pk": bool(pk),
            }
            for cid, name, decl, notnull, default, pk in rows
        ]
        return {"table": table, "columns": columns}

    def foreign_keys(self, table: str) -> dict[str, Any]:
        """Return foreign-key definitions for *table*."""
        self._require_table(table)
        rows = self._internal_query(f"PRAGMA foreign_key_list({_quote_ident(table)})")
        fks = [
            {
                "id": r[0],
                "seq": r[1],
                "table": r[2],
                "from": r[3],
                "to": r[4],
                "on_update": r[5],
                "on_delete": r[6],
                "match": r[7],
            }
            for r in rows
        ]
        return {"table": table, "foreign_keys": fks}

    def schema_overview(self) -> dict[str, Any]:
        """Full schema snapshot: tables, columns, foreign keys, row counts."""
        tables = []
        for entry in self.list_tables(include_views=True):
            name = entry["name"]
            count_rows = self._internal_query(
                f"SELECT COUNT(*) FROM {_quote_ident(name)}"
            )
            tables.append(
                {
                    "name": name,
                    "type": entry["type"],
                    "row_count": count_rows[0][0] if count_rows else 0,
                    "columns": self.describe_table(name)["columns"],
                    "foreign_keys": self.foreign_keys(name)["foreign_keys"],
                }
            )
        return {"tables": tables}

    # -- queries -------------------------------------------------------------

    def query(
        self,
        sql: str,
        params: Any = None,
        *,
        max_rows: int | None = None,
    ) -> QueryResult:
        """Run a single read-only SELECT with bound *params*.

        ``params`` may be a list/tuple for ``?`` placeholders or a dict for
        ``:name`` placeholders.  Values are always bound by SQLite, never
        interpolated into the SQL text.
        """
        columns, raw, truncated = self._run(sql, params, max_rows)
        rows = [dict(zip(columns, r)) for r in raw]
        return QueryResult(columns=columns, rows=rows, truncated=truncated)

    # -- structured aggregation ---------------------------------------------

    def _require_columns(self, table: str, columns: Iterable[str]) -> list[str]:
        known = {c["name"] for c in self.describe_table(table)["columns"]}
        result = []
        for col in columns:
            if col not in known:
                raise UnknownColumnError(
                    f"unknown column {col!r} on table {table!r}"
                )
            result.append(col)
        return result

    def _build_filters(
        self, table: str, filters: Sequence[Mapping[str, Any]] | None
    ) -> tuple[str, list[Any]]:
        if not filters:
            return "", []
        clauses: list[str] = []
        params: list[Any] = []
        for f in filters:
            column = f.get("column")
            op = str(f.get("op", "=")).upper()
            if op not in _FILTER_OPS:
                raise AnalystError(f"unsupported filter operator: {op!r}")
            self._require_columns(table, [column])
            col_sql = _quote_ident(column)
            if op in ("IS NULL", "IS NOT NULL"):
                clauses.append(f"{col_sql} {op}")
            elif op in ("IN", "NOT IN"):
                values = list(f.get("value") or [])
                if not values:
                    raise AnalystError(f"{op} filter needs a non-empty value list")
                clauses.append(f"{col_sql} {op} ({', '.join('?' for _ in values)})")
                params.extend(values)
            elif op == "BETWEEN":
                values = list(f.get("value") or [])
                if len(values) != 2:
                    raise AnalystError("BETWEEN filter needs [low, high]")
                clauses.append(f"{col_sql} BETWEEN ? AND ?")
                params.extend(values)
            else:
                clauses.append(f"{col_sql} {op} ?")
                params.append(f.get("value"))
        return " WHERE " + " AND ".join(clauses), params

    def aggregate(
        self,
        table: str,
        group_by: Sequence[str],
        measures: Sequence[Mapping[str, Any]],
        *,
        filters: Sequence[Mapping[str, Any]] | None = None,
        order_by: Sequence[Mapping[str, Any]] | None = None,
        limit: int | None = None,
    ) -> QueryResult:
        """GROUP BY aggregation with validated identifiers and bound values.

        ``measures`` items look like
        ``{"func": "sum", "column": "amount", "alias": "total"}`` where
        ``func`` is one of count, count_distinct, sum, avg, min, max.
        ``count`` with no column (or ``"*"``) becomes ``COUNT(*)``.
        """
        self._require_table(table)
        group_cols = self._require_columns(table, list(group_by))
        if not measures:
            raise AnalystError("aggregate needs at least one measure")

        select_parts = [_quote_ident(c) for c in group_cols]
        aliases: list[str] = []
        for m in measures:
            func = str(m.get("func", "")).lower()
            if func not in _AGG_FUNCS:
                raise AnalystError(f"unsupported aggregate function: {func!r}")
            column = m.get("column")
            alias = m.get("alias") or f"{func}_{column or 'all'}"
            if not isinstance(alias, str) or not _TOKEN_RE.fullmatch(alias):
                raise AnalystError(f"invalid measure alias: {alias!r}")
            aliases.append(alias)
            if func == "count" and column in (None, "*"):
                expr = "COUNT(*)"
            elif func == "count_distinct":
                self._require_columns(table, [column])
                expr = f"COUNT(DISTINCT {_quote_ident(column)})"
            else:
                self._require_columns(table, [column])
                expr = f"{_AGG_FUNCS[func]}({_quote_ident(column)})"
            select_parts.append(f"{expr} AS {_quote_ident(alias)}")

        where_sql, params = self._build_filters(table, filters)
        sql = f"SELECT {', '.join(select_parts)} FROM {_quote_ident(table)}{where_sql}"
        if group_cols:
            sql += " GROUP BY " + ", ".join(_quote_ident(c) for c in group_cols)

        if order_by:
            order_parts = []
            sortable = set(group_cols) | set(aliases)
            for o in order_by:
                key = o.get("column") or o.get("alias")
                direction = str(o.get("direction", "asc")).upper()
                if key not in sortable:
                    raise AnalystError(f"cannot order by unknown key: {key!r}")
                if direction not in ("ASC", "DESC"):
                    raise AnalystError(f"invalid sort direction: {direction!r}")
                order_parts.append(f"{_quote_ident(key)} {direction}")
            sql += " ORDER BY " + ", ".join(order_parts)

        effective_limit = self._effective_limit(limit)
        sql += " LIMIT ?"
        params.append(effective_limit + 1)  # +1 to detect truncation

        columns, raw, _ = self._run(sql, params, max_rows=effective_limit + 1)
        truncated = len(raw) > effective_limit
        rows = [dict(zip(columns, r)) for r in raw[:effective_limit]]
        return QueryResult(columns=columns, rows=rows, truncated=truncated)

    def pivot(
        self,
        table: str,
        row_key: str,
        column_key: str,
        value_column: str,
        *,
        agg: str = "sum",
        fill: Any = 0,
        filters: Sequence[Mapping[str, Any]] | None = None,
        max_columns: int = 50,
    ) -> dict[str, Any]:
        """Pivot *value_column* by *row_key* x *column_key*.

        Returns ``{"row_key", "column_key", "columns", "rows"}`` where each
        row is a dict keyed by the row-key name plus one string key per
        distinct column-key value; missing combinations get *fill*.
        """
        grouped = self.aggregate(
            table,
            group_by=[row_key, column_key],
            measures=[{"func": agg, "column": value_column, "alias": "value"}],
            filters=filters,
            limit=HARD_MAX_ROWS,
        )
        column_values: list[str] = []
        seen: set[str] = set()
        grid: dict[Any, dict[str, Any]] = {}
        row_order: list[Any] = []
        for row in grouped.rows:
            col_label = str(row[column_key])
            if col_label not in seen:
                seen.add(col_label)
                column_values.append(col_label)
                if len(column_values) > max_columns:
                    raise AnalystError(
                        f"pivot would exceed max_columns={max_columns}"
                    )
            rkey = row[row_key]
            if rkey not in grid:
                grid[rkey] = {}
                row_order.append(rkey)
            grid[rkey][col_label] = row["value"]

        column_values.sort()
        rows = []
        for rkey in row_order:
            entry: dict[str, Any] = {row_key: rkey}
            for col_label in column_values:
                entry[col_label] = grid[rkey].get(col_label, fill)
            rows.append(entry)
        return {
            "row_key": row_key,
            "column_key": column_key,
            "columns": column_values,
            "rows": rows,
        }

    # -- CSV export ------------------------------------------------------------

    @staticmethod
    def rows_to_csv(columns: Sequence[str], raw_rows: Iterable[Sequence[Any]]) -> str:
        """Serialize raw rows (tuples/lists) to a CSV string."""
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(list(columns))
        for row in raw_rows:
            writer.writerow(["" if v is None else v for v in row])
        return buffer.getvalue()

    def query_to_csv(
        self,
        sql: str,
        params: Any = None,
        *,
        max_rows: int | None = None,
    ) -> dict[str, Any]:
        """Run *sql* and return ``{"csv", "row_count", "truncated"}``."""
        columns, raw, truncated = self._run(sql, params, max_rows)
        return {
            "csv": self.rows_to_csv(columns, raw),
            "row_count": len(raw),
            "truncated": truncated,
        }

    def export_csv(
        self,
        sql: str,
        destination: str | Path | TextIO | BinaryIO,
        params: Any = None,
        *,
        max_rows: int | None = None,
    ) -> int:
        """Run *sql* and write the result as CSV to *destination*.

        *destination* may be a path or an open text/binary file object.
        Returns the number of data rows written.
        """
        result = self.query_to_csv(sql, params, max_rows=max_rows)
        text = result["csv"]
        if isinstance(destination, (str, Path)):
            Path(destination).write_text(text, encoding="utf-8", newline="")
        elif isinstance(destination, io.TextIOBase):
            destination.write(text)
        else:  # binary file-like
            destination.write(text.encode("utf-8"))
        return int(result["row_count"])

    # -- MCP-style tools -------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        from .tools import list_tools

        return list_tools()

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        from .tools import call_tool

        return call_tool(self, name, arguments or {})
