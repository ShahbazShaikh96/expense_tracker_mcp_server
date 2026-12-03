"""Verify that hosted-style requests fail closed without a caller identity.

Run with: uv run test_auth_guard.py
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ["EXPENSE_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "auth-guard.db")
os.environ["EXPENSE_REQUIRE_AUTH"] = "1"
os.environ["EXPENSE_REQUIRE_PERSISTENT_DB"] = "0"

import main  # noqa: E402

main.get_access_token = lambda: None
main.get_http_headers = lambda **_: {}

result = main.account_info()
assert result["ok"] is False
assert result["authenticated"] is False
assert result["auth_required"] is True
assert result["storage"] == "no caller-scoped database selected"
assert "No authenticated user identity" in result["error"]

# A rotating opaque bearer token must not become a new user database.
main._TRUST_GATEWAY_TOKEN = True
main.get_http_headers = lambda **_: {"authorization": "Bearer opaque-token"}
rotating = main.account_info()
assert rotating["ok"] is False
assert "No authenticated user identity" in rotating["error"]

print("Authentication guard passed ✅")
