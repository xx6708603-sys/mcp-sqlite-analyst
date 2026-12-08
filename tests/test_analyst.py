"""Tests for mcp-sqlite-analyst (stdlib unittest, in-memory databases)."""

from __future__ import annotations

import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp_sqlite_analyst import (  # noqa: E402
    ReadOnlyViolation,
    SQLiteAnalyst,
    ToolError,
    UnknownColumnError,
    UnknownTableError,
    UnsafeQueryError,
    list_tools,
)


def make_analyst(max_rows: int = 1000) -> SQLiteAnalyst:
    """Seed an in-memory shop database, then hand it to the analyst."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            product TEXT NOT NULL,
            amount REAL NOT NULL,
            status TEXT NOT NULL
        );
        INSERT INTO customers VALUES
            (1, 'Ada', 'EU'), (2, 'Ben', 'EU'), (3, 'Cleo', 'US');
        INSERT INTO orders VALUES
            (1, 1, 'widget', 10.0, 'paid'),
            (2, 1, 'gadget', 30.0, 'paid'),
            (3, 2, 'widget', 20.0, 'paid'),
            (4, 3, 'widget',  5.0, 'refunded'),
            (5, 3, 'gadget', 15.0, 'paid');
        """
    )
    conn.commit()
    return SQLiteAnalyst(conn, max_rows=max_rows)


class IntrospectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_list_tables(self) -> None:
        names = [t["name"] for t in self.analyst.list_tables()]
        self.assertEqual(names, ["customers", "orders"])

    def test_describe_table(self) -> None:
        desc = self.analyst.describe_table("orders")
        cols = {c["name"]: c for c in desc["columns"]}
        self.assertEqual(set(cols), {"id", "customer_id", "product", "amount", "status"})
        self.assertTrue(cols["id"]["pk"])
        self.assertEqual(cols["amount"]["type"], "REAL")
        self.assertTrue(cols["product"]["notnull"])

    def test_describe_unknown_table_raises(self) -> None:
        with self.assertRaises(UnknownTableError):
            self.analyst.describe_table("nope")

    def test_foreign_keys(self) -> None:
        fks = self.analyst.foreign_keys("orders")["foreign_keys"]
        self.assertEqual(len(fks), 1)
        self.assertEqual(fks[0]["table"], "customers")
        self.assertEqual(fks[0]["from"], "customer_id")
        self.assertEqual(fks[0]["to"], "id")
        self.assertEqual(self.analyst.foreign_keys("customers")["foreign_keys"], [])

    def test_schema_overview(self) -> None:
        overview = self.analyst.schema_overview()
        by_name = {t["name"]: t for t in overview["tables"]}
        self.assertEqual(by_name["customers"]["row_count"], 3)
        self.assertEqual(by_name["orders"]["row_count"], 5)
        self.assertEqual(len(by_name["orders"]["foreign_keys"]), 1)


class QueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_simple_select(self) -> None:
        result = self.analyst.query("SELECT name FROM customers ORDER BY id")
        self.assertEqual(result.columns, ["name"])
        self.assertEqual([r["name"] for r in result.rows], ["Ada", "Ben", "Cleo"])
        self.assertFalse(result.truncated)

    def test_parameterized_query(self) -> None:
        result = self.analyst.query(
            "SELECT amount FROM orders WHERE status = ? ORDER BY id", ["paid"]
        )
        self.assertEqual([r["amount"] for r in result.rows], [10.0, 30.0, 20.0, 15.0])

    def test_named_parameters(self) -> None:
        result = self.analyst.query(
            "SELECT name FROM customers WHERE region = :region ORDER BY id",
            {"region": "EU"},
        )
        self.assertEqual([r["name"] for r in result.rows], ["Ada", "Ben"])

    def test_with_select_allowed(self) -> None:
        result = self.analyst.query(
            "WITH paid AS (SELECT * FROM orders WHERE status = 'paid') "
            "SELECT COUNT(*) AS n FROM paid"
        )
        self.assertEqual(result.rows[0]["n"], 4)

    def test_semicolon_inside_literal_allowed(self) -> None:
        result = self.analyst.query("SELECT ';' AS semi")
        self.assertEqual(result.rows[0]["semi"], ";")

    def test_empty_result_keeps_columns(self) -> None:
        result = self.analyst.query(
            "SELECT id, name FROM customers WHERE region = ?", ["APAC"]
        )
        self.assertEqual(result.columns, ["id", "name"])
        self.assertEqual(result.rows, [])
        self.assertEqual(result.row_count, 0)
        self.assertFalse(result.truncated)

    def test_join_query(self) -> None:
        result = self.analyst.query(
            "SELECT c.name AS name, SUM(o.amount) AS total "
            "FROM orders o JOIN customers c ON c.id = o.customer_id "
            "WHERE o.status = 'paid' GROUP BY c.name ORDER BY total DESC"
        )
        self.assertEqual(
            [(r["name"], r["total"]) for r in result.rows],
            [("Ada", 40.0), ("Ben", 20.0), ("Cleo", 15.0)],
        )


class ReadOnlyEnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def assert_blocked(self, sql: str) -> None:
        with self.assertRaises(UnsafeQueryError, msg=sql):
            self.analyst.query(sql)

    def test_insert_blocked(self) -> None:
        self.assert_blocked("INSERT INTO customers VALUES (9, 'Mallory', 'EU')")

    def test_update_blocked(self) -> None:
        self.assert_blocked("UPDATE customers SET region = 'XX' WHERE id = 1")

    def test_delete_blocked(self) -> None:
        self.assert_blocked("DELETE FROM customers WHERE id = 1")

    def test_drop_blocked(self) -> None:
        self.assert_blocked("DROP TABLE customers")

    def test_alter_blocked(self) -> None:
        self.assert_blocked("ALTER TABLE customers ADD COLUMN note TEXT")

    def test_create_blocked(self) -> None:
        self.assert_blocked("CREATE TABLE evil (id INTEGER)")

    def test_replace_blocked(self) -> None:
        self.assert_blocked("REPLACE INTO customers VALUES (1, 'X', 'EU')")

    def test_pragma_write_blocked(self) -> None:
        self.assert_blocked("PRAGMA user_version = 7")

    def test_pragma_read_via_query_blocked(self) -> None:
        # Introspection PRAGMAs are only available through describe_table().
        self.assert_blocked("PRAGMA table_info(customers)")

    def test_attach_blocked(self) -> None:
        self.assert_blocked("ATTACH DATABASE 'other.db' AS other")

    def test_vacuum_blocked(self) -> None:
        self.assert_blocked("VACUUM")

    def test_multi_statement_blocked(self) -> None:
        self.assert_blocked("SELECT 1; SELECT 2")

    def test_multi_statement_with_write_blocked(self) -> None:
        self.assert_blocked("SELECT * FROM customers; DELETE FROM customers")

    def test_with_delete_blocked(self) -> None:
        self.assert_blocked(
            "WITH x AS (SELECT 1) DELETE FROM customers WHERE id IN (SELECT * FROM x)"
        )

    def test_comment_smuggled_write_blocked(self) -> None:
        self.assert_blocked("/* harmless */ INSERT INTO customers VALUES (9, 'M', 'EU')")

    def test_load_extension_blocked(self) -> None:
        self.assert_blocked("SELECT load_extension('evil.so')")

    def test_empty_sql_rejected(self) -> None:
        self.assert_blocked("   ")

    def test_data_unchanged_after_blocked_writes(self) -> None:
        for sql in (
            "DELETE FROM orders",
            "UPDATE orders SET amount = 0",
            "INSERT INTO orders VALUES (99, 1, 'x', 1.0, 'paid')",
        ):
            with self.assertRaises(UnsafeQueryError):
                self.analyst.query(sql)
        result = self.analyst.query("SELECT COUNT(*) AS n, SUM(amount) AS s FROM orders")
        self.assertEqual(result.rows[0], {"n": 5, "s": 80.0})

    def test_authorizer_blocks_direct_connection_write(self) -> None:
        # Second line of defense: even bypassing SQL validation and using
        # the raw connection, the authorizer denies the write.
        with self.assertRaises(sqlite3.Error):
            self.analyst._conn.execute("DELETE FROM customers")
        result = self.analyst.query("SELECT COUNT(*) AS n FROM customers")
        self.assertEqual(result.rows[0]["n"], 3)


class InjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_or_injection_param_matches_nothing(self) -> None:
        result = self.analyst.query(
            "SELECT * FROM customers WHERE name = ?", ["' OR '1'='1"]
        )
        self.assertEqual(result.rows, [])

    def test_drop_injection_param_is_plain_data(self) -> None:
        result = self.analyst.query(
            "SELECT * FROM customers WHERE name = ?",
            ["Ada'; DROP TABLE customers; --"],
        )
        self.assertEqual(result.rows, [])
        # Table still exists and is intact.
        self.assertEqual(
            self.analyst.query("SELECT COUNT(*) AS n FROM customers").rows[0]["n"], 3
        )

    def test_union_injection_param_is_plain_data(self) -> None:
        result = self.analyst.query(
            "SELECT name FROM customers WHERE region = ?",
            ["EU' UNION SELECT name FROM customers --"],
        )
        self.assertEqual(result.rows, [])


class AggregateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_group_by_sum(self) -> None:
        result = self.analyst.aggregate(
            "orders",
            group_by=["product"],
            measures=[{"func": "sum", "column": "amount", "alias": "total"}],
            order_by=[{"column": "product"}],
        )
        self.assertEqual(
            result.rows,
            [{"product": "gadget", "total": 45.0}, {"product": "widget", "total": 35.0}],
        )

    def test_group_by_count_and_avg(self) -> None:
        result = self.analyst.aggregate(
            "orders",
            group_by=["status"],
            measures=[
                {"func": "count", "alias": "n"},
                {"func": "avg", "column": "amount", "alias": "avg_amount"},
            ],
            order_by=[{"column": "status"}],
        )
        self.assertEqual(result.rows[0], {"status": "paid", "n": 4, "avg_amount": 18.75})
        self.assertEqual(result.rows[1], {"status": "refunded", "n": 1, "avg_amount": 5.0})

    def test_aggregate_with_filter(self) -> None:
        result = self.analyst.aggregate(
            "orders",
            group_by=["customer_id"],
            measures=[{"func": "sum", "column": "amount", "alias": "total"}],
            filters=[{"column": "status", "op": "=", "value": "paid"}],
            order_by=[{"column": "total", "direction": "desc"}],
        )
        self.assertEqual(
            result.rows,
            [
                {"customer_id": 1, "total": 40.0},
                {"customer_id": 2, "total": 20.0},
                {"customer_id": 3, "total": 15.0},
            ],
        )

    def test_aggregate_count_distinct(self) -> None:
        result = self.analyst.aggregate(
            "orders",
            group_by=[],
            measures=[{"func": "count_distinct", "column": "customer_id", "alias": "buyers"}],
        )
        self.assertEqual(result.rows, [{"buyers": 3}])

    def test_aggregate_unknown_column_raises(self) -> None:
        with self.assertRaises(UnknownColumnError):
            self.analyst.aggregate(
                "orders",
                group_by=["nope"],
                measures=[{"func": "count", "alias": "n"}],
            )

    def test_aggregate_unknown_function_raises(self) -> None:
        with self.assertRaises(Exception):
            self.analyst.aggregate(
                "orders",
                group_by=["product"],
                measures=[{"func": "median", "column": "amount", "alias": "m"}],
            )

    def test_aggregate_unknown_table_raises(self) -> None:
        with self.assertRaises(UnknownTableError):
            self.analyst.aggregate(
                "nope", group_by=[], measures=[{"func": "count", "alias": "n"}]
            )

    def test_aggregate_filter_value_is_parameterized(self) -> None:
        result = self.analyst.aggregate(
            "orders",
            group_by=["product"],
            measures=[{"func": "count", "alias": "n"}],
            filters=[{"column": "status", "op": "=", "value": "paid' OR '1'='1"}],
        )
        self.assertEqual(result.rows, [])


class PivotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_pivot_sum(self) -> None:
        result = self.analyst.pivot(
            "orders", row_key="customer_id", column_key="product", value_column="amount"
        )
        self.assertEqual(result["columns"], ["gadget", "widget"])
        by_customer = {r["customer_id"]: r for r in result["rows"]}
        self.assertEqual(by_customer[1]["gadget"], 30.0)
        self.assertEqual(by_customer[1]["widget"], 10.0)
        self.assertEqual(by_customer[3]["widget"], 5.0)

    def test_pivot_fills_missing_with_zero(self) -> None:
        result = self.analyst.pivot(
            "orders", row_key="customer_id", column_key="product", value_column="amount"
        )
        by_customer = {r["customer_id"]: r for r in result["rows"]}
        # Ben (2) never bought a gadget.
        self.assertEqual(by_customer[2]["gadget"], 0)

    def test_pivot_count(self) -> None:
        result = self.analyst.pivot(
            "orders",
            row_key="status",
            column_key="product",
            value_column="id",
            agg="count",
        )
        by_status = {r["status"]: r for r in result["rows"]}
        self.assertEqual(by_status["paid"]["widget"], 2)
        self.assertEqual(by_status["paid"]["gadget"], 2)
        self.assertEqual(by_status["refunded"]["gadget"], 0)


class CsvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_query_to_csv(self) -> None:
        out = self.analyst.query_to_csv(
            "SELECT id, name FROM customers ORDER BY id"
        )
        self.assertEqual(out["row_count"], 3)
        self.assertFalse(out["truncated"])
        self.assertEqual(out["csv"], "id,name\n1,Ada\n2,Ben\n3,Cleo\n")

    def test_export_csv_to_file_object(self) -> None:
        buffer = io.StringIO()
        written = self.analyst.export_csv(
            "SELECT product, amount FROM orders WHERE id = ?", buffer, [1]
        )
        self.assertEqual(written, 1)
        self.assertEqual(buffer.getvalue(), "product,amount\nwidget,10.0\n")

    def test_export_csv_to_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            written = self.analyst.export_csv(
                "SELECT name FROM customers WHERE region = 'US'", path
            )
            self.assertEqual(written, 1)
            self.assertEqual(path.read_text(encoding="utf-8"), "name\nCleo\n")

    def test_csv_escapes_commas_and_quotes(self) -> None:
        out = self.analyst.query_to_csv("SELECT 'a,\"b\"' AS v")
        self.assertEqual(out["csv"], 'v\n"a,""b"""\n')

    def test_csv_empty_result_has_header_only(self) -> None:
        out = self.analyst.query_to_csv(
            "SELECT id FROM customers WHERE region = 'APAC'"
        )
        self.assertEqual(out["csv"], "id\n")
        self.assertEqual(out["row_count"], 0)


class RowLimitTests(unittest.TestCase):
    def test_row_limit_truncates(self) -> None:
        analyst = make_analyst(max_rows=2)
        result = analyst.query("SELECT id FROM orders ORDER BY id")
        self.assertEqual([r["id"] for r in result.rows], [1, 2])
        self.assertTrue(result.truncated)

    def test_row_limit_not_truncated_when_under(self) -> None:
        analyst = make_analyst(max_rows=10)
        result = analyst.query("SELECT id FROM orders ORDER BY id")
        self.assertEqual(result.row_count, 5)
        self.assertFalse(result.truncated)

    def test_per_query_max_rows_override(self) -> None:
        analyst = make_analyst(max_rows=100)
        result = analyst.query("SELECT id FROM orders ORDER BY id", max_rows=3)
        self.assertEqual(result.row_count, 3)
        self.assertTrue(result.truncated)

    def test_csv_respects_row_limit(self) -> None:
        analyst = make_analyst(max_rows=2)
        out = analyst.query_to_csv("SELECT id FROM orders ORDER BY id")
        self.assertEqual(out["row_count"], 2)
        self.assertTrue(out["truncated"])


class FileDatabaseTests(unittest.TestCase):
    def test_file_database_opened_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shop.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE t (id INTEGER)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            conn.close()

            with SQLiteAnalyst(path) as analyst:
                self.assertEqual(analyst.query("SELECT id FROM t").rows, [{"id": 1}])
                with self.assertRaises(UnsafeQueryError):
                    analyst.query("INSERT INTO t VALUES (2)")
                with self.assertRaises(sqlite3.Error):
                    analyst._conn.execute("INSERT INTO t VALUES (3)")

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            SQLiteAnalyst("/nonexistent/definitely-missing.db")


class ToolInterfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyst = make_analyst()

    def test_tools_list_shape(self) -> None:
        tools = list_tools()
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {"list_tables", "describe_table", "foreign_keys", "schema_overview",
             "query", "aggregate", "pivot", "export_csv"},
        )
        for tool in tools:
            self.assertIn("description", tool)
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("properties", schema)

    def test_call_tool_query(self) -> None:
        out = self.analyst.call_tool(
            "query",
            {"sql": "SELECT name FROM customers WHERE id = ?", "params": [2]},
        )
        self.assertEqual(out["rows"], [{"name": "Ben"}])
        self.assertEqual(out["row_count"], 1)

    def test_call_tool_list_tables(self) -> None:
        out = self.analyst.call_tool("list_tables")
        self.assertEqual([t["name"] for t in out["tables"]], ["customers", "orders"])

    def test_call_tool_aggregate(self) -> None:
        out = self.analyst.call_tool(
            "aggregate",
            {
                "table": "orders",
                "group_by": ["status"],
                "measures": [{"func": "count", "alias": "n"}],
            },
        )
        by_status = {r["status"]: r["n"] for r in out["rows"]}
        self.assertEqual(by_status, {"paid": 4, "refunded": 1})

    def test_call_tool_export_csv(self) -> None:
        out = self.analyst.call_tool(
            "export_csv", {"sql": "SELECT name FROM customers ORDER BY id"}
        )
        self.assertEqual(out["csv"], "name\nAda\nBen\nCleo\n")

    def test_call_tool_unknown_raises(self) -> None:
        with self.assertRaises(ToolError):
            self.analyst.call_tool("drop_everything")

    def test_call_tool_missing_argument_raises(self) -> None:
        with self.assertRaises(ToolError):
            self.analyst.call_tool("describe_table", {})

    def test_call_tool_write_attempt_raises_tool_error(self) -> None:
        with self.assertRaises(ToolError):
            self.analyst.call_tool("query", {"sql": "DELETE FROM customers"})


if __name__ == "__main__":
    unittest.main()
