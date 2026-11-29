"""Personal Expense Tracker — a local MCP server (FastMCP + SQLite).

Run it with:  uv run main.py
Inspect it:   uv run fastmcp dev inspector main.py   (or: uv run fastmcp dev main.py)

All data lives in ``expenses.db`` next to this file (override with the
EXPENSE_DB_PATH environment variable, which is handy for tests).
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator, Literal

from fastmcp import FastMCP

# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #

DB_PATH = Path(os.environ.get("EXPENSE_DB_PATH") or Path(__file__).resolve().parent / "expenses.db")

DEFAULT_CATEGORIES = [
    "food", "groceries", "transport", "rent", "utilities", "health",
    "shopping", "entertainment", "travel", "education", "subscriptions",
    "gifts", "other",
]
CREDIT_CATEGORIES = ["salary", "refund", "reimbursement", "gift", "interest", "other"]

Kind = Literal["expense", "credit"]

mcp = FastMCP(
    "Expense Tracker",
    instructions=(
        "Personal expense tracker. Use add_expense for money spent and add_credit for "
        "money received (income, refunds, reimbursements). Dates are YYYY-MM-DD and "
        "default to today. Amounts are positive numbers; the kind (expense/credit) "
        "decides the direction. Net balance = credits - expenses."
    ),
)


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success, roll back on error, always close."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create the table and indexes if they don't exist yet."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                kind           TEXT    NOT NULL DEFAULT 'expense'
                               CHECK (kind IN ('expense', 'credit')),
                amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
                category       TEXT    NOT NULL,
                description    TEXT    NOT NULL DEFAULT '',
                payment_method TEXT    NOT NULL DEFAULT '',
                date           TEXT    NOT NULL,            -- ISO YYYY-MM-DD
                created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_expenses_date     ON expenses(date);
            CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);
            CREATE INDEX IF NOT EXISTS idx_expenses_kind     ON expenses(kind);
            """
        )


init_db()

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _to_cents(amount: float | int | str) -> int:
    """Validate a positive amount with at most 2 decimals and convert to cents."""
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid amount: {amount!r}. Provide a number like 12.50.")
    if not value.is_finite():
        raise ValueError(f"Invalid amount: {amount!r}.")
    if value <= 0:
        raise ValueError("Amount must be greater than zero.")
    if value != value.quantize(Decimal("0.01")):
        raise ValueError("Amount can have at most 2 decimal places.")
    return int(value * 100)


def _parse_date(value: str | None, *, default_today: bool = False) -> str | None:
    """Validate a YYYY-MM-DD string; return it normalised (or today / None)."""
    if value is None or value == "":
        return date.today().isoformat() if default_today else None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError(f"Invalid date: {value!r}. Use the format YYYY-MM-DD.")


def _clean_category(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if not cleaned:
        raise ValueError("Category cannot be empty.")
    return cleaned


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "amount": row["amount_cents"] / 100,
        "category": row["category"],
        "description": row["description"],
        "payment_method": row["payment_method"],
        "date": row["date"],
    }


def _fetch(conn: sqlite3.Connection, record_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM expenses WHERE id = ?", (record_id,)).fetchone()


def _insert(kind: Kind, amount, category, description, payment_method, on_date) -> dict[str, Any]:
    try:
        cents = _to_cents(amount)
        cat = _clean_category(category)
        day = _parse_date(on_date, default_today=True)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO expenses (kind, amount_cents, category, description, payment_method, date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (kind, cents, cat, description.strip(), payment_method.strip().lower(), day),
        )
        row = _fetch(conn, cur.lastrowid)
    return {"ok": True, "message": f"{kind.capitalize()} recorded.", "record": _row(row)}


def _filters(
    start_date: str | None, end_date: str | None, category: str | None,
    search: str | None, kind: str | None,
) -> tuple[str, list[Any]]:
    """Build a parameterised WHERE clause. Raises ValueError on bad input."""
    start, end = _parse_date(start_date), _parse_date(end_date)
    if start and end and start > end:
        raise ValueError("start_date must not be after end_date.")
    if kind not in (None, "all", "expense", "credit"):
        raise ValueError("kind must be 'expense', 'credit' or 'all'.")

    clauses, params = [], []
    if start:
        clauses.append("date >= ?"); params.append(start)
    if end:
        clauses.append("date <= ?"); params.append(end)
    if category:
        clauses.append("category = ?"); params.append(category.strip().lower())
    if search:
        like = f"%{search.strip()}%"
        clauses.append("(description LIKE ? OR category LIKE ? OR payment_method LIKE ?)")
        params += [like, like, like]
    if kind in ("expense", "credit"):
        clauses.append("kind = ?"); params.append(kind)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


@mcp.tool
def add_expense(
    amount: float,
    category: str,
    description: str = "",
    payment_method: str = "",
    date: str | None = None,
) -> dict[str, Any]:
    """Record money you SPENT.

    Args:
        amount: Positive amount, max 2 decimals (e.g. 249.50).
        category: Category such as food, transport, rent (see expense://categories).
        description: Optional note, e.g. "Lunch with Sam".
        payment_method: Optional, e.g. cash, card, upi.
        date: Optional YYYY-MM-DD; defaults to today.

    Returns:
        {"ok": True, "record": {...}} or {"ok": False, "error": "..."}.
    """
    return _insert("expense", amount, category, description, payment_method, date)


@mcp.tool
def add_credit(
    amount: float,
    category: str = "other",
    description: str = "",
    payment_method: str = "",
    date: str | None = None,
) -> dict[str, Any]:
    """Record money you RECEIVED: income, a refund, or a reimbursement.

    Credits increase your net balance and are tracked alongside expenses.

    Args:
        amount: Positive amount, max 2 decimals.
        category: e.g. salary, refund, reimbursement, gift, interest, other.
        description: Optional note, e.g. "Amazon return".
        payment_method: Optional, e.g. bank transfer.
        date: Optional YYYY-MM-DD; defaults to today.
    """
    return _insert("credit", amount, category, description, payment_method, date)


@mcp.tool
def list_expenses(
    start_date: str | None = None,
    end_date: str | None = None,
    category: str | None = None,
    search: str | None = None,
    kind: Literal["all", "expense", "credit"] = "all",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List transactions (newest first) with optional filters.

    Args:
        start_date: Inclusive lower bound, YYYY-MM-DD.
        end_date: Inclusive upper bound, YYYY-MM-DD.
        category: Exact category match (case-insensitive).
        search: Substring match against description, category, payment method.
        kind: "expense", "credit", or "all" (default).
        limit: Max rows to return (1-500, default 50).
        offset: Rows to skip, for paging.
    """
    if not 1 <= limit <= 500:
        return _error("limit must be between 1 and 500.")
    if offset < 0:
        return _error("offset must be 0 or greater.")
    try:
        where, params = _filters(start_date, end_date, category, search, kind)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM expenses{where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM expenses{where} ORDER BY date DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    return {
        "ok": True,
        "count": len(rows),
        "total_matching": total,
        "has_more": offset + len(rows) < total,
        "records": [_row(r) for r in rows],
    }


@mcp.tool
def summarize_expenses(
    start_date: str | None = None,
    end_date: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Summarise spending and credits: totals, net balance and category breakdowns.

    Args:
        start_date: Optional inclusive lower bound, YYYY-MM-DD.
        end_date: Optional inclusive upper bound, YYYY-MM-DD.
        category: Optional single category to focus on.

    Returns:
        total_expenses, total_credits, net_balance (credits - expenses),
        per-category breakdowns (with % share of spending), the largest expense,
        and the average spend per active day.
    """
    try:
        where, params = _filters(start_date, end_date, category, None, None)
    except ValueError as exc:
        return _error(str(exc))

    with get_db() as conn:
        by_kind = {
            r["kind"]: (r["total"], r["n"])
            for r in conn.execute(
                f"SELECT kind, SUM(amount_cents) AS total, COUNT(*) AS n FROM expenses{where} GROUP BY kind",
                params,
            )
        }
        breakdown = {}
        for kind in ("expense", "credit"):
            extra = (" AND " if where else " WHERE ") + "kind = ?"
            breakdown[kind] = conn.execute(
                f"SELECT category, SUM(amount_cents) AS total, COUNT(*) AS n "
                f"FROM expenses{where}{extra} GROUP BY category ORDER BY total DESC",
                [*params, kind],
            ).fetchall()
        extra = (" AND " if where else " WHERE ") + "kind = 'expense'"
        biggest = conn.execute(
            f"SELECT * FROM expenses{where}{extra} ORDER BY amount_cents DESC, id DESC LIMIT 1", params
        ).fetchone()
        active_days = conn.execute(
            f"SELECT COUNT(DISTINCT date) FROM expenses{where}{extra}", params
        ).fetchone()[0]

    spent_c, spent_n = by_kind.get("expense", (0, 0))
    got_c, got_n = by_kind.get("credit", (0, 0))

    def pack(rows: list[sqlite3.Row], grand_total: int) -> list[dict[str, Any]]:
        return [
            {
                "category": r["category"],
                "total": r["total"] / 100,
                "count": r["n"],
                "percent": round(r["total"] * 100 / grand_total, 1) if grand_total else 0.0,
            }
            for r in rows
        ]

    return {
        "ok": True,
        "period": {"start_date": start_date or None, "end_date": end_date or None, "category": category},
        "total_expenses": spent_c / 100,
        "expense_count": spent_n,
        "total_credits": got_c / 100,
        "credit_count": got_n,
        "net_balance": (got_c - spent_c) / 100,
        "expenses_by_category": pack(breakdown["expense"], spent_c),
        "credits_by_category": pack(breakdown["credit"], got_c),
        "largest_expense": _row(biggest) if biggest else None,
        "avg_spend_per_active_day": round(spent_c / 100 / active_days, 2) if active_days else 0.0,
    }


@mcp.tool
def edit_expense(
    id: int,
    amount: float | None = None,
    category: str | None = None,
    description: str | None = None,
    payment_method: str | None = None,
    date: str | None = None,
) -> dict[str, Any]:
    """Update an expense or credit by ID. Only the fields you pass are changed.

    Args:
        id: The record ID (see list_expenses).
        amount: New positive amount.
        category: New category.
        description: New description (pass "" to clear).
        payment_method: New payment method (pass "" to clear).
        date: New date, YYYY-MM-DD.
    """
    try:
        updates: dict[str, Any] = {}
        if amount is not None:
            updates["amount_cents"] = _to_cents(amount)
        if category is not None:
            updates["category"] = _clean_category(category)
        if description is not None:
            updates["description"] = description.strip()
        if payment_method is not None:
            updates["payment_method"] = payment_method.strip().lower()
        if date is not None:
            updates["date"] = _parse_date(date)
    except ValueError as exc:
        return _error(str(exc))
    if not updates:
        return _error("Nothing to update: provide at least one field to change.")

    # Column names come from the fixed dict above, never from user input.
    assignments = ", ".join(f"{col} = ?" for col in updates)
    with get_db() as conn:
        before = _fetch(conn, id)
        if before is None:
            return _error(f"No record found with id {id}.")
        conn.execute(f"UPDATE expenses SET {assignments} WHERE id = ?", [*updates.values(), id])
        after = _fetch(conn, id)
    return {"ok": True, "message": f"Record {id} updated.", "before": _row(before), "after": _row(after)}


@mcp.tool
def delete_expense(id: int) -> dict[str, Any]:
    """Delete an expense or credit by ID. The deleted record is returned for reference.

    Args:
        id: The record ID (see list_expenses).
    """
    with get_db() as conn:
        row = _fetch(conn, id)
        if row is None:
            return _error(f"No record found with id {id}.")
        conn.execute("DELETE FROM expenses WHERE id = ?", (id,))
    return {"ok": True, "message": f"Record {id} deleted.", "deleted": _row(row)}


# --------------------------------------------------------------------------- #
# Resources & prompts (creative extras)
# --------------------------------------------------------------------------- #


@mcp.resource("expense://categories")
def categories() -> dict[str, list[str]]:
    """Suggested categories, plus any custom ones already used in your data."""
    with get_db() as conn:
        used = [r[0] for r in conn.execute("SELECT DISTINCT category FROM expenses ORDER BY category")]
    return {
        "expense_suggestions": DEFAULT_CATEGORIES,
        "credit_suggestions": CREDIT_CATEGORIES,
        "already_used": used,
    }


@mcp.prompt
def monthly_review(month: str = "") -> str:
    """Kick off a friendly review of a month's spending (month = YYYY-MM, default: this month)."""
    month = month or date.today().strftime("%Y-%m")
    return (
        f"Review my finances for {month}. Call summarize_expenses with start_date={month}-01 and "
        f"end_date={month}-31, then list_expenses for the same range. Tell me my net balance, my top "
        "3 spending categories, anything unusual, and one concrete suggestion to save money."
    )


if __name__ == "__main__":
    mcp.run()  # stdio transport, which is what Claude Desktop expects
