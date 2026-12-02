"""Regression test for caller-scoped SQLite storage.

Run with: uv run test_isolation.py
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ["EXPENSE_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "base.db")
os.environ["EXPENSE_REQUIRE_AUTH"] = "1"
os.environ["EXPENSE_REQUIRE_PERSISTENT_DB"] = "0"

import main  # noqa: E402
from fastmcp.server.auth import AccessToken  # noqa: E402


def token(subject: str) -> AccessToken:
    return AccessToken(
        token=f"token-{subject}",
        client_id="test-client",
        subject=subject,
        claims={"sub": subject},
        scopes=[],
    )


alice = token("alice")
bob = token("bob")
main.get_access_token = lambda: alice
assert main.account_info()["authenticated"] is True
main._insert("expense", 12.50, "food", "Alice lunch", "card", "2026-12-01")
alice_path = main._active_db_path()

main.get_access_token = lambda: bob
assert main.account_info()["authenticated"] is True
assert main.list_expenses()["total_matching"] == 0
main._insert("expense", 8.00, "food", "Bob lunch", "card", "2026-12-01")
bob_path = main._active_db_path()
assert alice_path != bob_path

main.get_access_token = lambda: alice
assert main.list_expenses()["total_matching"] == 1

print("Per-user isolation passed ✅")
