"""Runnable demo for mcp-sqlite-analyst.

Run from the repository root:

    python3 examples/demo.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp_sqlite_analyst import SQLiteAnalyst, UnsafeQueryError  # noqa: E402


def main() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, region TEXT);
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER REFERENCES customers(id),
            product TEXT, amount REAL, status TEXT
        );
        INSERT INTO customers VALUES (1, 'Ada', 'EU'), (2, 'Ben', 'EU'), (3, 'Cleo', 'US');
        INSERT INTO orders VALUES
            (1, 1, 'widget', 10.0, 'paid'), (2, 1, 'gadget', 30.0, 'paid'),
            (3, 2, 'widget', 20.0, 'paid'), (4, 3, 'widget', 5.0, 'refunded'),
            (5, 3, 'gadget', 15.0, 'paid');
        """
    )

    analyst = SQLiteAnalyst(conn)

    print("== list_tables ==")
    print(analyst.list_tables())

    print("\n== describe_table('orders') ==")
    for col in analyst.describe_table("orders")["columns"]:
        print(col)

    print("\n== parameterized query (status = 'paid') ==")
    result = analyst.query(
        "SELECT id, product, amount FROM orders WHERE status = ? ORDER BY id",
        ["paid"],
    )
    for row in result.rows:
        print(row)

    print("\n== injection attempt via parameter ==")
    result = analyst.query(
        "SELECT * FROM customers WHERE name = ?", ["' OR '1'='1"]
    )
    print("rows matched:", result.row_count)

    print("\n== write attempt ==")
    try:
        analyst.query("DELETE FROM orders")
    except UnsafeQueryError as exc:
        print("blocked:", exc)

    print("\n== aggregate: revenue by product (paid only) ==")
    agg = analyst.aggregate(
        "orders",
        group_by=["product"],
        measures=[
            {"func": "sum", "column": "amount", "alias": "revenue"},
            {"func": "count", "alias": "orders"},
        ],
        filters=[{"column": "status", "op": "=", "value": "paid"}],
        order_by=[{"column": "revenue", "direction": "desc"}],
    )
    for row in agg.rows:
        print(row)

    print("\n== pivot: customer x product (sum of amount) ==")
    pivot = analyst.pivot("orders", "customer_id", "product", "amount")
    print("columns:", pivot["columns"])
    for row in pivot["rows"]:
        print(row)

    print("\n== CSV export ==")
    print(analyst.query_to_csv("SELECT id, name, region FROM customers ORDER BY id")["csv"], end="")

    print("\n== MCP-style tools ==")
    print([t["name"] for t in analyst.list_tools()])
    print(analyst.call_tool("query", {"sql": "SELECT COUNT(*) AS n FROM orders"}))


if __name__ == "__main__":
    main()
