"""Unit checks for the PostgreSQL compatibility layer without requiring a live database.

Run with: uv run test_postgres_adapter.py
"""

from __future__ import annotations

import os

os.environ["DATABASE_URL"] = "postgresql://example.invalid/expense_tracker"
os.environ["EXPENSE_REQUIRE_AUTH"] = "1"

import main  # noqa: E402


class FakeCursor:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, object]] = []
        self.rowcount = len(rows)

    def execute(self, statement: str, params: object = None) -> None:
        self.statements.append((statement, params))

    def fetchone(self) -> dict[str, object] | None:
        return self.rows.pop(0) if self.rows else None

    def fetchall(self) -> list[dict[str, object]]:
        rows, self.rows = self.rows, []
        return rows


class FakeRawConnection:
    def __init__(self) -> None:
        self.cursors: list[FakeCursor] = []

    def cursor(self) -> FakeCursor:
        cursor = FakeCursor([{"id": 41}]) if not self.cursors else FakeCursor([{"value": 7}])
        self.cursors.append(cursor)
        return cursor


assert main._postgres_schema_name("claim:alice") == main._postgres_schema_name("claim:alice")
assert main._postgres_schema_name("claim:alice") != main._postgres_schema_name("claim:bob")
assert main._qmark_to_pyformat("SELECT * FROM expenses WHERE id = ?") == (
    "SELECT * FROM expenses WHERE id = %s"
)

raw = FakeRawConnection()
conn = main._PostgresConnection(raw)
insert = conn.execute("INSERT INTO expenses (amount_cents) VALUES (?) RETURNING id", (715,))
assert insert.lastrowid == 41
assert insert.fetchone()["id"] == 41
assert raw.cursors[0].statements == [
    ("INSERT INTO expenses (amount_cents) VALUES (%s) RETURNING id", (715,))
]

select = conn.execute("SELECT 7 AS value WHERE id = ?", (1,))
row = select.fetchone()
assert row is not None and row[0] == 7 and row["value"] == 7

print("PostgreSQL adapter checks passed ✅")
