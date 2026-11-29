# 💸 Personal Finance MCP Server

> Talk to Claude to run your money: log expenses and income, set budgets, get monthly analysis,
> automate recurring bills and track investments. A **Model Context Protocol (MCP)** server built with
> FastMCP + SQLite + uv. See [CHANGES.md](CHANGES.md) for the v2.0 changelog.

## 🧩 What I built
A personal finance tracker with no UI of its own. Claude is the interface: *"I spent 249.50 on lunch"*,
*"Am I on track with my food budget?"*, *"Bought 10 units of Nifty fund at 245.30"*. Claude calls the tools
this server exposes; the server validates input, does the arithmetic in Python/SQL, and stores everything in SQLite.

```
You ──► Claude ──(MCP over HTTP or stdio)──► main.py (FastMCP) ──► expenses.db (SQLite)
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

## ✨ Features (29 tools)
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
`{"ok": true, ...}` or `{"ok": false, "error": "..."}`.

## Setup & test
```bash
uv sync
uv run test_smoke.py                    # full self-test (temp database)
uv run fastmcp inspect main.py:mcp      # what a host like FastMCP Gateway will see
uv run fastmcp dev inspector main.py    # MCP Inspector UI
```

## Run it
| Mode | Command | Endpoint |
|---|---|---|
| HTTP (default) | `uv run main.py` | `http://127.0.0.1:8000/mcp` (health: `/health`) |
| stdio | `MCP_TRANSPORT=stdio uv run main.py` | for Claude Desktop |

Env vars: `EXPENSE_DB_PATH`, `MCP_TRANSPORT`, `HOST`, `PORT`, `EXPENSE_MCP_TOKEN`
(if set, clients must send `Authorization: Bearer <token>`; use it whenever you expose the port beyond localhost).

## Connect to Claude Desktop (local, stdio)
Edit `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`):
```json
{
  "mcpServers": {
    "expense-tracker": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/expense-tracker-mcp-server", "run", "main.py"],
      "env": { "MCP_TRANSPORT": "stdio" }
    }
  }
}
```
Fully quit and reopen Claude Desktop. (`"env": {"MCP_TRANSPORT": "stdio"}` is required now that HTTP is the default.)

## Deploy to FastMCP Gateway (HTTP)
1. Push this repo to GitHub (`main` branch).
2. Sign in at https://horizon.prefect.io with GitHub, create a project from the repo, and set the entrypoint to **`main.py:mcp`**.
3. It deploys to a URL like `https://<name>.fastmcp.app/mcp` with built-in OAuth; it redeploys on every push to `main`.
   Use the connection snippets it shows to add the server to Claude.

⚠️ **SQLite on a hosted server:** confirm the platform keeps the database file across redeploys (add a record,
redeploy, check it is still there). If not, use a host with a persistent volume or move storage to a hosted database.
Use `export_csv` for your own copies. Your local `expenses.db` is not in Git, so production starts empty.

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
- Reset data: stop the server and delete `expenses.db`. Logs (macOS): `~/Library/Logs/Claude/mcp*.log`.
- This is bookkeeping, not financial advice.
