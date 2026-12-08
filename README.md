# mcp-sqlite-analyst

A **read-only SQLite analysis core** with an **MCP-style tool interface**, written in pure Python (3.11+, standard library only — zero dependencies).

It is built for the "let an LLM / agent look at my database" use case: the analyst can introspect schemas, run SELECT queries, aggregate, pivot and export CSV — but it *cannot* modify the database, even if the SQL it is handed tries to. Safety is enforced in depth, not by a single regex.

## Features

- **Schema introspection** — `list_tables`, `describe_table` (columns, types, nullability, defaults, primary keys), `foreign_keys`, and a full `schema_overview` with row counts.
- **Safe read-only queries** — only a single `SELECT` / `WITH ... SELECT` statement runs. `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `REPLACE`, `PRAGMA`, `ATTACH`, `VACUUM`, multi-statement payloads and `load_extension` are all rejected.
- **Injection-proof by construction** — values always go through bound parameters (`?` / `:name`); identifiers in the structured helpers are validated against the live schema and quoted.
- **Aggregation & pivot helpers** — `aggregate()` builds GROUP BY queries from validated columns, whitelisted functions and parameterized filters; `pivot()` turns a grouped result into a row × column grid.
- **CSV export** — `query_to_csv()` returns CSV text; `export_csv()` writes to a path or file object.
- **Row-limit & timeout protection** — every query is capped (default 1000 rows, hard ceiling 10 000) with a `truncated` flag, and a per-query wall-clock budget aborts runaway queries.
- **MCP-style tools** — `list_tools()` returns tool definitions (`name` / `description` / `inputSchema`) shaped for an MCP server's `tools/list`, and `call_tool(name, arguments)` dispatches `tools/call`.

## Installation

No third-party packages are required. Clone the repository and either install it or run straight from the source tree:

```bash
git clone <this-repo>
cd mcp-sqlite-analyst

# Option A: install (setuptools, src layout)
pip install .

# Option B: no install — put src/ on the path
PYTHONPATH=src python3 examples/demo.py
```

Requires Python 3.11 or newer.

## Quick start

```python
import sqlite3
from mcp_sqlite_analyst import SQLiteAnalyst

# Seed an in-memory database, then hand the connection to the analyst.
# From this moment on, writes through the analyst are blocked.
conn = sqlite3.connect(":memory:")
conn.executescript("""
    CREATE TABLE orders (id INTEGER PRIMARY KEY, product TEXT, amount REAL);
    INSERT INTO orders VALUES (1, 'widget', 10.0), (2, 'gadget', 30.0);
""")

analyst = SQLiteAnalyst(conn)            # or SQLiteAnalyst("shop.db") for a file
print(analyst.list_tables())             # [{'name': 'orders', 'type': 'table'}]
print(analyst.query(
    "SELECT product, SUM(amount) AS total FROM orders GROUP BY product"
).rows)

# MCP-style dispatch
print([t["name"] for t in analyst.list_tools()])
print(analyst.call_tool("query", {"sql": "SELECT COUNT(*) AS n FROM orders"}))
```

For a database file, `SQLiteAnalyst("shop.db")` opens it with SQLite's `mode=ro` flag, so the engine itself refuses writes.

## Example run

`python3 examples/demo.py` seeds a small shop database (customers + orders) and exercises introspection, a parameterized query, an injection attempt, a blocked write, aggregation, pivoting, CSV export and the tool interface. Real output:

```text
== list_tables ==
[{'name': 'customers', 'type': 'table'}, {'name': 'orders', 'type': 'table'}]

== describe_table('orders') ==
{'cid': 0, 'name': 'id', 'type': 'INTEGER', 'notnull': False, 'default': None, 'pk': True}
{'cid': 1, 'name': 'customer_id', 'type': 'INTEGER', 'notnull': False, 'default': None, 'pk': False}
{'cid': 2, 'name': 'product', 'type': 'TEXT', 'notnull': False, 'default': None, 'pk': False}
{'cid': 3, 'name': 'amount', 'type': 'REAL', 'notnull': False, 'default': None, 'pk': False}
{'cid': 4, 'name': 'status', 'type': 'TEXT', 'notnull': False, 'default': None, 'pk': False}

== parameterized query (status = 'paid') ==
{'id': 1, 'product': 'widget', 'amount': 10.0}
{'id': 2, 'product': 'gadget', 'amount': 30.0}
{'id': 3, 'product': 'widget', 'amount': 20.0}
{'id': 5, 'product': 'gadget', 'amount': 15.0}

== injection attempt via parameter ==
rows matched: 0

== write attempt ==
blocked: only SELECT queries are allowed, got statement starting with 'DELETE'

== aggregate: revenue by product (paid only) ==
{'product': 'gadget', 'revenue': 45.0, 'orders': 2}
{'product': 'widget', 'revenue': 30.0, 'orders': 2}

== pivot: customer x product (sum of amount) ==
columns: ['gadget', 'widget']
{'customer_id': 1, 'gadget': 30.0, 'widget': 10.0}
{'customer_id': 2, 'gadget': 0, 'widget': 20.0}
{'customer_id': 3, 'gadget': 15.0, 'widget': 5.0}

== CSV export ==
id,name,region
1,Ada,EU
2,Ben,EU
3,Cleo,US

== MCP-style tools ==
['list_tables', 'describe_table', 'foreign_keys', 'schema_overview', 'query', 'aggregate', 'pivot', 'export_csv']
{'columns': ['n'], 'rows': [{'n': 5}], 'row_count': 1, 'truncated': False}
```

## API overview

| Method | Purpose |
|---|---|
| `list_tables(include_views=False)` | Tables/views with their type |
| `describe_table(table)` | Column metadata (name, type, notnull, default, pk) |
| `foreign_keys(table)` | Declared foreign keys |
| `schema_overview()` | Every table + columns + FKs + row count |
| `query(sql, params=None, max_rows=None)` | Single read-only SELECT → `QueryResult` |
| `aggregate(table, group_by, measures, filters=..., order_by=..., limit=...)` | GROUP BY with `count`/`count_distinct`/`sum`/`avg`/`min`/`max` |
| `pivot(table, row_key, column_key, value_column, agg="sum", fill=0)` | Row × column grid |
| `query_to_csv(sql, params=None)` | `{"csv", "row_count", "truncated"}` |
| `export_csv(sql, destination, params=None)` | Write CSV to a path/file, returns row count |
| `list_tools()` / `call_tool(name, arguments)` | MCP-style tool definitions and dispatch |

`QueryResult` carries `columns`, `rows` (list of dicts), `row_count` and `truncated`, plus `to_dict()` for JSON serialization.

### Aggregate filters

Filters are structured so values are always bound, never interpolated:

```python
analyst.aggregate(
    "orders",
    group_by=["product"],
    measures=[{"func": "sum", "column": "amount", "alias": "revenue"}],
    filters=[
        {"column": "status", "op": "=", "value": "paid"},
        {"column": "amount", "op": "BETWEEN", "value": [10, 100]},
    ],
)
```

Supported operators: `= != <> < <= > >= LIKE NOT LIKE IN NOT IN IS NULL IS NOT NULL BETWEEN`.

### Wiring into an MCP server

`list_tools()` returns definitions in the exact shape MCP expects, so a minimal server is a thin shell:

```python
tools = analyst.list_tools()                 # -> tools/list response payload
result = analyst.call_tool(name, arguments)  # -> tools/call handler
```

Tool errors (unknown tool, missing argument, read-only violation) raise `ToolError` with the underlying message preserved.

## Design

Read-only safety is layered, so no single check is load-bearing:

1. **Connection layer** — file databases open with `mode=ro`; the SQLite engine itself rejects writes.
2. **Authorizer layer** — an `sqlite3` authorizer callback denies every write/DDL action (`INSERT`, `UPDATE`, `DELETE`, `CREATE`, `DROP`, `ALTER`, `ATTACH`, `PRAGMA`, …) and `load_extension`. The only PRAGMAs permitted are the module's own introspection calls (`table_info`, `foreign_key_list`), gated by an internal flag. This layer also protects the in-memory mode, where `mode=ro` does not apply.
3. **SQL validation layer** — user SQL is scanned before execution with string literals, quoted identifiers and comments stripped out (so `'a; b'` is fine but `SELECT 1; DELETE ...` is not). Only one statement is accepted, it must start with `SELECT` or `WITH`, and any write/DDL keyword anywhere in the token stream rejects it — including `WITH ... DELETE` and comment-smuggled writes.

Additional guardrails:

- **Parameters, always.** `query()` binds `params` through SQLite; a payload like `' OR '1'='1` is just a string that matches nothing.
- **Validated identifiers.** `aggregate()` / `pivot()` check every table and column name against the live schema, whitelist aggregate functions and filter operators, and quote identifiers — there is no path for a caller to inject SQL syntax through a name.
- **Bounded work.** Results are fetched with `fetchmany(limit + 1)` so truncation is detected without materializing unbounded result sets; a progress-handler deadline (default 5 s) aborts pathological queries.
- **Zero dependencies.** Everything is `sqlite3`, `csv`, `json`-friendly dicts and friends from the standard library, which keeps the audit surface tiny — fitting for a tool whose whole job is to be safe to point at a database.

Known trade-offs: the keyword scan is intentionally strict (a column literally named `update` would be rejected in raw SQL; use the structured helpers or quote it), and dict-shaped rows collapse duplicate column names (CSV export works on raw tuples and preserves them).

## Tests

64 unit tests (stdlib `unittest`, in-memory databases) cover introspection, read-only enforcement for every write/DDL class, multi-statement and comment-smuggling attempts, injection payloads as parameters, aggregation and pivot correctness, empty results, CSV escaping, row-limit truncation, read-only file handling, and the MCP tool interface:

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
