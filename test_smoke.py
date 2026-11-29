"""End-to-end smoke test: spins up the server in-memory against a temp database.

Run:  uv run test_smoke.py
"""
import asyncio
import os
import tempfile

os.environ["EXPENSE_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")

from fastmcp import Client  # noqa: E402
from main import mcp  # noqa: E402


async def call(client, name, **args):
    result = await client.call_tool(name, args)
    return result.data


async def main() -> None:
    async with Client(mcp) as c:
        tools = {t.name for t in await c.list_tools()}
        expected = {"add_expense", "list_expenses", "summarize_expenses", "edit_expense", "delete_expense", "add_credit"}
        assert expected <= tools, f"missing tools: {expected - tools}"

        r = await call(c, "add_expense", amount=250.5, category="Food", description="Lunch", date="2026-11-01")
        assert r["ok"] and r["record"]["amount"] == 250.5 and r["record"]["category"] == "food"
        eid = r["record"]["id"]
        await call(c, "add_expense", amount=1200, category="rent", date="2026-11-02")
        await call(c, "add_credit", amount=300, category="refund", description="Return", date="2026-11-03")

        assert not (await call(c, "add_expense", amount=-5, category="food"))["ok"]
        assert not (await call(c, "add_expense", amount=1.234, category="food"))["ok"]
        assert not (await call(c, "add_expense", amount=5, category="food", date="11/01/2026"))["ok"]

        lst = await call(c, "list_expenses", search="lunch")
        assert lst["count"] == 1
        assert (await call(c, "list_expenses", start_date="2026-11-02", end_date="2026-11-03"))["count"] == 2
        assert not (await call(c, "list_expenses", start_date="2026-12-01", end_date="2026-11-01"))["ok"]

        s = await call(c, "summarize_expenses")
        assert s["total_expenses"] == 1450.5 and s["total_credits"] == 300 and s["net_balance"] == -1150.5
        assert s["expenses_by_category"][0]["category"] == "rent"

        e = await call(c, "edit_expense", id=eid, amount=260)
        assert e["ok"] and e["after"]["amount"] == 260
        assert not (await call(c, "edit_expense", id=999, amount=1))["ok"]
        assert not (await call(c, "edit_expense", id=eid))["ok"]

        d = await call(c, "delete_expense", id=eid)
        assert d["ok"] and not (await call(c, "delete_expense", id=eid))["ok"]

    print("All smoke tests passed ✅")


asyncio.run(main())
