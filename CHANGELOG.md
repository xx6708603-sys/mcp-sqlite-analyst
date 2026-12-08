# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-08

### Added

- Read-only SQLite analysis core (`SQLiteAnalyst`) with zero dependencies
  (Python 3.11+ standard library only).
- Schema introspection: `list_tables`, `describe_table`, `foreign_keys`,
  `schema_overview`.
- Defense-in-depth read-only enforcement: `mode=ro` connections for files,
  an `sqlite3` authorizer denying writes/DDL/`load_extension`, and
  pre-execution SQL validation (single SELECT/WITH statement, keyword
  scan with literals and comments stripped, multi-statement rejection).
- Parameterized queries (`?` and `:name`) with row-limit truncation
  detection and a per-query timeout.
- Structured `aggregate()` (GROUP BY with validated identifiers,
  whitelisted functions, parameterized filters) and `pivot()` helpers.
- CSV export via `query_to_csv()` and `export_csv()`.
- MCP-style tool interface: `list_tools()` definitions with JSON-Schema
  `inputSchema`, and `call_tool()` dispatch for eight tools.
- 64 unit tests covering enforcement, injection resistance, aggregation,
  pivoting, CSV output, row limits and the tool interface.
- Runnable demo in `examples/demo.py`.
