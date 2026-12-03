"""Personal Finance Tracker — MCP server (FastMCP + SQLite/PostgreSQL). v2.3

Expenses + credits  ➜  budgets  ➜  monthly analysis  ➜  recurring items  ➜  investments.

SQLite remains the default for local Claude Desktop use. Set ``DATABASE_URL`` in a hosted
deployment to use PostgreSQL for durable shared storage; each authenticated caller receives a
separate PostgreSQL schema.

Run locally over HTTP:              EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run main.py
Run over stdio (Claude Desktop):   MCP_TRANSPORT=stdio uv run main.py
Inspect:                           EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run fastmcp dev inspector main.py
Verify it loads:                   EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run fastmcp inspect main.py:mcp

FastMCP Gateway / Cloud: set the entrypoint to ``main.py:mcp``. The platform imports the ``mcp``
object and serves it over HTTP itself, so the ``__main__`` block at the bottom is ignored there.

Environment variables (all optional)
    EXPENSE_DB_PATH   base SQLite file/path (relative paths are project-relative)
    DATABASE_URL      optional PostgreSQL connection URL for hosted durable storage
    EXPENSE_REQUIRE_AUTH  require a caller identity; defaults to true for HTTP and false for stdio
    EXPENSE_TRUST_GATEWAY_TOKEN  use a Gateway-forwarded bearer token as identity
    EXPENSE_IDENTITY_HEADER  optional trusted proxy header containing the user ID
    EXPENSE_REQUIRE_PERSISTENT_DB  require an explicitly configured database path in secure/hosted mode
    EXPENSE_ALLOW_EPHEMERAL_DB  allow the /tmp fallback for local development only
    MCP_TRANSPORT     http | stdio | sse | streamable-http (default: http)
    HOST / PORT       bind address for self-hosting        (default: 127.0.0.1 / 8000)
    EXPENSE_MCP_TOKEN if set, every HTTP request must send "Authorization: Bearer <token>"

CHANGE MARKERS used in this file
    [NEW]       added in v2.0
    [CHANGED]   existed in v1, modified in v2.0
    [UNCHANGED] identical to v1
"""

from __future__ import annotations

import calendar
import base64
import binascii
import csv
import hashlib
import io
import json
import os
import secrets
import sqlite3
import statistics
import sys
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator, Literal

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier  # [NEW] optional bearer-token auth
from fastmcp.server.dependencies import get_access_token, get_http_headers
from starlette.requests import Request  # [NEW] for the /health route
from starlette.responses import JSONResponse  # [NEW]

# --------------------------------------------------------------------------- #
# Setup                                                              [CHANGED]
# --------------------------------------------------------------------------- #

APP_VERSION = "2.3.0"
SCHEMA_VERSION = 2  # SQLite schema remains v2; PostgreSQL creates the equivalent schema on first use.

PROJECT_DIR = Path(__file__).resolve().parent
_configured_db_path = os.environ.get("EXPENSE_DB_PATH", "").strip()
_DB_PATH_EXPLICIT = bool(_configured_db_path)
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()


def _resolve_db_path(raw: str) -> Path:
    """Resolve a database path, anchoring relative values to the project directory."""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else PROJECT_DIR / path


DB_PATH = _resolve_db_path(_configured_db_path) if _DB_PATH_EXPLICIT else PROJECT_DIR / "expenses.db"
RUNTIME_DB_PATH = Path(os.environ.get("TMPDIR") or "/tmp") / "expense-tracker-mcp" / "expenses.db"


def _env_flag(name: str, default: bool = False) -> bool:
    """Read a conventional boolean environment variable."""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

# [NEW] Deployment settings
TRANSPORT = os.environ.get("MCP_TRANSPORT", "http").strip().lower()
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

DEFAULT_CATEGORIES = [
    "food", "groceries", "transport", "rent", "utilities", "health",
    "shopping", "entertainment", "travel", "education", "subscriptions",
    "gifts", "other",
]
CREDIT_CATEGORIES = ["salary", "refund", "reimbursement", "gift", "interest", "other"]
ASSET_TYPES = ["stock", "etf", "mutual_fund", "crypto", "bond", "fd", "gold", "real_estate", "other"]  # [NEW]

Kind = Literal["expense", "credit"]
AssetType = Literal["stock", "etf", "mutual_fund", "crypto", "bond", "fd", "gold", "real_estate", "other"]  # [NEW]


class StaticBearerVerifier(TokenVerifier):  # [NEW]
    """Minimal auth for self-hosting: accept one shared secret as a bearer token."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if secrets.compare_digest(token.encode(), self._token.encode()):
            return AccessToken(
                token=token,
                client_id="expense-tracker-owner",
                subject="expense-tracker-owner",
                claims={"sub": "expense-tracker-owner"},
                scopes=[],
            )
        return None


_AUTH_TOKEN = os.environ.get("EXPENSE_MCP_TOKEN", "").strip()  # [NEW]
_DEFAULT_REQUIRE_AUTH = TRANSPORT not in {"stdio"}
_REQUIRE_AUTH = _env_flag("EXPENSE_REQUIRE_AUTH", default=_DEFAULT_REQUIRE_AUTH or bool(_AUTH_TOKEN))
_REQUIRE_PERSISTENT_DB = _env_flag(
    "EXPENSE_REQUIRE_PERSISTENT_DB", default=_REQUIRE_AUTH and not bool(DATABASE_URL)
)
_ALLOW_EPHEMERAL_DB = _env_flag("EXPENSE_ALLOW_EPHEMERAL_DB", default=not _REQUIRE_PERSISTENT_DB)
_TRUST_GATEWAY_TOKEN = _env_flag("EXPENSE_TRUST_GATEWAY_TOKEN", default=False)
_IDENTITY_HEADER = os.environ.get("EXPENSE_IDENTITY_HEADER", "").strip().lower()
_TRUST_IDENTITY_HEADER = _env_flag("EXPENSE_TRUST_IDENTITY_HEADER", default=False)
_LOCAL_USER_ID = os.environ.get("EXPENSE_LOCAL_USER_ID", "local-owner").strip() or "local-owner"
_INITIALIZED_DATABASES: set[Path] = set()
_INITIALIZED_POSTGRES_SCHEMAS: set[str] = set()
_DB_INIT_LOCK = threading.Lock()

mcp = FastMCP(
    "Finance Tracker",
    version=APP_VERSION,
    auth=StaticBearerVerifier(_AUTH_TOKEN) if _AUTH_TOKEN else None,  # [NEW] None => no extra auth
    instructions=(  # [CHANGED] now describes budgets, analysis, recurring items and investments
        "Personal finance tracker. Dates are YYYY-MM-DD, months are YYYY-MM; both default to today / "
        "this month. Amounts are positive numbers.\n"
        "- Cash flow: add_expense (money spent), add_credit (income, refunds, reimbursements). "
        "Net balance = credits - expenses.\n"
        "- Budgets: set_budget, budget_status. Analysis: monthly_report, compare_months, "
        "spending_trends, find_unusual_spending.\n"
        "- Recurring items (rent, subscriptions, salary): add_recurring, then apply_recurring each month.\n"
        "- Investments are NOT expenses: log them with add_investment_transaction / record_dividend, "
        "update prices with record_price, and use portfolio_summary, investment_returns and net_worth.\n"
        "- Privacy: authenticated callers are automatically assigned a separate SQLite database, or "
        "a separate PostgreSQL schema when DATABASE_URL is configured; "
        "never accept a user_id as a tool argument. Use account_info to verify the caller scope.\n"
        "- Hosted HTTP defaults to fail-closed authentication and requires an explicitly configured "
        "persistent database (DATABASE_URL for PostgreSQL, or EXPENSE_DB_PATH for SQLite); local HTTP "
        "must opt into anonymous development mode.\n"
        "Always let the tools do the arithmetic; explain their results in plain language. This is "
        "bookkeeping, not financial advice."
    ),
)


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    """Decode JWT claims without verifying them.

    This is used only for an explicitly trusted Gateway boundary. Native FastMCP
    authentication remains the preferred path because it verifies the token first.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = base64.urlsafe_b64decode(padded.encode("ascii"))
        claims = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _identity_from_access_token() -> str | None:
    """Return a stable identity from native FastMCP authentication, if present."""
    token = get_access_token()
    if token is None:
        return None
    claims = getattr(token, "claims", {}) or {}
    for claim in ("sub", "oid", "user_id", "userId", "email"):
        value = claims.get(claim)
        if value is not None and str(value).strip():
            return f"claim:{claim}:{str(value).strip()}"
    subject = getattr(token, "subject", None)
    if subject and str(subject).strip():
        return f"subject:{str(subject).strip()}"
    # A client ID identifies an OAuth application, not necessarily a person.
    # Only use it for the explicit single-owner token mode; otherwise hash the
    # token or fail closed rather than accidentally sharing users' data.
    client_id = getattr(token, "client_id", None)
    if _AUTH_TOKEN and client_id and str(client_id).strip():
        return f"client:{str(client_id).strip()}"
    raw_token = getattr(token, "token", "")
    return f"token:{hashlib.sha256(str(raw_token).encode()).hexdigest()}" if raw_token else None


def _identity_from_gateway_request() -> str | None:
    """Derive identity from an explicitly trusted Gateway-forwarded request.

    FastMCP Gateway performs authentication at its boundary. If it forwards the
    bearer token to this process, ``EXPENSE_TRUST_GATEWAY_TOKEN=1`` lets this
    server use its subject as the partition key without pretending to validate
    the Gateway's token locally. A configured identity header is an alternative
    for gateways that forward a verified subject separately.
    """
    if _TRUST_IDENTITY_HEADER and _IDENTITY_HEADER:
        headers = get_http_headers(include_all=True)
        value = headers.get(_IDENTITY_HEADER, "").strip()
        if value:
            return f"header:{_IDENTITY_HEADER}:{value}"

    if not _TRUST_GATEWAY_TOKEN:
        return None
    headers = get_http_headers(include={"authorization"})
    authorization = headers.get("authorization", "")
    if not authorization.lower().startswith("bearer "):
        return None
    raw_token = authorization[7:].strip()
    if not raw_token:
        return None
    claims = _decode_jwt_claims(raw_token)
    for claim in ("sub", "oid", "user_id", "userId", "email"):
        value = claims.get(claim)
        if value is not None and str(value).strip():
            return f"gateway:{claim}:{str(value).strip()}"
    # Do not hash an opaque access token as a user ID: OAuth refresh/rotation
    # would create a brand-new schema and make the user's records appear to
    # disappear. Require a stable subject claim or a verified identity header.
    return None


def _current_user_id() -> str:
    """Resolve the caller identity used to partition all financial data."""
    identity = _identity_from_access_token() or _identity_from_gateway_request()
    if identity:
        return identity
    if _REQUIRE_AUTH:
        raise PermissionError(
            "No authenticated user identity was available. Enable FastMCP Gateway "
            "authentication and configure EXPENSE_TRUST_GATEWAY_TOKEN=1 with a stable "
            "subject claim, or set EXPENSE_IDENTITY_HEADER plus "
            "EXPENSE_TRUST_IDENTITY_HEADER=1."
        )
    return f"local:{_LOCAL_USER_ID}"


def _active_db_path() -> Path:
    """Return the SQLite file for the current caller without using raw user input in paths."""
    user_id = _current_user_id()
    if user_id == f"local:{_LOCAL_USER_ID}":
        return DB_PATH
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:32]
    return DB_PATH.parent / "users" / f"user-{digest}.db"


class _HybridRow(dict[str, Any]):
    """A mapping row that also supports SQLite-style numeric indexes.

    The existing application uses both ``row["column"]`` and ``row[0]`` in a
    few read-only aggregate queries. PostgreSQL's dictionary rows are wrapped
    this way so the SQLite and PostgreSQL backends expose the same small API to
    the tool code.
    """

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _hybrid_row(row: Any) -> _HybridRow | None:
    """Convert a PostgreSQL dictionary row to the compatibility row type."""
    if row is None:
        return None
    if isinstance(row, _HybridRow):
        return row
    return _HybridRow(row)


class _PostgresCursor:
    """Small cursor adapter with qmark-compatible reads and ``lastrowid``."""

    def __init__(self, cursor: Any, *, returning_id: bool = False) -> None:
        self._cursor = cursor
        self._returning_row = _hybrid_row(cursor.fetchone()) if returning_id else None
        self._returning_pending = self._returning_row is not None

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> int | None:
        """Return the ID collected by an INSERT ... RETURNING id query."""
        return self._returning_row["id"] if self._returning_row else None

    def fetchone(self) -> _HybridRow | None:
        if self._returning_pending:
            self._returning_pending = False
            return self._returning_row
        return _hybrid_row(self._cursor.fetchone())

    def fetchall(self) -> list[_HybridRow]:
        rows: list[_HybridRow] = []
        if self._returning_pending:
            self._returning_pending = False
            if self._returning_row is not None:
                rows.append(self._returning_row)
        rows.extend(row for row in (_hybrid_row(r) for r in self._cursor.fetchall()) if row is not None)
        return rows

    def __iter__(self) -> Iterator[_HybridRow]:
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


def _qmark_to_pyformat(sql: str) -> str:
    """Translate the app's safe ``?`` placeholders to psycopg's ``%s`` style."""
    return sql.replace("?", "%s")


class _PostgresConnection:
    """Connection adapter that lets existing parameterized SQL run on PostgreSQL."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw

    def execute(self, sql: str, params: Any = ()) -> _PostgresCursor:
        statement = _qmark_to_pyformat(sql)
        cursor = self.raw.cursor()
        cursor.execute(statement, params if params else None)
        return _PostgresCursor(cursor, returning_id="RETURNING ID" in statement.upper())


def _postgres_schema_name(identity: str) -> str:
    """Return a safe, deterministic schema name without exposing the identity."""
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return f"user_{digest}"


def _initialize_postgres_schema(conn: _PostgresConnection) -> None:
    """Create the caller's PostgreSQL schema, tables and indexes idempotently."""
    statements = [
        """
        CREATE TABLE IF NOT EXISTS recurring (
            id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            kind           TEXT    NOT NULL CHECK (kind IN ('expense', 'credit')),
            amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
            category       TEXT    NOT NULL,
            description    TEXT    NOT NULL DEFAULT '',
            payment_method TEXT    NOT NULL DEFAULT '',
            day_of_month   INTEGER NOT NULL CHECK (day_of_month BETWEEN 1 AND 31),
            start_month    TEXT    NOT NULL,
            end_month      TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS expenses (
            id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            kind           TEXT    NOT NULL DEFAULT 'expense'
                           CHECK (kind IN ('expense', 'credit')),
            amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
            category       TEXT    NOT NULL,
            description    TEXT    NOT NULL DEFAULT '',
            payment_method TEXT    NOT NULL DEFAULT '',
            date           TEXT    NOT NULL,
            created_at     TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP::text,
            recurring_id   INTEGER REFERENCES recurring(id) ON DELETE SET NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(date)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)",
        "CREATE INDEX IF NOT EXISTS idx_expenses_kind ON expenses(kind)",
        "ALTER TABLE expenses ADD COLUMN IF NOT EXISTS recurring_id INTEGER "
        "REFERENCES recurring(id) ON DELETE SET NULL",
        "CREATE INDEX IF NOT EXISTS idx_expenses_recurring ON expenses(recurring_id)",
        """
        CREATE TABLE IF NOT EXISTS budgets (
            category    TEXT    NOT NULL,
            month       TEXT    NOT NULL DEFAULT '',
            limit_cents INTEGER NOT NULL CHECK (limit_cents > 0),
            PRIMARY KEY (category, month)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS assets (
            id         INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            name       TEXT NOT NULL,
            symbol     TEXT NOT NULL DEFAULT '',
            asset_type TEXT NOT NULL DEFAULT 'stock'
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_name_nocase ON assets (LOWER(name))",
        """
        CREATE TABLE IF NOT EXISTS investment_transactions (
            id           INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            asset_id     INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            type         TEXT    NOT NULL CHECK (type IN ('buy', 'sell', 'dividend')),
            units        TEXT    NOT NULL DEFAULT '0',
            price        TEXT    NOT NULL DEFAULT '0',
            fees_cents   INTEGER NOT NULL DEFAULT 0 CHECK (fees_cents >= 0),
            amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
            date         TEXT    NOT NULL,
            note         TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP::text
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_invtx_asset_date ON investment_transactions(asset_id, date)",
        """
        CREATE TABLE IF NOT EXISTS prices (
            asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            date     TEXT    NOT NULL,
            price    TEXT    NOT NULL,
            PRIMARY KEY (asset_id, date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        (
            "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        ),
    ]
    for statement in statements[:-1]:
        conn.execute(statement)
    conn.execute(statements[-1], ("schema_version", str(SCHEMA_VERSION)))


@contextmanager
def _postgres_connection(identity: str) -> Iterator[_PostgresConnection]:
    """Open PostgreSQL, select the caller schema, and commit one tool call safely."""
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover - exercised only in misconfigured deployments
        raise RuntimeError(
            "PostgreSQL support is enabled by DATABASE_URL, but psycopg is not installed. "
            "Run `uv sync` or deploy the latest lockfile."
        ) from exc

    raw = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    conn = _PostgresConnection(raw)
    schema = _postgres_schema_name(identity)
    try:
        # The schema name is derived from a SHA-256 digest, never from raw user input.
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        conn.execute("SELECT set_config('search_path', ?, false)", (f'"{schema}", public',))
        if schema not in _INITIALIZED_POSTGRES_SCHEMAS:
            with _DB_INIT_LOCK:
                if schema not in _INITIALIZED_POSTGRES_SCHEMAS:
                    _initialize_postgres_schema(conn)
                    raw.commit()
                    _INITIALIZED_POSTGRES_SCHEMAS.add(schema)
        yield conn
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()


def _insert_sql(sql: str) -> str:
    """Add PostgreSQL's ID-returning clause only when the hosted backend is active."""
    return f"{sql} RETURNING id" if DATABASE_URL else sql


@contextmanager
def _connection(path: Path) -> Iterator[sqlite3.Connection]:
    """Open one SQLite connection for ``path`` with transaction handling."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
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


def _initialize_db(path: Path) -> None:
    """Create tables/indexes and apply migrations to one database file."""
    with _connection(path) as conn:
        try:  # WAL = better concurrency; ignore if the filesystem doesn't support it
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass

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
                date           TEXT    NOT NULL,
                created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_expenses_date     ON expenses(date);
            CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);
            CREATE INDEX IF NOT EXISTS idx_expenses_kind     ON expenses(kind);
            """
        )

        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(expenses)")}
            if "recurring_id" not in cols:
                conn.execute("ALTER TABLE expenses ADD COLUMN recurring_id INTEGER")
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_expenses_recurring ON expenses(recurring_id);

                CREATE TABLE IF NOT EXISTS budgets (
                    category    TEXT    NOT NULL,
                    month       TEXT    NOT NULL DEFAULT '',
                    limit_cents INTEGER NOT NULL CHECK (limit_cents > 0),
                    PRIMARY KEY (category, month)
                );

                CREATE TABLE IF NOT EXISTS recurring (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind           TEXT    NOT NULL CHECK (kind IN ('expense', 'credit')),
                    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
                    category       TEXT    NOT NULL,
                    description    TEXT    NOT NULL DEFAULT '',
                    payment_method TEXT    NOT NULL DEFAULT '',
                    day_of_month   INTEGER NOT NULL CHECK (day_of_month BETWEEN 1 AND 31),
                    start_month    TEXT    NOT NULL,
                    end_month      TEXT
                );

                CREATE TABLE IF NOT EXISTS assets (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    symbol     TEXT NOT NULL DEFAULT '',
                    asset_type TEXT NOT NULL DEFAULT 'stock'
                );

                CREATE TABLE IF NOT EXISTS investment_transactions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    asset_id     INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                    type         TEXT    NOT NULL CHECK (type IN ('buy', 'sell', 'dividend')),
                    units        TEXT    NOT NULL DEFAULT '0',
                    price        TEXT    NOT NULL DEFAULT '0',
                    fees_cents   INTEGER NOT NULL DEFAULT 0 CHECK (fees_cents >= 0),
                    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
                    date         TEXT    NOT NULL,
                    note         TEXT    NOT NULL DEFAULT '',
                    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_invtx_asset_date ON investment_transactions(asset_id, date);

                CREATE TABLE IF NOT EXISTS prices (
                    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                    date     TEXT    NOT NULL,
                    price    TEXT    NOT NULL,
                    PRIMARY KEY (asset_id, date)
                );
                """
            )
            conn.execute("PRAGMA user_version = 2")


def init_db(path: Path | None = None) -> None:
    """Initialize one database, allowing a temporary fallback only in local development."""
    global DB_PATH
    if DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is configured, so PostgreSQL schemas are initialized per authenticated "
            "caller when a tool runs; init_db() is only for the SQLite backend."
        )
    if path is None and _REQUIRE_PERSISTENT_DB and not _DB_PATH_EXPLICIT:
        raise RuntimeError(
            "Secure/hosted mode requires EXPENSE_DB_PATH to point to a persistent writable database "
            "location. Refusing to use the project directory or temporary container storage."
        )
    target = path or DB_PATH
    try:
        _initialize_db(target)
    except (OSError, sqlite3.OperationalError) as exc:
        can_fallback = path is None and not _DB_PATH_EXPLICIT and target == DB_PATH
        if not can_fallback or "unable to open database file" not in str(exc).lower():
            raise RuntimeError(
                f"Unable to open SQLite database at {target}. Set EXPENSE_DB_PATH "
                "to a writable persistent location."
            ) from exc
        if not _ALLOW_EPHEMERAL_DB:
            raise RuntimeError(
                f"Unable to open SQLite database at {target}; refusing the temporary /tmp fallback. "
                "Set EXPENSE_DB_PATH to a persistent writable location, or set "
                "EXPENSE_ALLOW_EPHEMERAL_DB=1 only for local development."
            ) from exc
        _initialize_db(RUNTIME_DB_PATH)
        DB_PATH = RUNTIME_DB_PATH
        target = DB_PATH
    _INITIALIZED_DATABASES.add(target)


@contextmanager
def get_db() -> Iterator[Any]:
    """Open the current caller's SQLite file or PostgreSQL schema safely."""
    if DATABASE_URL:
        identity = _current_user_id()
        with _postgres_connection(identity) as conn:
            yield conn
        return

    path = _active_db_path()
    if path not in _INITIALIZED_DATABASES:
        with _DB_INIT_LOCK:
            if path not in _INITIALIZED_DATABASES:
                init_db(path)
    with _connection(path) as conn:
        yield conn


if not DATABASE_URL:
    init_db()

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _error(message: str) -> dict[str, Any]:  # [UNCHANGED]
    return {"ok": False, "error": message}


@mcp.tool
def account_info() -> dict[str, Any]:
    """Show the current authentication and storage scope without exposing the user ID.

    This is useful after connecting through FastMCP Gateway: ``authenticated``
    should be true, and the scope fingerprint should remain stable for that user.
    """
    try:
        identity = _current_user_id()
    except PermissionError as exc:
        return {
            "ok": False,
            "authenticated": False,
            "auth_required": _REQUIRE_AUTH,
            "storage": "no caller-scoped database selected",
            "error": str(exc),
        }
    return {
        "ok": True,
        "authenticated": not identity.startswith("local:"),
        "auth_required": _REQUIRE_AUTH,
        "persistent_storage_required": _REQUIRE_PERSISTENT_DB,
        "database_backend": "postgresql" if DATABASE_URL else "sqlite",
        "scope_fingerprint": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12],
        "storage": (
            "separate PostgreSQL schema for this authenticated caller"
            if DATABASE_URL and not identity.startswith("local:")
            else "shared PostgreSQL schema for local development"
            if DATABASE_URL
            else "separate SQLite database for this authenticated caller"
            if not identity.startswith("local:")
            else "local project SQLite database"
        ),
    }


def _today() -> date:  # [NEW] one place to get "today" (keeps tools free of the `date` param clash)
    return date.today()


def _to_cents(amount: float | int | str) -> int:  # [UNCHANGED]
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


def _fees_to_cents(fees: float | int | str) -> int:  # [NEW] like _to_cents but zero is allowed
    if Decimal(str(fees)) == 0:
        return 0
    return _to_cents(fees)


def _to_decimal(value: float | int | str, name: str, max_places: int) -> Decimal:  # [NEW]
    """Validate a positive exact decimal (units / price) with a limit on decimal places."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid {name}: {value!r}.")
    if not d.is_finite() or d <= 0:
        raise ValueError(f"{name.capitalize()} must be greater than zero.")
    if d != d.quantize(Decimal(1).scaleb(-max_places)):
        raise ValueError(f"{name.capitalize()} can have at most {max_places} decimal places.")
    return d


def _parse_date(value: str | None, *, default_today: bool = False) -> str | None:  # [UNCHANGED]
    """Validate a YYYY-MM-DD string; return it normalised (or today / None)."""
    if value is None or value == "":
        return date.today().isoformat() if default_today else None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError(f"Invalid date: {value!r}. Use the format YYYY-MM-DD.")


def _clean_category(value: str) -> str:  # [UNCHANGED]
    cleaned = (value or "").strip().lower()
    if not cleaned:
        raise ValueError("Category cannot be empty.")
    return cleaned


def _row(row: sqlite3.Row) -> dict[str, Any]:  # [CHANGED] also reports recurring_id
    return {
        "id": row["id"],
        "kind": row["kind"],
        "amount": row["amount_cents"] / 100,
        "category": row["category"],
        "description": row["description"],
        "payment_method": row["payment_method"],
        "date": row["date"],
        "recurring_id": row["recurring_id"],
    }


def _fetch(conn: sqlite3.Connection, record_id: int) -> sqlite3.Row | None:  # [UNCHANGED]
    return conn.execute("SELECT * FROM expenses WHERE id = ?", (record_id,)).fetchone()


def _insert(kind: Kind, amount, category, description, payment_method, on_date) -> dict[str, Any]:  # [UNCHANGED]
    try:
        cents = _to_cents(amount)
        cat = _clean_category(category)
        day = _parse_date(on_date, default_today=True)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        cur = conn.execute(
            _insert_sql(
                "INSERT INTO expenses (kind, amount_cents, category, description, payment_method, date) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
            (kind, cents, cat, description.strip(), payment_method.strip().lower(), day),
        )
        row = _fetch(conn, cur.lastrowid)
    return {"ok": True, "message": f"{kind.capitalize()} recorded.", "record": _row(row)}


def _filters(  # [UNCHANGED]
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


# ---- [NEW] month helpers --------------------------------------------------- #


def _month(value: str | None) -> dict[str, Any]:
    """Parse 'YYYY-MM' (default: this month) into its label, first/last day and length."""
    label = (value or "").strip() or _today().strftime("%Y-%m")
    try:
        first = datetime.strptime(label, "%Y-%m").date()
    except ValueError:
        raise ValueError(f"Invalid month: {value!r}. Use the format YYYY-MM (e.g. 2026-11).")
    days = calendar.monthrange(first.year, first.month)[1]
    return {
        "label": first.strftime("%Y-%m"),
        "first": first,
        "start": first.isoformat(),
        "end": first.replace(day=days).isoformat(),
        "days": days,
    }


def _shift_month(label: str, delta: int) -> str:
    year, month = (int(p) for p in label.split("-"))
    idx = year * 12 + (month - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def _progress(m: dict[str, Any]) -> tuple[int, str]:
    """(days elapsed incl. today, 'past' | 'current' | 'future') for a month dict."""
    today = _today()
    if m["first"] > today:
        return 0, "future"
    if m["label"] == today.strftime("%Y-%m"):
        return today.day, "current"
    return m["days"], "past"


def _totals(conn: sqlite3.Connection, start: str, end: str) -> tuple[int, int]:
    """(credits_cents, expenses_cents) between two dates, inclusive."""
    got = {
        r["kind"]: r["t"]
        for r in conn.execute(
            "SELECT kind, SUM(amount_cents) AS t FROM expenses WHERE date >= ? AND date <= ? GROUP BY kind",
            (start, end),
        )
    }
    return got.get("credit", 0), got.get("expense", 0)


def _spent_by_category(conn: sqlite3.Connection, start: str, end: str) -> dict[str, int]:
    return {
        r["category"]: r["t"]
        for r in conn.execute(
            "SELECT category, SUM(amount_cents) AS t FROM expenses "
            "WHERE kind = 'expense' AND date >= ? AND date <= ? GROUP BY category ORDER BY t DESC",
            (start, end),
        )
    }


def _weekday_part_sql() -> str:
    """Return the backend-specific expression used by the monthly report."""
    if DATABASE_URL:
        return "CASE WHEN EXTRACT(DOW FROM date::date) IN (0, 6) THEN 'weekend' ELSE 'weekday' END"
    return "CASE WHEN strftime('%w', date) IN ('0','6') THEN 'weekend' ELSE 'weekday' END"


def _pct(part: float, whole: float) -> float | None:
    return round(part * 100 / whole, 1) if whole else None


# ---- [NEW] budget helpers --------------------------------------------------- #


def _effective_budgets(conn: sqlite3.Connection, label: str) -> dict[str, int]:
    """Default ('') budgets, overridden by any budget set specifically for this month."""
    limits: dict[str, int] = {}
    for r in conn.execute(
        "SELECT category, month, limit_cents FROM budgets WHERE month IN ('', ?) ORDER BY month", (label,)
    ):
        limits[r["category"]] = r["limit_cents"]  # '' sorts first, so the month override wins
    return limits


def _budget_status(conn: sqlite3.Connection, m: dict[str, Any]) -> dict[str, Any]:
    limits = _effective_budgets(conn, m["label"])
    spent = _spent_by_category(conn, m["start"], m["end"])
    total_spent = sum(spent.values())
    elapsed, phase = _progress(m)
    days_left = m["days"] - elapsed + 1 if phase == "current" else 0  # today still counts

    rows = []
    for cat in sorted(limits, key=lambda c: (c != "overall", c)):
        limit = limits[cat]
        s = total_spent if cat == "overall" else spent.get(cat, 0)
        projected = round(s * m["days"] / elapsed) if phase == "current" and elapsed else s
        status = "over" if s > limit else "at_risk" if projected > limit else "ok"
        rows.append({
            "category": cat,
            "limit": limit / 100,
            "spent": s / 100,
            "remaining": (limit - s) / 100,
            "percent_used": _pct(s, limit),
            "projected_month_end": projected / 100,
            "status": status,
            "can_spend_per_day": round((limit - s) / 100 / days_left, 2) if days_left and s < limit else None,
        })
    unbudgeted = [{"category": c, "spent": v / 100} for c, v in spent.items() if c not in limits]
    return {
        "month": m["label"],
        "phase": phase,
        "days_elapsed": elapsed,
        "days_in_month": m["days"],
        "projection_confidence": "low (early in the month)" if phase == "current" and elapsed < 7 else "normal",
        "budgets": rows,
        "unbudgeted_spending": unbudgeted,
    }


# ---- [NEW] investment helpers ----------------------------------------------- #

_TYPE_ORDER = {"buy": 0, "dividend": 1, "sell": 2}  # same-day ordering: buys first, sells last


def _tx_sort_key(t: dict[str, Any]) -> tuple[str, int, int]:
    return (t["date"], _TYPE_ORDER[t["type"]], t.get("id") or 10**12)


def _replay(name: str, txs: list[dict[str, Any]]) -> dict[str, Decimal]:
    """Replay an asset's transactions with the *average-cost* method.

    Cost basis includes buy fees; sale proceeds are net of fees. Money values are Decimal cents.
    Raises ValueError if any sale would exceed the units held at that point.
    """
    units = Decimal(0)
    cost = Decimal(0)
    realized = dividends = bought = sold = Decimal(0)
    for t in sorted(txs, key=_tx_sort_key):
        u = Decimal(t["units"])
        amt = Decimal(t["amount_cents"])
        if t["type"] == "buy":
            units += u
            cost += amt
            bought += amt
        elif t["type"] == "sell":
            if u > units:
                raise ValueError(
                    f"Cannot sell {u.normalize():f} units of {name} on {t['date']}: only "
                    f"{units.normalize():f} held at that point."
                )
            avg = cost / units
            removed = avg * u
            cost -= removed
            units -= u
            realized += amt - removed
            sold += amt
        else:
            dividends += amt
    if units == 0:
        cost = Decimal(0)
    return {"units": units, "cost": cost, "realized": realized, "dividends": dividends,
            "bought": bought, "sold": sold}


def _latest_price(conn: sqlite3.Connection, asset_id: int) -> tuple[Decimal, str, str] | None:
    """(price, date, source). Newest of: a recorded price, or the last trade price."""
    rec = conn.execute(
        "SELECT date, price FROM prices WHERE asset_id = ? ORDER BY date DESC LIMIT 1", (asset_id,)
    ).fetchone()
    trade = conn.execute(
        "SELECT date, price FROM investment_transactions WHERE asset_id = ? AND type IN ('buy','sell') "
        "ORDER BY date DESC, id DESC LIMIT 1", (asset_id,)
    ).fetchone()
    if rec and (not trade or rec["date"] >= trade["date"]):
        return Decimal(rec["price"]), rec["date"], "recorded"
    if trade:
        return Decimal(trade["price"]), trade["date"], "last_trade"
    return None


def _find_asset(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    key = (name or "").strip()
    if not key:
        return None
    return conn.execute(
        "SELECT * FROM assets WHERE LOWER(name) = LOWER(?) OR (symbol != '' AND LOWER(symbol) = LOWER(?))",
        (key, key),
    ).fetchone()


def _asset_txs(conn: sqlite3.Connection, asset_id: int) -> list[dict[str, Any]]:
    return [
        dict(r) for r in conn.execute(
            "SELECT * FROM investment_transactions WHERE asset_id = ? ORDER BY date, id", (asset_id,)
        )
    ]


def _round_cents(x: Decimal) -> int:
    return int(x.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _money(x: Decimal | int) -> float:
    return round(float(Decimal(x) / 100), 2)


def _positions(conn: sqlite3.Connection, asset_id: int | None = None) -> list[dict[str, Any]]:
    """Every asset with its replayed position and valuation (internal; amounts in cents)."""
    sql = "SELECT * FROM assets" + (" WHERE id = ?" if asset_id else "") + " ORDER BY LOWER(name)"
    out = []
    for a in conn.execute(sql, (asset_id,) if asset_id else ()).fetchall():
        txs = _asset_txs(conn, a["id"])
        st = _replay(a["name"], txs)
        pr = _latest_price(conn, a["id"])
        value = None
        if pr and st["units"] > 0:
            value = _round_cents(st["units"] * pr[0] * 100)
        out.append({"asset": a, "txs": txs, "state": st, "price": pr, "value_cents": value})
    return out


def _xirr(flows: list[tuple[date, float]]) -> float | None:
    """Annualised internal rate of return for dated cash flows (bisection). None if undefined."""
    flows = [(d, a) for d, a in flows if a != 0]
    if not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    d0 = min(d for d, _ in flows)
    if max(d for d, _ in flows) == d0:
        return None

    def npv(rate: float) -> float:
        return sum(a / (1 + rate) ** ((d - d0).days / 365) for d, a in flows)

    lo, hi = -0.9999, 100.0
    try:
        f_lo, f_hi = npv(lo), npv(hi)
        if f_lo * f_hi > 0:
            return None
        for _ in range(200):
            mid = (lo + hi) / 2
            f_mid = npv(mid)
            if f_lo * f_mid <= 0:
                hi = mid
            else:
                lo, f_lo = mid, f_mid
        return (lo + hi) / 2
    except (OverflowError, ZeroDivisionError):
        return None


def _flows_for(pos: dict[str, Any]) -> list[tuple[date, float]]:
    """Dated cash flows from the investor's point of view, plus today's value as a final inflow."""
    flows: list[tuple[date, float]] = []
    for t in pos["txs"]:
        d = datetime.strptime(t["date"], "%Y-%m-%d").date()
        sign = -1 if t["type"] == "buy" else 1
        flows.append((d, sign * t["amount_cents"] / 100))
    if pos["value_cents"]:
        last = max((d for d, _ in flows), default=_today())
        flows.append((max(_today(), last), pos["value_cents"] / 100))
    return flows


def _return_stats(flows: list[tuple[date, float]], bought: Decimal, sold: Decimal, dividends: Decimal,
                  value: int) -> dict[str, Any]:
    rate = _xirr(flows)
    days = (max(d for d, _ in flows) - min(d for d, _ in flows)).days if flows else 0
    gain = Decimal(value) + sold + dividends - bought
    return {
        "total_invested": _money(bought),
        "current_value": _money(value),
        "total_gain": _money(gain),
        "absolute_return_percent": _pct(float(gain), float(bought)),
        "xirr_percent": round(rate * 100, 2) if rate is not None else None,
        "holding_days": days,
        "note": ("Annualised rate over less than a year can look extreme; read it with the absolute return."
                 if days < 365 else None),
    }


# --------------------------------------------------------------------------- #
# Core tools — [UNCHANGED] from v1 except where noted
# --------------------------------------------------------------------------- #


@mcp.tool
def add_expense(
    amount: float,
    category: str,
    description: str = "",
    payment_method: str = "",
    date: str | None = None,
) -> dict[str, Any]:
    """Record money you SPENT. (Do NOT use this for buying investments; use add_investment_transaction.)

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

    Credits increase your net balance and are tracked alongside expenses. Tip: log your starting
    cash balance once as a credit with category "opening balance" so net_worth is accurate.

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

    For a full month with budgets and comparisons, prefer monthly_report.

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
# [NEW] Budgets
# --------------------------------------------------------------------------- #


@mcp.tool
def set_budget(category: str, monthly_limit: float, month: str | None = None) -> dict[str, Any]:
    """Create or update a monthly spending limit for a category.

    Use category "overall" for a cap on total spending. Without `month` the limit applies to every
    month; with `month` (YYYY-MM) it overrides the default for that month only (e.g. a holiday month).

    Args:
        category: A category such as food, or "overall".
        monthly_limit: Positive amount, max 2 decimals.
        month: Optional YYYY-MM for a one-month override.
    """
    try:
        cat = _clean_category(category)
        cents = _to_cents(monthly_limit)
        label = _month(month)["label"] if month else ""
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        conn.execute(
            "INSERT INTO budgets (category, month, limit_cents) VALUES (?, ?, ?) "
            "ON CONFLICT(category, month) DO UPDATE SET limit_cents = excluded.limit_cents",
            (cat, label, cents),
        )
    return {"ok": True, "message": "Budget saved.",
            "budget": {"category": cat, "month": label or "every month", "limit": cents / 100}}


@mcp.tool
def list_budgets() -> dict[str, Any]:
    """List every budget: defaults ("every month") and any single-month overrides."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT category, month, limit_cents FROM budgets ORDER BY month != '', month, category"
        ).fetchall()
    return {"ok": True, "count": len(rows), "budgets": [
        {"category": r["category"], "month": r["month"] or "every month", "limit": r["limit_cents"] / 100}
        for r in rows]}


@mcp.tool
def delete_budget(category: str, month: str | None = None) -> dict[str, Any]:
    """Remove a budget. Pass `month` to remove only that month's override; omit it for the default.

    Args:
        category: The budget's category (or "overall").
        month: Optional YYYY-MM of the override to remove.
    """
    try:
        cat = _clean_category(category)
        label = _month(month)["label"] if month else ""
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        cur = conn.execute("DELETE FROM budgets WHERE category = ? AND month = ?", (cat, label))
    if cur.rowcount == 0:
        return _error(f"No {'override for ' + label if label else 'default'} budget found for '{cat}'.")
    return {"ok": True, "message": f"Budget for '{cat}' removed."}


@mcp.tool
def budget_status(month: str | None = None) -> dict[str, Any]:
    """How you are doing against your budgets for a month (default: this month).

    For each budget: limit, spent, remaining, % used, a projected month-end total (current month only,
    based on your daily pace), a status of ok / at_risk (projected to exceed) / over, and how much
    you can spend per day for the rest of the month. Also lists spending in categories with no budget.

    Args:
        month: Optional YYYY-MM.
    """
    try:
        m = _month(month)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        result = _budget_status(conn, m)
    if not result["budgets"]:
        result["hint"] = "No budgets set yet. Use set_budget (e.g. category 'food', or 'overall')."
    return {"ok": True, **result}


# --------------------------------------------------------------------------- #
# [NEW] Monthly analysis
# --------------------------------------------------------------------------- #


@mcp.tool
def monthly_report(month: str | None = None) -> dict[str, Any]:
    """One-call monthly review: income, spending, net, savings rate, categories, biggest expenses,
    weekday vs weekend, change vs the previous month, budget health and money invested.

    Args:
        month: Optional YYYY-MM (default: this month).
    """
    try:
        m = _month(month)
        prev = _month(_shift_month(m["label"], -1))
    except ValueError as exc:
        return _error(str(exc))
    elapsed, phase = _progress(m)

    with get_db() as conn:
        income, spend = _totals(conn, m["start"], m["end"])
        _, prev_spend = _totals(conn, prev["start"], prev["end"])
        by_cat = _spent_by_category(conn, m["start"], m["end"])
        n = conn.execute(
            "SELECT COUNT(*) FROM expenses WHERE date >= ? AND date <= ?", (m["start"], m["end"])
        ).fetchone()[0]
        top = conn.execute(
            "SELECT * FROM expenses WHERE kind = 'expense' AND date >= ? AND date <= ? "
            "ORDER BY amount_cents DESC, id DESC LIMIT 5", (m["start"], m["end"])
        ).fetchall()
        parts = {
            r["part"]: (r["t"], r["n"])
            for r in conn.execute(
                f"SELECT {_weekday_part_sql()} AS part, "
                "SUM(amount_cents) AS t, COUNT(*) AS n FROM expenses "
                "WHERE kind = 'expense' AND date >= ? AND date <= ? GROUP BY part", (m["start"], m["end"])
            )
        }
        invested = conn.execute(
            "SELECT COALESCE(SUM(CASE type WHEN 'buy' THEN amount_cents WHEN 'sell' THEN -amount_cents ELSE 0 END), 0) "
            "FROM investment_transactions WHERE date >= ? AND date <= ?", (m["start"], m["end"])
        ).fetchone()[0]
        budget = _budget_status(conn, m)

    net = income - spend
    over = [b["category"] for b in budget["budgets"] if b["status"] == "over"]
    at_risk = [b["category"] for b in budget["budgets"] if b["status"] == "at_risk"]
    return {
        "ok": True,
        "month": m["label"],
        "phase": phase,
        "transaction_count": n,
        "income": income / 100,
        "spending": spend / 100,
        "net": net / 100,
        "savings_rate_percent": _pct(net, income) if income else None,
        "invested_this_month": invested / 100,
        "avg_spend_per_day": round(spend / 100 / elapsed, 2) if elapsed else 0.0,
        "vs_previous_month": {
            "month": prev["label"],
            "spending": prev_spend / 100,
            "change": (spend - prev_spend) / 100,
            "change_percent": _pct(spend - prev_spend, prev_spend),
            "note": "Current month is still in progress; compare with care." if phase == "current" else None,
        },
        "top_categories": [
            {"category": c, "total": v / 100, "percent_of_spending": _pct(v, spend)}
            for c, v in list(by_cat.items())[:5]
        ],
        "biggest_expenses": [_row(r) for r in top],
        "weekday_vs_weekend": {
            p: {"total": parts.get(p, (0, 0))[0] / 100, "count": parts.get(p, (0, 0))[1],
                "percent_of_spending": _pct(parts.get(p, (0, 0))[0], spend)}
            for p in ("weekday", "weekend")
        },
        "budget": {"has_budgets": bool(budget["budgets"]), "over": over, "at_risk": at_risk,
                   "details": budget["budgets"]},
    }


@mcp.tool
def compare_months(month: str | None = None, compare_to: str | None = None) -> dict[str, Any]:
    """Compare spending by category between two months, biggest changes first.

    Args:
        month: The month to analyse, YYYY-MM (default: this month).
        compare_to: The baseline month, YYYY-MM (default: the month before `month`).
    """
    try:
        a = _month(month)
        b = _month(compare_to or _shift_month(a["label"], -1))
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        sa = _spent_by_category(conn, a["start"], a["end"])
        sb = _spent_by_category(conn, b["start"], b["end"])
    rows = []
    for cat in set(sa) | set(sb):
        va, vb = sa.get(cat, 0), sb.get(cat, 0)
        rows.append({"category": cat, a["label"]: va / 100, b["label"]: vb / 100,
                     "change": (va - vb) / 100, "change_percent": _pct(va - vb, vb)})
    rows.sort(key=lambda r: abs(r["change"]), reverse=True)
    ta, tb = sum(sa.values()), sum(sb.values())
    return {
        "ok": True,
        "month": a["label"],
        "compared_to": b["label"],
        "total": {a["label"]: ta / 100, b["label"]: tb / 100, "change": (ta - tb) / 100,
                  "change_percent": _pct(ta - tb, tb)},
        "categories": rows,
        "biggest_increase": next((r for r in rows if r["change"] > 0), None),
        "biggest_decrease": next((r for r in reversed(rows) if r["change"] < 0), None),
        "note": "The current month is partial." if _progress(a)[1] == "current" else None,
    }


@mcp.tool
def spending_trends(months: int = 6) -> dict[str, Any]:
    """Month-by-month totals for the last N months plus a per-category series for the top categories.

    Useful for spotting lifestyle creep or seasonal patterns.

    Args:
        months: How many months to look back, including this one (1-24, default 6).
    """
    if not 1 <= months <= 24:
        return _error("months must be between 1 and 24.")
    this = _today().strftime("%Y-%m")
    labels = [_shift_month(this, -i) for i in range(months - 1, -1, -1)]
    start, end = _month(labels[0])["start"], _month(this)["end"]
    with get_db() as conn:
        rows = conn.execute(
            "SELECT substr(date, 1, 7) AS ym, kind, category, SUM(amount_cents) AS t FROM expenses "
            "WHERE date >= ? AND date <= ? GROUP BY ym, kind, category", (start, end)
        ).fetchall()
    exp = {l: 0 for l in labels}
    inc = {l: 0 for l in labels}
    cat: dict[str, dict[str, int]] = {}
    for r in rows:
        if r["kind"] == "expense":
            exp[r["ym"]] += r["t"]
            cat.setdefault(r["category"], {l: 0 for l in labels})[r["ym"]] = r["t"]
        else:
            inc[r["ym"]] += r["t"]
    top = sorted(cat, key=lambda c: sum(cat[c].values()), reverse=True)[:6]
    full = labels[:-1] or labels  # exclude the partial current month from the average when possible
    avg = sum(exp[l] for l in full) / len(full)
    return {
        "ok": True,
        "months": [{"month": l, "expenses": exp[l] / 100, "credits": inc[l] / 100,
                    "net": (inc[l] - exp[l]) / 100, "partial": l == this} for l in labels],
        "category_series": {c: [cat[c][l] / 100 for l in labels] for c in top},
        "series_months": labels,
        "average_monthly_spending": round(avg / 100, 2),
        "average_excludes_current_month": len(labels) > 1,
        "highest_spending_month": max(labels[:-1] or labels, key=lambda l: exp[l]),
    }


@mcp.tool
def find_unusual_spending(
    month: str | None = None, sensitivity: float = 2.0, min_history: int = 4
) -> dict[str, Any]:
    """Flag expenses far above what you normally spend in that category.

    An expense is flagged when it exceeds the category's past average by `sensitivity` standard
    deviations (or by 50% if past amounts were all identical). Only categories with at least
    `min_history` earlier expenses are checked, and only history *before* the month is used.

    Args:
        month: Optional YYYY-MM (default: this month).
        sensitivity: Standard deviations above average to flag (0.5-10, default 2.0). Lower = more flags.
        min_history: Minimum earlier expenses needed in a category (2-100, default 4).
    """
    if not 0.5 <= sensitivity <= 10:
        return _error("sensitivity must be between 0.5 and 10.")
    if not 2 <= min_history <= 100:
        return _error("min_history must be between 2 and 100.")
    try:
        m = _month(month)
    except ValueError as exc:
        return _error(str(exc))
    flagged, skipped = [], []
    with get_db() as conn:
        current = conn.execute(
            "SELECT * FROM expenses WHERE kind = 'expense' AND date >= ? AND date <= ? ORDER BY amount_cents DESC",
            (m["start"], m["end"]),
        ).fetchall()
        stats: dict[str, tuple[float, float] | None] = {}
        for r in current:
            c = r["category"]
            if c not in stats:
                hist = [x[0] for x in conn.execute(
                    "SELECT amount_cents FROM expenses WHERE kind = 'expense' AND category = ? AND date < ?",
                    (c, m["start"]))]
                if len(hist) < min_history:
                    stats[c] = None
                    skipped.append(c)
                else:
                    stats[c] = (statistics.fmean(hist), statistics.pstdev(hist))
            s = stats[c]
            if s is None:
                continue
            mean, sd = s
            limit = mean + sensitivity * sd if sd > 0 else mean * 1.5
            if r["amount_cents"] > limit:
                flagged.append({**_row(r), "typical_amount": round(mean / 100, 2),
                                "times_typical": round(r["amount_cents"] / mean, 1)})
    return {"ok": True, "month": m["label"], "flagged_count": len(flagged), "flagged": flagged,
            "categories_skipped_for_short_history": skipped}


# --------------------------------------------------------------------------- #
# [NEW] Recurring transactions (rent, subscriptions, salary, SIP-style bills)
# --------------------------------------------------------------------------- #


@mcp.tool
def add_recurring(
    amount: float,
    category: str,
    day_of_month: int,
    kind: Kind = "expense",
    description: str = "",
    payment_method: str = "",
    start_month: str | None = None,
    end_month: str | None = None,
) -> dict[str, Any]:
    """Define a rule that repeats every month (e.g. rent on the 1st, salary on the 28th).

    The rule creates nothing by itself: call apply_recurring to book the transactions for a month.
    Days past the end of a short month (e.g. 31 in April) fall on the last day of that month.

    Args:
        amount: Positive amount, max 2 decimals.
        category: Category of the transaction.
        day_of_month: 1-31.
        kind: "expense" (default) or "credit" (e.g. salary).
        description: Optional note.
        payment_method: Optional.
        start_month: First month YYYY-MM (default: this month).
        end_month: Last month YYYY-MM (default: no end).
    """
    if not 1 <= day_of_month <= 31:
        return _error("day_of_month must be between 1 and 31.")
    try:
        cents = _to_cents(amount)
        cat = _clean_category(category)
        start = _month(start_month)["label"]
        end = _month(end_month)["label"] if end_month else None
    except ValueError as exc:
        return _error(str(exc))
    if end and end < start:
        return _error("end_month must not be before start_month.")
    with get_db() as conn:
        cur = conn.execute(
            _insert_sql(
                "INSERT INTO recurring (kind, amount_cents, category, description, payment_method, "
                "day_of_month, start_month, end_month) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (kind, cents, cat, description.strip(), payment_method.strip().lower(), day_of_month, start, end),
        )
    return {"ok": True, "message": "Recurring rule saved. Run apply_recurring to book it.",
            "rule": {"id": cur.lastrowid, "kind": kind, "amount": cents / 100, "category": cat,
                     "day_of_month": day_of_month, "start_month": start, "end_month": end}}


@mcp.tool
def list_recurring() -> dict[str, Any]:
    """List all recurring rules."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM recurring ORDER BY day_of_month, id").fetchall()
    return {"ok": True, "count": len(rows), "rules": [
        {"id": r["id"], "kind": r["kind"], "amount": r["amount_cents"] / 100, "category": r["category"],
         "description": r["description"], "day_of_month": r["day_of_month"],
         "start_month": r["start_month"], "end_month": r["end_month"]} for r in rows]}


@mcp.tool
def delete_recurring(id: int) -> dict[str, Any]:
    """Delete a recurring rule by ID. Transactions it already created are kept.

    Args:
        id: The rule ID (see list_recurring).
    """
    with get_db() as conn:
        cur = conn.execute("DELETE FROM recurring WHERE id = ?", (id,))
    if cur.rowcount == 0:
        return _error(f"No recurring rule found with id {id}.")
    return {"ok": True, "message": f"Recurring rule {id} deleted."}


@mcp.tool
def apply_recurring(month: str | None = None) -> dict[str, Any]:
    """Book this month's recurring transactions. Safe to run repeatedly: nothing is added twice.

    Only rules whose day has already arrived are booked; later ones are reported as not yet due.
    Future months are rejected.

    Args:
        month: Optional YYYY-MM (default: this month).
    """
    try:
        m = _month(month)
    except ValueError as exc:
        return _error(str(exc))
    if m["first"] > _today():
        return _error("Cannot apply recurring transactions for a future month.")
    created, already, not_due = [], 0, []
    with get_db() as conn:
        rules = conn.execute(
            "SELECT * FROM recurring WHERE start_month <= ? AND (end_month IS NULL OR end_month >= ?) ORDER BY id",
            (m["label"], m["label"]),
        ).fetchall()
        for r in rules:
            day = min(r["day_of_month"], m["days"])
            when = f"{m['label']}-{day:02d}"
            if when > _today().isoformat():
                not_due.append({"rule_id": r["id"], "category": r["category"], "due": when})
                continue
            exists = conn.execute(
                "SELECT 1 FROM expenses WHERE recurring_id = ? AND date >= ? AND date <= ?",
                (r["id"], m["start"], m["end"]),
            ).fetchone()
            if exists:
                already += 1
                continue
            cur = conn.execute(
                _insert_sql(
                    "INSERT INTO expenses (kind, amount_cents, category, description, payment_method, date, recurring_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)"
                ),
                (r["kind"], r["amount_cents"], r["category"], r["description"], r["payment_method"], when, r["id"]),
            )
            created.append(_row(_fetch(conn, cur.lastrowid)))
    return {"ok": True, "month": m["label"], "created_count": len(created), "created": created,
            "already_applied": already, "not_yet_due": not_due}


# --------------------------------------------------------------------------- #
# [NEW] Investments  (average-cost method; buys are NOT expenses)
# --------------------------------------------------------------------------- #


@mcp.tool
def add_investment_transaction(
    asset: str,
    side: Literal["buy", "sell"],
    units: float,
    price: float,
    fees: float = 0,
    date: str | None = None,
    asset_type: AssetType = "stock",
    symbol: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Log buying or selling an investment (stock, ETF, mutual fund/SIP instalment, crypto, gold, ...).

    The asset is created automatically on its first buy. Investments are tracked separately from
    expenses, so they never distort your spending or net balance. Sales are checked against units held.

    Args:
        asset: Name of the asset, e.g. "Nifty 50 Index Fund" or "AAPL".
        side: "buy" or "sell".
        units: Quantity (up to 8 decimals).
        price: Price per unit (up to 6 decimals).
        fees: Brokerage/charges, added to the cost on a buy and deducted from proceeds on a sell.
        date: Optional YYYY-MM-DD; defaults to today.
        asset_type: stock, etf, mutual_fund, crypto, bond, fd, gold, real_estate or other (used on first buy).
        symbol: Optional ticker/code (used on first buy).
        note: Optional, e.g. "monthly SIP".
    """
    try:
        u = _to_decimal(units, "units", 8)
        p = _to_decimal(price, "price", 6)
        fee = _fees_to_cents(fees)
        day = _parse_date(date, default_today=True)
        gross = _round_cents(u * p * 100)
        if gross <= 0:
            return _error("units x price is too small to record (rounds to zero).")
        amount = gross + fee if side == "buy" else gross - fee
        if amount < 0:
            return _error("Fees exceed the sale proceeds.")
    except ValueError as exc:
        return _error(str(exc))

    with get_db() as conn:
        row = _find_asset(conn, asset)
        if row is None and side == "sell":
            return _error(f"No asset named '{asset}'. Check the name (list_holdings) or record a buy first.")
        existing = _asset_txs(conn, row["id"]) if row else []
        candidate = {"id": None, "type": side, "units": str(u), "price": str(p), "amount_cents": amount, "date": day}
        try:
            _replay(row["name"] if row else asset, existing + [candidate])
        except ValueError as exc:
            return _error(str(exc))
        if row is None:
            name = asset.strip()
            if not name:
                return _error("Asset name cannot be empty.")
            cur = conn.execute(
                _insert_sql("INSERT INTO assets (name, symbol, asset_type) VALUES (?, ?, ?)"),
                (name, symbol.strip().upper(), asset_type),
            )
            asset_id = cur.lastrowid
        else:
            asset_id = row["id"]
        cur = conn.execute(
            _insert_sql(
                "INSERT INTO investment_transactions (asset_id, type, units, price, fees_cents, amount_cents, date, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (asset_id, side, str(u), str(p), fee, amount, day, note.strip()),
        )
        pos = _positions(conn, asset_id)[0]
    st = pos["state"]
    return {
        "ok": True,
        "message": f"{side.capitalize()} recorded.",
        "transaction": {"id": cur.lastrowid, "asset": pos["asset"]["name"], "side": side, "units": float(u),
                        "price": float(p), "fees": fee / 100, "cash_amount": amount / 100, "date": day},
        "position_after": {
            "units": float(st["units"]),
            "average_cost_per_unit": round(float(st["cost"] / st["units"] / 100), 4) if st["units"] else None,
            "cost_basis": _money(st["cost"]),
            "realized_gain_to_date": _money(st["realized"]),
        },
    }


@mcp.tool
def record_dividend(asset: str, amount: float, date: str | None = None, note: str = "") -> dict[str, Any]:
    """Log a dividend, interest payout or distribution received from an asset you hold.

    Args:
        asset: Existing asset name or symbol.
        amount: Cash received, max 2 decimals.
        date: Optional YYYY-MM-DD; defaults to today.
        note: Optional.
    """
    try:
        cents = _to_cents(amount)
        day = _parse_date(date, default_today=True)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        row = _find_asset(conn, asset)
        if row is None:
            return _error(f"No asset named '{asset}'.")
        cur = conn.execute(
            _insert_sql(
                "INSERT INTO investment_transactions (asset_id, type, units, price, fees_cents, amount_cents, date, note) "
                "VALUES (?, 'dividend', '0', '0', 0, ?, ?, ?)"
            ),
            (row["id"], cents, day, note.strip()),
        )
    return {"ok": True, "message": "Dividend recorded.",
            "transaction": {"id": cur.lastrowid, "asset": row["name"], "amount": cents / 100, "date": day}}


@mcp.tool
def record_price(asset: str, price: float, date: str | None = None) -> dict[str, Any]:
    """Record the current market price (or NAV) of an asset so valuations are up to date.

    Without a recorded price, the asset is valued at its last buy/sell price (and flagged as such).

    Args:
        asset: Existing asset name or symbol.
        price: Price per unit (up to 6 decimals).
        date: Optional YYYY-MM-DD; defaults to today. Re-recording the same date overwrites it.
    """
    try:
        p = _to_decimal(price, "price", 6)
        day = _parse_date(date, default_today=True)
    except ValueError as exc:
        return _error(str(exc))
    with get_db() as conn:
        row = _find_asset(conn, asset)
        if row is None:
            return _error(f"No asset named '{asset}'.")
        conn.execute(
            "INSERT INTO prices (asset_id, date, price) VALUES (?, ?, ?) "
            "ON CONFLICT(asset_id, date) DO UPDATE SET price = excluded.price", (row["id"], day, str(p)),
        )
    return {"ok": True, "message": "Price recorded.", "asset": row["name"], "price": float(p), "date": day}


@mcp.tool
def list_investment_transactions(asset: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """List investment buys, sells and dividends (newest first).

    Args:
        asset: Optional asset name or symbol to filter by.
        limit: 1-500 (default 50).
        offset: Rows to skip.
    """
    if not 1 <= limit <= 500:
        return _error("limit must be between 1 and 500.")
    if offset < 0:
        return _error("offset must be 0 or greater.")
    with get_db() as conn:
        where, params = "", []
        if asset:
            row = _find_asset(conn, asset)
            if row is None:
                return _error(f"No asset named '{asset}'.")
            where, params = " WHERE t.asset_id = ?", [row["id"]]
        total = conn.execute(f"SELECT COUNT(*) FROM investment_transactions t{where}", params).fetchone()[0]
        rows = conn.execute(
            "SELECT t.*, a.name AS asset_name FROM investment_transactions t JOIN assets a ON a.id = t.asset_id"
            f"{where} ORDER BY t.date DESC, t.id DESC LIMIT ? OFFSET ?", [*params, limit, offset],
        ).fetchall()
    return {"ok": True, "count": len(rows), "total_matching": total, "has_more": offset + len(rows) < total,
            "transactions": [{"id": r["id"], "asset": r["asset_name"], "type": r["type"],
                              "units": float(r["units"]), "price": float(r["price"]),
                              "fees": r["fees_cents"] / 100, "cash_amount": r["amount_cents"] / 100,
                              "date": r["date"], "note": r["note"]} for r in rows]}


@mcp.tool
def delete_investment_transaction(id: int) -> dict[str, Any]:
    """Delete an investment transaction by ID (use this to correct a mistake, then re-add it).

    Refused if it would leave a later sale without enough units.

    Args:
        id: The transaction ID (see list_investment_transactions).
    """
    with get_db() as conn:
        t = conn.execute("SELECT * FROM investment_transactions WHERE id = ?", (id,)).fetchone()
        if t is None:
            return _error(f"No investment transaction found with id {id}.")
        a = conn.execute("SELECT name FROM assets WHERE id = ?", (t["asset_id"],)).fetchone()
        rest = [x for x in _asset_txs(conn, t["asset_id"]) if x["id"] != id]
        try:
            _replay(a["name"], rest)
        except ValueError as exc:
            return _error(f"Cannot delete: it would make a later sale impossible. {exc}")
        conn.execute("DELETE FROM investment_transactions WHERE id = ?", (id,))
    return {"ok": True, "message": f"Investment transaction {id} deleted.",
            "deleted": {"asset": a["name"], "type": t["type"], "units": float(t["units"]),
                        "amount": t["amount_cents"] / 100, "date": t["date"]}}


@mcp.tool
def list_holdings(include_closed: bool = False) -> dict[str, Any]:
    """Current holdings: units, average cost, latest price, value and gain/loss per asset.

    Each holding says where its price came from ("recorded" or "last_trade") and whether it is stale
    (older than 30 days); use record_price to refresh.

    Args:
        include_closed: Also show assets you have fully sold (default False).
    """
    with get_db() as conn:
        positions = _positions(conn)
    holdings = []
    for p in positions:
        st, a = p["state"], p["asset"]
        if st["units"] == 0 and not include_closed:
            continue
        price = p["price"]
        value = p["value_cents"]
        stale = None
        if price:
            stale = (_today() - datetime.strptime(price[1], "%Y-%m-%d").date()).days > 30
        unreal = Decimal(value) - st["cost"] if value is not None else None
        holdings.append({
            "asset": a["name"], "symbol": a["symbol"], "type": a["asset_type"],
            "units": float(st["units"]),
            "average_cost_per_unit": round(float(st["cost"] / st["units"] / 100), 4) if st["units"] else None,
            "cost_basis": _money(st["cost"]),
            "latest_price": float(price[0]) if price else None,
            "price_date": price[1] if price else None,
            "price_source": price[2] if price else None,
            "price_is_stale": stale,
            "current_value": _money(value) if value is not None else None,
            "unrealized_gain": _money(unreal) if unreal is not None else None,
            "unrealized_return_percent": _pct(float(unreal), float(st["cost"])) if unreal is not None and st["cost"] else None,
            "realized_gain": _money(st["realized"]),
            "dividends_received": _money(st["dividends"]),
        })
    return {"ok": True, "count": len(holdings), "holdings": holdings}


@mcp.tool
def portfolio_summary() -> dict[str, Any]:
    """Whole-portfolio totals: amount invested, current value, unrealized/realized gains, dividends,
    overall return %, allocation by asset type, and best/worst performers."""
    with get_db() as conn:
        positions = _positions(conn)
    cost = value = realized = dividends = Decimal(0)
    by_type: dict[str, Decimal] = {}
    perf, stale = [], []
    for p in positions:
        st = p["state"]
        realized += st["realized"]
        dividends += st["dividends"]
        if st["units"] == 0:
            continue
        cost += st["cost"]
        v = p["value_cents"] if p["value_cents"] is not None else st["cost"]
        value += Decimal(v)
        by_type[p["asset"]["asset_type"]] = by_type.get(p["asset"]["asset_type"], Decimal(0)) + Decimal(v)
        if p["price"] and (_today() - datetime.strptime(p["price"][1], "%Y-%m-%d").date()).days > 30:
            stale.append(p["asset"]["name"])
        if st["cost"]:
            perf.append((p["asset"]["name"], float((Decimal(v) - st["cost"]) * 100 / st["cost"])))
    unreal = value - cost
    perf.sort(key=lambda x: x[1])
    return {
        "ok": True,
        "open_positions": sum(1 for p in positions if p["state"]["units"] > 0),
        "cost_basis": _money(cost),
        "current_value": _money(value),
        "unrealized_gain": _money(unreal),
        "unrealized_return_percent": _pct(float(unreal), float(cost)) if cost else None,
        "realized_gain": _money(realized),
        "dividends_received": _money(dividends),
        "total_gain_incl_realized_and_dividends": _money(unreal + realized + dividends),
        "allocation": [{"type": t, "value": _money(v), "percent": _pct(float(v), float(value))}
                       for t, v in sorted(by_type.items(), key=lambda kv: kv[1], reverse=True)],
        "best_performer": {"asset": perf[-1][0], "return_percent": round(perf[-1][1], 1)} if perf else None,
        "worst_performer": {"asset": perf[0][0], "return_percent": round(perf[0][1], 1)} if perf else None,
        "assets_with_stale_prices": stale,
        "note": "Assets without a recorded price are valued at their last trade price.",
    }


@mcp.tool
def investment_returns(asset: str | None = None) -> dict[str, Any]:
    """Return on investment, including XIRR (the annualised return that accounts for the dates of every
    buy, sell and dividend, which is the right measure for SIPs and staggered purchases).

    Args:
        asset: Optional asset name or symbol; omit for the whole portfolio.
    """
    with get_db() as conn:
        if asset:
            row = _find_asset(conn, asset)
            if row is None:
                return _error(f"No asset named '{asset}'.")
            positions = _positions(conn, row["id"])
        else:
            positions = _positions(conn)
    if not positions:
        return _error("No investments recorded yet.")
    per_asset, all_flows = [], []
    totals = {"bought": Decimal(0), "sold": Decimal(0), "div": Decimal(0), "value": 0}
    for p in positions:
        st, flows = p["state"], _flows_for(p)
        if not flows:
            continue
        all_flows += flows
        totals["bought"] += st["bought"]; totals["sold"] += st["sold"]; totals["div"] += st["dividends"]
        totals["value"] += p["value_cents"] or 0
        per_asset.append({"asset": p["asset"]["name"],
                          **_return_stats(flows, st["bought"], st["sold"], st["dividends"], p["value_cents"] or 0)})
    overall = _return_stats(all_flows, totals["bought"], totals["sold"], totals["div"], totals["value"]) if all_flows else None
    return {"ok": True, "overall": overall, "by_asset": per_asset if not asset else per_asset[:1]}


@mcp.tool
def net_worth() -> dict[str, Any]:
    """Estimated net worth = cash balance + current portfolio value.

    Cash balance = all credits - all expenses - money put into investments + money taken out of them
    (sales and dividends). It assumes you log investment purchases ONLY as investments (never as
    expenses) and that you logged an opening balance as a credit (category "opening balance").
    """
    with get_db() as conn:
        credits, expenses = _totals(conn, "0000-01-01", "9999-12-31")
        flow = conn.execute(
            "SELECT COALESCE(SUM(CASE type WHEN 'buy' THEN -amount_cents ELSE amount_cents END), 0) "
            "FROM investment_transactions"
        ).fetchone()[0]
        positions = _positions(conn)
    portfolio = sum(
        (p["value_cents"] if p["value_cents"] is not None else int(p["state"]["cost"]))
        for p in positions if p["state"]["units"] > 0
    )
    cash = credits - expenses + flow
    return {"ok": True, "cash_balance": cash / 100, "portfolio_value": portfolio / 100,
            "net_worth": (cash + portfolio) / 100,
            "assumptions": "Cash is estimated from your logged credits, expenses and investment flows; "
                           "log an opening balance credit if you have not."}


# --------------------------------------------------------------------------- #
# [NEW] Data export & backup
# --------------------------------------------------------------------------- #


@mcp.tool
def export_csv(
    dataset: Literal["transactions", "investments"] = "transactions",
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Export data as CSV text (returned in the response, capped at 5,000 rows).

    Args:
        dataset: "transactions" (expenses and credits) or "investments".
        start_date: Optional inclusive lower bound, YYYY-MM-DD.
        end_date: Optional inclusive upper bound, YYYY-MM-DD.
    """
    try:
        start, end = _parse_date(start_date), _parse_date(end_date)
    except ValueError as exc:
        return _error(str(exc))
    if start and end and start > end:
        return _error("start_date must not be after end_date.")
    clauses, params = [], []
    if start:
        clauses.append("{p}date >= ?"); params.append(start)
    if end:
        clauses.append("{p}date <= ?"); params.append(end)
    cap = 5000
    buf = io.StringIO()
    w = csv.writer(buf)
    with get_db() as conn:
        if dataset == "transactions":
            where = (" WHERE " + " AND ".join(c.format(p="") for c in clauses)) if clauses else ""
            rows = conn.execute(f"SELECT * FROM expenses{where} ORDER BY date, id LIMIT ?", [*params, cap + 1]).fetchall()
            w.writerow(["id", "date", "kind", "category", "amount", "description", "payment_method", "recurring_id"])
            for r in rows[:cap]:
                w.writerow([r["id"], r["date"], r["kind"], r["category"], f"{r['amount_cents'] / 100:.2f}",
                            r["description"], r["payment_method"], r["recurring_id"] or ""])
        else:
            where = (" WHERE " + " AND ".join(c.format(p="t.") for c in clauses)) if clauses else ""
            rows = conn.execute(
                "SELECT t.*, a.name AS asset_name, a.symbol, a.asset_type FROM investment_transactions t "
                f"JOIN assets a ON a.id = t.asset_id{where} ORDER BY t.date, t.id LIMIT ?", [*params, cap + 1],
            ).fetchall()
            w.writerow(["id", "date", "asset", "symbol", "asset_type", "type", "units", "price", "fees", "cash_amount", "note"])
            for r in rows[:cap]:
                w.writerow([r["id"], r["date"], r["asset_name"], r["symbol"], r["asset_type"], r["type"], r["units"],
                            r["price"], f"{r['fees_cents'] / 100:.2f}", f"{r['amount_cents'] / 100:.2f}", r["note"]])
    return {"ok": True, "dataset": dataset, "rows": min(len(rows), cap), "truncated": len(rows) > cap,
            "filename": f"{dataset}-{_today().isoformat()}.csv", "csv": buf.getvalue()}


@mcp.tool
def backup_database() -> dict[str, Any]:
    """Make a consistent snapshot of the database in a `backups/` folder next to it (keeps the newest 10).

    Note: SQLite snapshots are local files. When DATABASE_URL is configured, PostgreSQL backups
    belong to the database provider; use export_csv for a portable application-level copy.
    """
    if DATABASE_URL:
        return _error(
            "backup_database is a SQLite file snapshot and is not used for PostgreSQL. "
            "Use export_csv for a portable copy and enable backups in your PostgreSQL provider."
        )
    try:
        active_path = _active_db_path()
        folder = active_path.parent / "backups"
        target = folder / f"expenses-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
        folder.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(active_path)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        for old in sorted(folder.glob("expenses-*.db"))[:-10]:
            old.unlink(missing_ok=True)
    except (OSError, sqlite3.Error) as exc:
        return _error(f"Backup failed: {exc}")
    return {"ok": True, "message": "Backup created.", "path": str(target), "size_bytes": target.stat().st_size}


# --------------------------------------------------------------------------- #
# Resources & prompts
# --------------------------------------------------------------------------- #


@mcp.resource("expense://categories")  # [UNCHANGED]
def categories() -> dict[str, list[str]]:
    """Suggested categories, plus any custom ones already used in your data."""
    with get_db() as conn:
        used = [r[0] for r in conn.execute("SELECT DISTINCT category FROM expenses ORDER BY category")]
    return {
        "expense_suggestions": DEFAULT_CATEGORIES,
        "credit_suggestions": CREDIT_CATEGORIES,
        "already_used": used,
    }


@mcp.prompt  # [CHANGED] now uses the new analysis tools
def monthly_review(month: str = "") -> str:
    """Kick off a full review of a month (month = YYYY-MM, default: this month)."""
    label = month or date.today().strftime("%Y-%m")
    return (
        f"Review my finances for {label}. First call apply_recurring so recurring items are booked, "
        f"then monthly_report, budget_status and find_unusual_spending for {label}, and compare_months. "
        "Tell me: net balance and savings rate, my top 3 categories, which budgets are over or at risk, "
        "anything unusual, how this month compares with last month, and one concrete suggestion."
    )


@mcp.prompt  # [NEW]
def budget_check() -> str:
    """Quick mid-month check: am I on track?"""
    return (
        "Call budget_status for this month. Tell me which budgets are over or at risk, how much I can "
        "spend per day for the rest of the month in each, and where I could cut back."
    )


@mcp.prompt  # [NEW]
def investment_checkup() -> str:
    """Review the investment portfolio and overall net worth."""
    return (
        "Call portfolio_summary, list_holdings, investment_returns and net_worth. Summarise my allocation, "
        "returns (including XIRR), any stale prices I should update, and my net worth. Describe the numbers "
        "only; do not give buy/sell recommendations."
    )


# --------------------------------------------------------------------------- #
# [NEW] Health check (for hosts / uptime monitors)
# --------------------------------------------------------------------------- #


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Plain HTTP liveness probe; touches the database so it also proves storage works."""
    try:
        # Liveness must not depend on a caller identity; Gateway health checks are
        # commonly unauthenticated. Tool calls still use the caller's partition.
        if DATABASE_URL:
            try:
                import psycopg
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("psycopg is required when DATABASE_URL is configured") from exc
            raw = psycopg.connect(DATABASE_URL)
            try:
                raw.execute("SELECT 1").fetchone()
            finally:
                raw.close()
        else:
            with _connection(DB_PATH) as conn:
                conn.execute("SELECT 1").fetchone()
        return JSONResponse({"status": "ok", "version": APP_VERSION, "schema": SCHEMA_VERSION})
    except Exception as exc:  # pragma: no cover
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=503)


# --------------------------------------------------------------------------- #
# Entrypoint — [CHANGED] HTTP by default; stdio still available via MCP_TRANSPORT=stdio
# FastMCP Gateway/Cloud ignores this block and serves `mcp` itself.
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    if TRANSPORT == "stdio":
        mcp.run()
    elif TRANSPORT in ("http", "streamable-http", "sse"):
        if not _AUTH_TOKEN and HOST not in ("127.0.0.1", "localhost", "::1"):
            print("WARNING: serving on a public interface without EXPENSE_MCP_TOKEN set; "
                  "anyone who can reach this port can read and edit your finances.", file=sys.stderr)
        mcp.run(transport=TRANSPORT, host=HOST, port=PORT)  # MCP endpoint: http://HOST:PORT/mcp
    else:
        sys.exit(f"Unknown MCP_TRANSPORT {TRANSPORT!r}. Use http, stdio, sse or streamable-http.")
