"""End-to-end smoke test (v2): runs the server in-memory against a temporary database.

Run:  uv run test_smoke.py
"""
import asyncio
import os
import sqlite3
import tempfile
from datetime import date, timedelta

# --- Build a *v1* database first, to prove the v2 migration keeps existing data -------------
TMP = tempfile.mkdtemp()
os.environ["EXPENSE_DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["EXPENSE_REQUIRE_AUTH"] = "0"
os.environ["EXPENSE_REQUIRE_PERSISTENT_DB"] = "0"
_c = sqlite3.connect(os.environ["EXPENSE_DB_PATH"])
_c.executescript("""
CREATE TABLE expenses (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL DEFAULT 'expense'
  CHECK (kind IN ('expense','credit')), amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  category TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', payment_method TEXT NOT NULL DEFAULT '',
  date TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')));
INSERT INTO expenses (kind, amount_cents, category, description, date) VALUES ('expense', 9900, 'legacy', 'old v1 row', '2020-01-15');
""")
_c.commit(); _c.close()

from fastmcp import Client  # noqa: E402
import main  # noqa: E402  (triggers init_db -> migration)
from main import mcp, _shift_month, _xirr  # noqa: E402

TODAY = date.today()
THIS = TODAY.strftime("%Y-%m")
PAST = _shift_month(THIS, -3)          # a fully finished month => deterministic budget maths
PAST_PREV = _shift_month(THIS, -4)


async def call(client, name, **args):
    return (await client.call_tool(name, args)).data


def ok(r, msg=""):
    assert r["ok"], f"{msg} -> {r}"
    return r


def bad(r, msg=""):
    assert not r["ok"], f"expected error: {msg} -> {r}"
    return r


async def main_test() -> None:
    # ---- migration -------------------------------------------------------------------------
    conn = sqlite3.connect(os.environ["EXPENSE_DB_PATH"])
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT description FROM expenses WHERE category='legacy'").fetchone()[0] == "old v1 row"
    assert "recurring_id" in [r[1] for r in conn.execute("PRAGMA table_info(expenses)")]
    conn.close()
    main.init_db()  # idempotent: running again must not fail

    async with Client(mcp) as c:
        tools = {t.name for t in await c.list_tools()}
        expected = {
            "account_info",
            "add_expense", "list_expenses", "summarize_expenses", "edit_expense", "delete_expense", "add_credit",
            "set_budget", "list_budgets", "delete_budget", "budget_status", "monthly_report", "compare_months",
            "spending_trends", "find_unusual_spending", "add_recurring", "list_recurring", "delete_recurring",
            "apply_recurring", "add_investment_transaction", "record_dividend", "record_price",
            "list_investment_transactions", "delete_investment_transaction", "list_holdings",
            "portfolio_summary", "investment_returns", "net_worth", "export_csv", "backup_database",
        }
        assert expected <= tools, f"missing tools: {expected - tools}"
        account = ok(await call(c, "account_info"))
        assert account["authenticated"] is False and account["storage"] == "local project SQLite database"

        # ---- v1 behaviour (regression) ---------------------------------------------------
        r = ok(await call(c, "add_expense", amount=250.5, category="Food", description="Lunch", date="2026-11-01"))
        assert r["record"]["amount"] == 250.5 and r["record"]["category"] == "food"
        eid = r["record"]["id"]
        await call(c, "add_expense", amount=1200, category="rent", date="2026-11-02")
        await call(c, "add_credit", amount=300, category="refund", description="Return", date="2026-11-03")
        bad(await call(c, "add_expense", amount=-5, category="food"))
        bad(await call(c, "add_expense", amount=1.234, category="food"))
        bad(await call(c, "add_expense", amount=5, category="food", date="11/01/2026"))
        assert ok(await call(c, "list_expenses", search="lunch"))["count"] == 1
        assert ok(await call(c, "list_expenses", start_date="2026-11-02", end_date="2026-11-03"))["count"] == 2
        bad(await call(c, "list_expenses", start_date="2026-12-01", end_date="2026-11-01"))
        s = ok(await call(c, "summarize_expenses", start_date="2026-11-01", end_date="2026-11-30"))
        assert s["total_expenses"] == 1450.5 and s["total_credits"] == 300 and s["net_balance"] == -1150.5
        assert ok(await call(c, "edit_expense", id=eid, amount=260))["after"]["amount"] == 260
        bad(await call(c, "edit_expense", id=999, amount=1))
        bad(await call(c, "edit_expense", id=eid))
        assert ok(await call(c, "delete_expense", id=eid))
        bad(await call(c, "delete_expense", id=eid))

        # ---- budgets ---------------------------------------------------------------------
        bad(await call(c, "set_budget", category="food", monthly_limit=-1))
        bad(await call(c, "set_budget", category="food", monthly_limit=100, month="nope"))
        ok(await call(c, "set_budget", category="food", monthly_limit=1000))
        ok(await call(c, "set_budget", category="overall", monthly_limit=3000))
        ok(await call(c, "set_budget", category="transport", monthly_limit=500))
        ok(await call(c, "set_budget", category="food", monthly_limit=1500, month=PAST_PREV))  # override
        assert ok(await call(c, "list_budgets"))["count"] == 4

        for d, a, cat in [(f"{PAST}-05", 600, "food"), (f"{PAST}-10", 700, "food"),   # food 1300 > 1000 => over
                          (f"{PAST}-12", 300, "transport"),                             # 60% => ok
                          (f"{PAST}-20", 500, "shopping")]:                             # unbudgeted
            ok(await call(c, "add_expense", amount=a, category=cat, date=d))
        st = ok(await call(c, "budget_status", month=PAST))
        rows = {b["category"]: b for b in st["budgets"]}
        assert rows["food"]["status"] == "over" and rows["food"]["spent"] == 1300 and rows["food"]["remaining"] == -300
        assert rows["transport"]["status"] == "ok" and rows["transport"]["percent_used"] == 60.0
        assert rows["overall"]["spent"] == 2100 and rows["overall"]["status"] == "ok"
        assert [u["category"] for u in st["unbudgeted_spending"]] == ["shopping"]
        assert st["phase"] == "past" and st["budgets"][0]["category"] == "overall"
        # month override beats the default
        ok(await call(c, "add_expense", amount=1200, category="food", date=f"{PAST_PREV}-03"))
        ov = {b["category"]: b for b in ok(await call(c, "budget_status", month=PAST_PREV))["budgets"]}
        assert ov["food"]["limit"] == 1500 and ov["food"]["status"] == "ok"
        # current month: just check structure + valid status values
        cur = ok(await call(c, "budget_status"))
        assert cur["phase"] == "current" and all(b["status"] in ("ok", "at_risk", "over") for b in cur["budgets"])
        bad(await call(c, "budget_status", month="2026-13"))
        ok(await call(c, "delete_budget", category="food", month=PAST_PREV))
        bad(await call(c, "delete_budget", category="food", month=PAST_PREV))

        # ---- monthly report / compare / trends / unusual -----------------------------------
        ok(await call(c, "add_credit", amount=5000, category="salary", date=f"{PAST}-01"))
        rep = ok(await call(c, "monthly_report", month=PAST))
        assert rep["income"] == 5000 and rep["spending"] == 2100 and rep["net"] == 2900
        assert rep["savings_rate_percent"] == 58.0
        assert rep["top_categories"][0]["category"] == "food"
        assert rep["biggest_expenses"][0]["amount"] == 700
        assert rep["budget"]["over"] == ["food"]
        assert abs(rep["weekday_vs_weekend"]["weekday"]["total"] + rep["weekday_vs_weekend"]["weekend"]["total"] - 2100) < 0.01
        assert rep["vs_previous_month"]["spending"] == 1200
        cmp_ = ok(await call(c, "compare_months", month=PAST, compare_to=PAST_PREV))
        assert cmp_["total"]["change"] == 900 and cmp_["categories"][0]["category"] in ("food", "shopping", "transport")
        tr = ok(await call(c, "spending_trends", months=6))
        assert len(tr["months"]) == 6 and tr["months"][-1]["partial"] is True
        bad(await call(c, "spending_trends", months=0))
        # unusual: 5 normal 'coffee' expenses earlier, then one big one in PAST
        for i in range(5):
            ok(await call(c, "add_expense", amount=100 + i, category="coffee", date=f"{PAST_PREV}-{10 + i:02d}"))
        ok(await call(c, "add_expense", amount=900, category="coffee", date=f"{PAST}-15"))
        un = ok(await call(c, "find_unusual_spending", month=PAST))
        assert un["flagged_count"] == 1 and un["flagged"][0]["amount"] == 900
        bad(await call(c, "find_unusual_spending", sensitivity=0))

        # ---- recurring -------------------------------------------------------------------
        bad(await call(c, "add_recurring", amount=10, category="x", day_of_month=40))
        bad(await call(c, "add_recurring", amount=10, category="x", day_of_month=5, start_month="2026-05", end_month="2026-01"))
        rid = ok(await call(c, "add_recurring", amount=15000, category="rent", day_of_month=31, start_month=PAST,
                            description="Rent"))["rule"]["id"]
        ok(await call(c, "add_recurring", amount=499, category="subscriptions", day_of_month=1, start_month=PAST,
                      end_month=PAST))
        a1 = ok(await call(c, "apply_recurring", month=PAST))
        assert a1["created_count"] == 2
        a2 = ok(await call(c, "apply_recurring", month=PAST))   # idempotent
        assert a2["created_count"] == 0 and a2["already_applied"] == 2
        rent = [x for x in a1["created"] if x["category"] == "rent"][0]
        assert rent["recurring_id"] == rid and rent["date"].startswith(PAST)
        bad(await call(c, "apply_recurring", month=_shift_month(THIS, 2)))
        assert ok(await call(c, "list_recurring"))["count"] == 2
        ok(await call(c, "delete_recurring", id=rid))
        bad(await call(c, "delete_recurring", id=rid))

        # ---- investments -----------------------------------------------------------------
        d = lambda n: (TODAY - timedelta(days=n)).isoformat()   # noqa: E731
        t1 = ok(await call(c, "add_investment_transaction", asset="Nifty Index Fund", side="buy", units=10,
                           price=100, date=d(400), asset_type="mutual_fund", symbol="nifty"))
        assert t1["position_after"]["average_cost_per_unit"] == 100
        ok(await call(c, "add_investment_transaction", asset="nifty index fund", side="buy", units=10, price=200,
                      date=d(300)))                                         # case-insensitive match
        p = ok(await call(c, "add_investment_transaction", asset="NIFTY", side="sell", units=5, price=300,
                          date=d(200)))                                     # match by symbol
        assert p["position_after"]["average_cost_per_unit"] == 150 and p["position_after"]["realized_gain_to_date"] == 750
        assert p["position_after"]["units"] == 15
        bad(await call(c, "add_investment_transaction", asset="Nifty Index Fund", side="sell", units=100, price=1))
        bad(await call(c, "add_investment_transaction", asset="Ghost", side="sell", units=1, price=1))
        bad(await call(c, "add_investment_transaction", asset="X", side="buy", units=0, price=1))
        bad(await call(c, "add_investment_transaction", asset="X", side="buy", units=1.123456789, price=1))
        ok(await call(c, "record_dividend", asset="Nifty Index Fund", amount=50, date=d(100)))
        bad(await call(c, "record_dividend", asset="Ghost", amount=5))
        # no recorded price yet => last trade price (300)
        h = ok(await call(c, "list_holdings"))["holdings"][0]
        assert h["price_source"] == "last_trade" and h["current_value"] == 4500 and h["unrealized_gain"] == 2250
        ok(await call(c, "record_price", asset="Nifty Index Fund", price=320, date=d(1)))
        h = ok(await call(c, "list_holdings"))["holdings"][0]
        assert h["price_source"] == "recorded" and h["current_value"] == 4800 and h["latest_price"] == 320
        ps = ok(await call(c, "portfolio_summary"))
        assert ps["cost_basis"] == 2250 and ps["current_value"] == 4800 and ps["realized_gain"] == 750
        assert ps["dividends_received"] == 50 and ps["allocation"][0]["percent"] == 100.0
        ir = ok(await call(c, "investment_returns"))
        assert ir["overall"]["xirr_percent"] is not None and ir["overall"]["xirr_percent"] > 0
        bad(await call(c, "investment_returns", asset="Ghost"))
        # tx list + delete guard
        txs = ok(await call(c, "list_investment_transactions", asset="Nifty Index Fund"))
        assert txs["total_matching"] == 4
        first_buy = [t for t in txs["transactions"] if t["date"] == d(400)][0]["id"]
        sell = [t for t in txs["transactions"] if t["type"] == "sell"][0]["id"]
        sec_buy = [t for t in txs["transactions"] if t["date"] == d(300)][0]["id"]
        # sell everything (15 units) on d150, then deleting the first buy would leave 20 units sold vs 10 bought
        big = ok(await call(c, "add_investment_transaction", asset="Nifty Index Fund", side="sell", units=15,
                            price=310, date=d(150)))["transaction"]["id"]
        bad(await call(c, "delete_investment_transaction", id=first_buy))
        ok(await call(c, "delete_investment_transaction", id=big))
        ok(await call(c, "delete_investment_transaction", id=sell))          # removing a sale is fine
        bad(await call(c, "delete_investment_transaction", id=sell))
        assert ok(await call(c, "list_holdings"))["holdings"][0]["units"] == 20

        # ---- net worth: cash = credits - expenses + (sales + dividends - buys) ----------------
        nw = ok(await call(c, "net_worth"))
        conn = sqlite3.connect(os.environ["EXPENSE_DB_PATH"])
        cr = conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM expenses WHERE kind='credit'").fetchone()[0]
        ex = conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM expenses WHERE kind='expense'").fetchone()[0]
        conn.close()
        expected_cash = (cr - ex) / 100 - 1000 - 2000 + 50     # buys 1000 + 2000, dividend 50 (sale was deleted)
        assert abs(nw["cash_balance"] - expected_cash) < 0.01, (nw, expected_cash)
        assert nw["portfolio_value"] == 6400 and abs(nw["net_worth"] - (expected_cash + 6400)) < 0.01

        # ---- export & backup --------------------------------------------------------------
        e = ok(await call(c, "export_csv"))
        assert e["csv"].splitlines()[0].startswith("id,date,kind") and e["rows"] >= 5 and not e["truncated"]
        assert "legacy" in e["csv"]
        e2 = ok(await call(c, "export_csv", dataset="investments", start_date=d(500)))
        assert "Nifty Index Fund" in e2["csv"]
        bad(await call(c, "export_csv", start_date="2026-12-01", end_date="2026-01-01"))
        b = ok(await call(c, "backup_database"))
        assert os.path.exists(b["path"]) and b["size_bytes"] > 0

        # ---- resources & prompts ----------------------------------------------------------
        res = await c.read_resource("expense://categories")
        assert "legacy" in res[0].text
        prompts = {p.name for p in await c.list_prompts()}
        assert {"monthly_review", "budget_check", "investment_checkup"} <= prompts

    # ---- pure-function check: XIRR (+20% over exactly 365 days) -----------------------------
    r = _xirr([(date(2025, 1, 1), -1000.0), (date(2026, 1, 1), 1200.0)])
    assert abs(r - 0.20) < 1e-6, r
    assert _xirr([(date(2025, 1, 1), -1000.0)]) is None

    # ---- health route ------------------------------------------------------------------------
    from starlette.testclient import TestClient
    with TestClient(mcp.http_app()) as tc:
        h = tc.get("/health")
        assert h.status_code == 200 and h.json()["status"] == "ok" and h.json()["schema"] == 2

    print("All smoke tests passed ✅")


asyncio.run(main_test())
