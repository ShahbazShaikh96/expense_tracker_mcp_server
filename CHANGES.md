# What changed in v2.3

## PostgreSQL hosted storage

- Added optional `DATABASE_URL` support using `psycopg[binary]`.
- Local Claude Desktop keeps using the existing SQLite file; no migration is required for local use.
- Hosted requests use one PostgreSQL schema per authenticated caller. The schema name is derived from a
  one-way SHA-256 fingerprint, so no raw identity or caller-supplied `user_id` is trusted.
- Opaque rotating bearer tokens are rejected as partition keys; Gateway must provide a stable subject claim
  or verified identity header, preventing token refreshes from looking like data resets.
- PostgreSQL tables and indexes are created automatically on the first request for each caller.
- Existing tool names, structured responses and parameterized SQL are preserved. PostgreSQL inserts use
  `RETURNING id` internally so recurring and investment workflows keep their record IDs.
- `backup_database` remains a SQLite file snapshot; hosted PostgreSQL backups belong to the database provider.
  Use `export_csv` for a portable copy.
- Gateway configuration now uses `DATABASE_URL` instead of an unverified local `/app` or `/tmp` SQLite path.

# What changed in v2.2

## Secure hosted defaults

- HTTP deployments now require an authenticated caller by default; local stdio keeps the operating-system trust
  boundary and remains unauthenticated by default.
- `account_info` now clearly reports when no caller-scoped database can be selected instead of implying that a
  local database is safe to use for a hosted caller.
- Secure/hosted mode now requires an explicit `EXPENSE_DB_PATH` and refuses the temporary `/tmp` fallback unless
  `EXPENSE_ALLOW_EPHEMERAL_DB=1` is explicitly enabled for local development.
- Added `.env.example`, `test_auth_guard.py`, and deployment instructions that separate authentication from
  durable storage. Authentication alone does not make a SQLite file survive container replacement.

# What changed in v2.0

`main.py` grew from 6 tools to **29 tools, 3 prompts and 1 resource**. Everything from v1 still works
the same way, and your existing `expenses.db` is upgraded automatically on first start (no data lost).
Every changed or new block in `main.py` is tagged **`[NEW]`**, **`[CHANGED]`** or **`[UNCHANGED]`** in a comment.

## 1. Deployment: HTTP transport  `[CHANGED]`

| | v1 | v2 |
|---|---|---|
| Default transport | stdio only | **HTTP** (`http://HOST:PORT/mcp`) |
| Switch to stdio | n/a | `MCP_TRANSPORT=stdio` (use this for Claude Desktop's JSON config) |
| Host / port | n/a | `HOST` (default `127.0.0.1`), `PORT` (default `8000`) |
| Auth when self-hosting | n/a | optional `EXPENSE_MCP_TOKEN` -> clients must send `Authorization: Bearer <token>` |
| Health check | n/a | `GET /health` -> `{"status":"ok",...}` (also proves the DB is reachable) |

**FastMCP Gateway/Cloud ignores the `if __name__ == "__main__"` block.** It imports `main.py:mcp` and serves it itself
and provides its own OAuth, so do not set `EXPENSE_MCP_TOKEN` there.

## 2. Database  `[CHANGED]`
- `init_db()` is now **versioned** (`PRAGMA user_version`, schema v2). v1 tables are untouched; v2 adds a
  `recurring_id` column to `expenses` plus the tables `budgets`, `recurring`, `assets`,
  `investment_transactions` and `prices`. Safe to run repeatedly and on an existing v1 database (tested).
- WAL journal mode and a 10-second lock timeout (`get_db`) for more reliable concurrent access.
- Money is still stored as integer cents; investment units/prices are stored as exact decimal strings.

## 3. New tools

**Budgets**
| Tool | Purpose |
|---|---|
| `set_budget` | Monthly limit per category or `overall`; optional `month` override |
| `list_budgets`, `delete_budget` | Manage budgets |
| `budget_status` | Spent vs limit, % used, remaining, **projected month-end**, `ok / at_risk / over`, safe spend per day, unbudgeted categories |

**Monthly analysis**
| Tool | Purpose |
|---|---|
| `monthly_report` | Income, spending, net, **savings rate**, top categories, biggest expenses, weekday vs weekend, change vs last month, budget health, amount invested |
| `compare_months` | Category-by-category change between two months |
| `spending_trends` | Last 1-24 months of totals + per-category series |
| `find_unusual_spending` | Flags expenses far above your normal for that category (uses only earlier history) |

**Recurring**
| Tool | Purpose |
|---|---|
| `add_recurring`, `list_recurring`, `delete_recurring` | Rent, subscriptions, salary rules (day 31 -> last day of short months) |
| `apply_recurring` | Books a month's items; **idempotent** (never double-books), skips items not yet due, rejects future months |

**Investments** (average-cost method; buys are *not* expenses, so spending and net balance stay accurate)
| Tool | Purpose |
|---|---|
| `add_investment_transaction` | Buy/sell with units, price, fees; asset auto-created on first buy; sales validated against units held |
| `record_dividend`, `record_price` | Income from assets; keep valuations current |
| `list_investment_transactions`, `delete_investment_transaction` | Review/correct (deletes that would break a later sale are refused) |
| `list_holdings` | Units, average cost, price (and its source/staleness), value, gain |
| `portfolio_summary` | Invested, value, unrealized/realized gain, dividends, allocation by type, best/worst |
| `investment_returns` | Absolute return and **XIRR** (date-aware annualised return, ideal for SIPs) |
| `net_worth` | Estimated cash balance + portfolio value |

**Data**
| Tool | Purpose |
|---|---|
| `export_csv` | Transactions or investments as CSV text (cap 5,000 rows) |
| `backup_database` | Consistent snapshot in `backups/` (newest 10 kept) |

## 4. Prompts, resource, text  
- `monthly_review` `[CHANGED]`: now runs the new analysis tools. `budget_check` and `investment_checkup` `[NEW]`.
- `expense://categories` `[UNCHANGED]`.
- Server instructions `[CHANGED]`: explain budgets, recurring items and "investments are not expenses".
- `add_expense` / `add_credit` docstrings `[CHANGED]` (point investments to the right tool; opening-balance tip).
- `_row` `[CHANGED]` now includes `recurring_id`.
- **`add_expense`, `list_expenses`, `summarize_expenses`, `edit_expense`, `delete_expense` logic `[UNCHANGED]`.**

## 5. Tests
`test_smoke.py` now covers all 29 tools, the v1 -> v2 migration, error cases, XIRR maths and `/health`.
No new dependencies: `pyproject.toml` / `uv.lock` only change the version/description.

## Known limits (worth knowing before relying on it)
- **Hosted storage:** SQLite is a file on the server's disk. I could not confirm from the docs whether FastMCP Gateway keeps
  a persistent disk across redeploys. Test it (add a record, redeploy, check). If the disk is temporary, your data will be lost.
- **No data import yet:** your local `expenses.db` is not in Git (by design), so a production deployment starts empty.
- **Prices are manual** (`record_price`); unrecorded assets use their last trade price and are flagged.
- Average-cost basis only (no FIFO/tax lots); single currency; no tax calculations. Bookkeeping, not financial advice.

# What changed in v2.1

## Gateway-safe SQLite startup

- Relative `EXPENSE_DB_PATH` values are anchored to the project directory.
- If the implicit project-local database cannot be opened (for example, a hosted `/app` directory is
  read-only), startup falls back to `/tmp/expense-tracker-mcp/expenses.db` instead of failing with
  `OperationalError: unable to open database file`.
- An explicitly configured path still fails clearly when it is not writable, so a durable mount can be
  selected deliberately.

## Per-caller privacy

- Authenticated callers use separate SQLite files under `users/`, keyed by a SHA-256 fingerprint of the
  authenticated identity. All financial tools, resources, exports and backups use the active caller's file.
- `account_info` reports whether the current request is authenticated without returning the raw identity.
- `test_isolation.py` verifies that two authenticated identities receive different databases.
- Hosted deployments can fail closed with `EXPENSE_REQUIRE_AUTH=1`; Gateway deployments may opt into the
  trusted forwarding path with `EXPENSE_TRUST_GATEWAY_TOKEN=1` or a configured verified identity header.
- Local stdio keeps the existing single-owner project database behavior.
