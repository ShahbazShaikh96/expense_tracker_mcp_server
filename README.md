# 💸 Expense Tracker MCP Server

A local [MCP](https://modelcontextprotocol.io) server that lets Claude Desktop log, edit,
search and summarise your personal expenses and credits. Built with **FastMCP**, **SQLite**
and **uv**. Data is stored in `expenses.db` next to `main.py` (created automatically).

## Tools

| Tool | What it does |
|---|---|
| `add_expense` | Log money spent (amount, category, description, payment method, date) |
| `add_credit` | Log money received: income, refunds, reimbursements |
| `list_expenses` | List records; filter by `start_date`, `end_date`, `category`, `search`, `kind`; paged |
| `summarize_expenses` | Totals, **net balance** (credits − expenses), category breakdowns with % share, largest expense, avg spend/day |
| `edit_expense` | Update any field of a record by `id` (only the fields you pass change) |
| `delete_expense` | Delete a record by `id` (returns what was deleted) |

Extras: resource `expense://categories` (suggested + already-used categories) and the
prompt `monthly_review`. Amounts are stored as integer cents (no floating-point drift),
dates are `YYYY-MM-DD`, and every tool returns `{"ok": true, ...}` or `{"ok": false, "error": "..."}`.

## Setup

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
cd expense-tracker-mcp-server
uv sync            # creates .venv from uv.lock
uv run test_smoke.py   # optional: end-to-end self test (uses a temp database)
```

## Test with MCP Inspector

```bash
uv run fastmcp dev inspector main.py
```

Open the URL it prints (usually http://localhost:6274), go to **Tools**, and try
`add_expense` → `list_expenses` → `summarize_expenses`.

You can also run the server directly over stdio (it will wait silently for a client; Ctrl+C to quit):

```bash
uv run main.py
```

## Connect to Claude Desktop

Open the config file:

- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

(Or in Claude Desktop: **Settings → Developer → Edit Config**.)

Add this, replacing the path with the **absolute path** to this folder:

```json
{
  "mcpServers": {
    "expense-tracker": {
      "command": "uv",
      "args": [
        "--directory",
        "/ABSOLUTE/PATH/TO/expense-tracker-mcp-server",
        "run",
        "main.py"
      ]
    }
  }
}
```

Windows example path: `"C:\\Users\\you\\projects\\expense-tracker-mcp-server"` (double backslashes).

> If Claude Desktop can't find `uv`, replace `"uv"` with its full path
> (`which uv` on macOS/Linux, `where uv` on Windows).

**Fully quit and reopen Claude Desktop.** You should see `expense-tracker` under the tools menu.

Alternatively, FastMCP can write the config for you:

```bash
uv run fastmcp install claude-desktop main.py
```

## Try it

- "I spent 249.50 on lunch today, paid by card."
- "Got a 300 refund from Amazon yesterday."
- "Show everything I spent on food this month."
- "Summarise November. What's my net balance?"
- "Change expense 3 to 280." / "Delete expense 5."

## Troubleshooting

- **Server not showing up:** check the JSON is valid and the path is absolute; view logs in
  `~/Library/Logs/Claude/mcp*.log` (macOS) or `%APPDATA%\Claude\logs` (Windows).
- **Never `print()` in `main.py`**: stdout is the MCP protocol channel; use `sys.stderr`.
- **Reset data:** stop the server and delete `expenses.db`.
- **Use a different DB location:** set the `EXPENSE_DB_PATH` environment variable.
