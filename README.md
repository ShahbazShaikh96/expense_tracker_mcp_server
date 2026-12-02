# 💸 Personal Finance MCP Server

> Talk to Claude to run your money: log expenses and income, set budgets, get monthly analysis,
> automate recurring bills and track investments. A **Model Context Protocol (MCP)** server built with
> FastMCP + SQLite + uv. The server is Gateway-ready and isolates authenticated callers.

## 🧩 What I built
A personal finance tracker with no UI of its own. Claude is the interface: *"I spent 249.50 on lunch"*,
*"Am I on track with my food budget?"*, *"Bought 10 units of Nifty fund at 245.30"*. Claude calls the tools
this server exposes; the server validates input, does the arithmetic in Python/SQL, and stores everything in SQLite.

```
You ──► Claude ──(MCP over HTTP or stdio)──► main.py (FastMCP) ──► caller-scoped SQLite DB
```

## 🛠️ Tools & technologies
| Tool | Role |
|---|---|
| **Python 3.12** | Server language |
| **[FastMCP](https://gofastmcp.com)** | Turns typed Python functions into MCP tools, prompts and resources |
| **[Model Context Protocol](https://modelcontextprotocol.io)** | Open standard for Claude to call tools |
| **SQLite** (stdlib) | Storage, with versioned migrations |
| **[uv](https://docs.astral.sh/uv/)** | Environment + dependency management |
| **FastMCP Gateway** | Optional managed hosting from GitHub |

## ✨ Features (30 tools)
- **Identity:** `account_info` verifies whether the current connection has an authenticated, isolated storage scope.
- **Cash flow:** `add_expense`, `add_credit`, `list_expenses`, `summarize_expenses`, `edit_expense`, `delete_expense`
- **Budgets:** `set_budget`, `list_budgets`, `delete_budget`, `budget_status` (projections, at-risk alerts, safe daily spend)
- **Analysis:** `monthly_report`, `compare_months`, `spending_trends`, `find_unusual_spending`
- **Recurring:** `add_recurring`, `list_recurring`, `delete_recurring`, `apply_recurring`
- **Investments:** `add_investment_transaction`, `record_dividend`, `record_price`, `list_investment_transactions`,
  `delete_investment_transaction`, `list_holdings`, `portfolio_summary`, `investment_returns` (XIRR), `net_worth`
- **Data:** `export_csv`, `backup_database`
- **Prompts:** `monthly_review`, `budget_check`, `investment_checkup`; **resource:** `expense://categories`

Design choices: amounts stored as integer cents; exact decimals for units/prices; parameterised SQL everywhere;
investments are kept separate from expenses so spending and net balance stay accurate; every tool returns
`{"ok": true, ...}` or `{"ok": false, "error": "..."}`. Authenticated callers are assigned a separate
SQLite file under `users/` using a one-way hash of their identity; the raw identity is never used as a filename
and no tool accepts a caller-supplied `user_id`.

## Setup & test
```bash
uv sync
uv run test_smoke.py                         # full self-test (uses a temp database)
uv run test_isolation.py                     # verifies Alice and Bob cannot share records
uv run test_auth_guard.py                    # verifies hosted-style requests fail closed without identity
EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run fastmcp inspect main.py:mcp
EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run fastmcp dev inspector main.py
```

## Run it
| Mode | Command | Endpoint |
|---|---|---|
| HTTP (local development) | `EXPENSE_REQUIRE_AUTH=0 EXPENSE_REQUIRE_PERSISTENT_DB=0 uv run main.py` | `http://127.0.0.1:8000/mcp` (health: `/health`) |
| stdio | `MCP_TRANSPORT=stdio uv run main.py` | for Claude Desktop |

Environment variables:

- `EXPENSE_DB_PATH`: base database path. Relative values are anchored to this project directory.
- `EXPENSE_REQUIRE_AUTH`: require a caller identity. It defaults to `1` for HTTP and `0` for stdio.
- `EXPENSE_TRUST_GATEWAY_TOKEN=1`: when the Gateway forwards the authenticated bearer token, use its
  stable `sub`/identity claim to choose the caller's database. Enable this only behind a trusted Gateway.
- `EXPENSE_IDENTITY_HEADER` plus `EXPENSE_TRUST_IDENTITY_HEADER=1`: alternative for a trusted proxy that
  forwards a verified user ID in a header.
- `EXPENSE_REQUIRE_PERSISTENT_DB`: in secure/hosted mode, require an explicit `EXPENSE_DB_PATH` instead of
  silently using project or temporary container storage. It defaults to the value of `EXPENSE_REQUIRE_AUTH`.
- `EXPENSE_ALLOW_EPHEMERAL_DB=1`: local-development escape hatch for the `/tmp` fallback. Never enable this
  for real hosted financial data.
- `MCP_TRANSPORT`, `HOST`, `PORT`: local server transport settings.
- `EXPENSE_MCP_TOKEN`: optional single-owner bearer token for self-hosted HTTP; do not use it as a
  multi-user authentication scheme.

Local stdio uses the local project database because the operating system protects the spawned process.
Local HTTP must explicitly opt into anonymous development mode with `EXPENSE_REQUIRE_AUTH=0`.
Hosted HTTP defaults to fail-closed authentication; if the request has no usable identity, the server refuses
to select a database instead of placing different callers in one shared `expenses.db`.

## Connect to Claude Desktop (local, stdio)
Edit `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`):
```json
{
  "mcpServers": {
    "expense-tracker": {
      "command": "uv",
      "args": ["--directory", "/Users/shahbazshaikh/Desktop/expense-tracker-mcp-server", "run", "main.py"],
      "env": { "MCP_TRANSPORT": "stdio" }
    }
  }
}
```
Fully quit and reopen Claude Desktop. (`"env": {"MCP_TRANSPORT": "stdio"}` is required now that HTTP is the default.)

## Deploy to FastMCP Gateway (HTTP)
1. Push this repo to GitHub (`main` branch).
2. Sign in at [FastMCP Gateway](https://horizon.prefect.io), create a project from the repo, and set the
   entrypoint to **`main.py:mcp`**. Turn on Gateway authentication.
3. In the Gateway runtime environment, set:

   ```text
   EXPENSE_REQUIRE_AUTH=1
   EXPENSE_TRUST_GATEWAY_TOKEN=1
   EXPENSE_REQUIRE_PERSISTENT_DB=1
   EXPENSE_DB_PATH=/path/to/a/persistent/mount/expenses.db
   ```

   The second setting is used only to derive a partition key from a token already authenticated by the
   Gateway. If your Gateway configuration forwards a verified identity header instead, use that header's
   documented name with `EXPENSE_IDENTITY_HEADER` and `EXPENSE_TRUST_IDENTITY_HEADER=1` instead.
   `EXPENSE_DB_PATH` must be a genuinely persistent writable mount or a durable database adapter; do not use
   `/tmp` or the checked-out `/app` directory.
4. Deploy. The URL will look like `https://<name>.fastmcp.app/mcp`; use the connection snippets it shows.
   Call `account_info` first. It must report `authenticated: true`, `auth_required: true`,
   `persistent_storage_required: true`, and a stable scope fingerprint.

### Why the attached `unable to open database file` error happened

Gateway runs the checked-out repository under `/app`; that application directory may be read-only. Secure/hosted
mode now refuses to start without an explicit `EXPENSE_DB_PATH` and refuses the `/tmp` fallback by default.
This is intentional: `/tmp` is runtime storage, not durable storage. Use a documented persistent mount or move
the application data to a hosted database such as PostgreSQL before accepting real records.

### Authentication and privacy

FastMCP Gateway supplies OAuth 2.1 authentication at the hosted endpoint. That answers “who may connect,” but
authentication alone does not automatically separate rows in an application database. This server also derives
the caller identity from the verified FastMCP token when available (or from the explicitly trusted Gateway
forwarding mechanism) and uses a different SQLite file for each identity. All expenses, credits, budgets,
recurring items, investments, exports, resources and backups go through that caller-scoped database.

Do not remove the authentication settings or add a `user_id` argument to tools. A caller-supplied ID would be
spoofable. If `account_info` cannot report an authenticated scope, fix the Gateway identity forwarding before
allowing other users to connect.

⚠️ **Hosted durability:** Authentication and persistence are separate problems. A stable authenticated scope
does not make a container filesystem durable. SQLite files on a managed container may not survive redeploys or
scale-to-zero. Use a documented persistent volume or move storage to a hosted database. Use `export_csv` for
backups. The local `expenses.db` is intentionally not in Git.

## Try it
- "Set a food budget of 8000 and an overall budget of 40000."
- "How am I doing against my budgets this month?"
- "Give me my November report and compare it with October."
- "Add rent of 15000 on the 1st as a recurring expense, then apply this month's recurring items."
- "I bought 10 units of Nifty Index Fund at 245.30 today. Record the price as 250 and show my portfolio."
- "What's my net worth and my XIRR?"

## Troubleshooting
- Claude Desktop can't connect after upgrading: add the `MCP_TRANSPORT=stdio` env (above).
- Never `print()` to stdout in stdio mode; stdout is the protocol channel.
- Gateway reports `unable to open database file`: remove an invalid `EXPENSE_DB_PATH` or point it at a writable
  persistent mount; secure mode intentionally refuses the implicit `/tmp` fallback.
- `account_info` reports `authenticated: false`: confirm the Gateway authentication toggle and the two identity
  variables above, redeploy the latest commit, reconnect Claude, and call `account_info` again. If it still fails,
  Gateway is not forwarding a usable token or verified identity header to the server; do not add a caller-supplied
  `user_id`.
- Gateway reports that a persistent path is required: configure a real persistent mount or migrate the database
  to a hosted PostgreSQL service before continuing.
- Reset local data: stop the server and delete `expenses.db`. Logs (macOS): `~/Library/Logs/Claude/mcp*.log`.
- This is bookkeeping, not financial advice.
