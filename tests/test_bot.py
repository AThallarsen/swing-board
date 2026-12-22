"""The auto-trader, in practice mode against made-up prices. No network, no Schwab account."""
import asyncio
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEMO_MODE"] = "1"

from engine import bot, crypto, storage, swing  # noqa: E402

ET = swing.ET
ACCT = {"id": "acct-1", "name": "Cash ••••1", "positions": [],
        "trading": {"type": "CASH", "cashForTrading": 5000, "roundTrips": 0, "closingOnly": False, "value": 6000}}
SETUP = {"symbol": "XYZ", "entryLow": 49.5, "entryHigh": 50.5, "entry": 50.0, "stop": 46.0, "target": 58.0,
         "setup": "pullback", "label": "Pullback", "style": "medium", "maxDays": 15}
RULES = swing.DEFAULT_RULES


@pytest.fixture(autouse=True)
def fresh_store():
    storage.load({})
    yield


def at(day: str, hh=11, mm=0):
    return datetime.fromisoformat(f"{day}T{hh:02d}:{mm:02d}").replace(tzinfo=ET)


def cmd(**kw):
    return {"ts": time.time() + kw.pop("dt", 0), **kw}


def run(s, day, price, hh=11, setups=(SETUP,), charts=None, regime="neutral", mine=()):
    quotes = {"XYZ": {"price": price}}
    broker = bot.PaperBroker(quotes, day)
    return asyncio.run(bot.step(s, broker, at(day, hh), ACCT, quotes, list(setups), charts or {}, regime, set(mine), RULES))


def started(amount=500):
    s = bot.state()
    bot.apply_control(s, cmd(accountId="acct-1", resetId="r1", amount=amount, enabled=True), [ACCT], {})
    return s


def test_running_amount_follows_wins_and_losses():
    s = started(500)
    assert s["enabled"] and s["start"] == 500 and s["cash"] == 500 and not s["live"]
    run(s, "2026-12-14", 50.0)                       # Monday: in the entry range -> buy order
    assert len(s["pending"]) == 1
    p = next(iter(s["pending"].values()))
    # 2% of $500 = $10 risk; risk/share = 50.15 - 46 = 4.15 -> 2 shares (also under a third of the money)
    assert p["qty"] == 2 and p["limit"] == 50.15
    run(s, "2026-12-14", 49.9, hh=12)                # fills
    assert "XYZ" in s["positions"] and not s["pending"]
    assert s["cash"] == pytest.approx(500 - 2 * 49.9)
    run(s, "2026-12-15", 45.0)                       # falls through the stop
    assert not s["positions"] and s["closed"][0]["reason"] == "stop"
    eq = bot.equity(s, {})
    assert eq == pytest.approx(500 + 2 * (45.0 - 49.9))   # $490.20: the bot now has less to trade
    assert s["unsettled"] and s["unsettled"][0]["on"] == "2026-12-16"  # T+1
    run(s, "2026-12-16", 45.0, setups=())
    assert not s["unsettled"] and s["cash"] == pytest.approx(eq)
    # a win grows it
    run(s, "2026-12-17", 50.0)
    run(s, "2026-12-17", 50.0, hh=12)
    run(s, "2026-12-18", 59.0)                       # through the target: sells at the target
    assert s["closed"][0]["reason"] == "target" and s["closed"][0]["exit"] == 58.0
    assert bot.equity(s, {}) > eq


def test_nothing_happens_outside_trading_hours_or_on_weekends():
    s = started()
    run(s, "2026-12-14", 50.0, hh=9)      # 9:00, before 9:45
    run(s, "2026-12-19", 50.0)            # Saturday
    assert not s["pending"]


def test_off_cancels_unfilled_buys_but_keeps_exits():
    s = started()
    run(s, "2026-12-14", 50.0)
    run(s, "2026-12-14", 49.9, hh=12)                       # first trade fills
    s["positions"]["XYZ"]["since"] = "2026-12-14"
    other = {**SETUP, "symbol": "ABC"}
    quotes = {"XYZ": {"price": 50.0}, "ABC": {"price": 50.0}}
    asyncio.run(bot.step(s, bot.PaperBroker(quotes, "2026-12-14"), at("2026-12-14", 13), ACCT, quotes, [other], {},
                         "neutral", set(), RULES))
    assert len(s["pending"]) == 1
    bot.apply_control(s, cmd(enabled=False, dt=1), [ACCT], {})
    assert not s["enabled"]
    asyncio.run(bot.turn_off_cleanup(s, bot.PaperBroker(quotes, "2026-12-14"), []))
    run(s, "2026-12-14", 50.0, hh=14)
    assert not s["pending"] and "XYZ" in s["positions"]      # buy cancelled, the open trade stays
    assert s["positions"]["XYZ"].get("protected", True)
    run(s, "2026-12-15", 45.0)                               # its stop still works while off
    assert not s["positions"]


def test_reset_counts_open_trades_inside_the_new_amount():
    s = started(500)
    run(s, "2026-12-14", 50.0)
    run(s, "2026-12-14", 49.9, hh=12)
    bot.apply_control(s, cmd(resetId="r2", amount=600, dt=1), [ACCT], {})
    assert s["start"] == 600 and s["cash"] == pytest.approx(600 - 2 * 49.9) and s["closed"] == []
    assert bot.equity(s, {"XYZ": {"price": 49.9}}) == pytest.approx(600)


def test_trailing_stop_moves_up_and_time_limit_sells():
    s = started()
    run(s, "2026-12-14", 50.0)
    run(s, "2026-12-14", 49.9, hh=12)
    charts = {"XYZ": {"atr14": 1.0}}
    run(s, "2026-12-15", 55.0, charts=charts, setups=())     # highest 55 - 2.5 x 1 = 52.5
    assert s["positions"]["XYZ"]["stop"] == 52.5
    run(s, "2026-12-16", 54.0, charts=charts, setups=())     # never moves down
    assert s["positions"]["XYZ"]["stop"] == 52.5
    s["positions"]["XYZ"]["maxDays"] = 2
    run(s, "2026-12-17", 54.0, charts=charts, setups=())     # 3 trading days: time limit -> market sell
    assert s["positions"]["XYZ"].get("closing")
    run(s, "2026-12-17", 54.0, hh=12, charts=charts, setups=())
    assert not s["positions"] and s["closed"][0]["reason"] == "time limit"


def test_old_forged_or_unset_commands_are_ignored():
    s = started()
    bot.apply_control(s, cmd(enabled=False, dt=-60), [ACCT], {})       # older than the last one
    assert s["enabled"]
    env = crypto.encrypt_site(cmd(enabled=False, dt=5), "right")
    assert bot.read_command(env, "wrong") is None                        # made without the passphrase
    assert bot.read_command(env, "right")["enabled"] is False
    fresh = bot.state()
    storage.put("meta", {}, "bot")
    fresh = bot.state()
    bot.apply_control(fresh, cmd(enabled=True), [ACCT], {})
    assert not fresh["enabled"]                                          # no amount set yet


def test_stays_within_slots_cash_and_skips_my_own_stocks():
    s = started(500)
    run(s, "2026-12-14", 50.0, mine={"XYZ"})                 # I hold XYZ myself: the bot leaves it alone
    assert not s["pending"]
    run(s, "2026-12-14", 50.0, regime="risk-off")
    p = next(iter(s["pending"].values()))
    assert p["qty"] == 1                                     # risk-off halves the risk: $5 -> 1 share
    s2 = started(100)
    storage.put("meta", {}, "bot")
    s2 = started(100)
    run(s2, "2026-12-14", 50.0)
    assert not s2["pending"]                                 # a third of $100 can't buy a $50 share


def test_pattern_day_trader_guard_on_small_margin_accounts():
    s = started()
    acct = {**ACCT, "trading": {**ACCT["trading"], "type": "MARGIN", "roundTrips": 2}}
    quotes = {"XYZ": {"price": 50.0}}
    asyncio.run(bot.step(s, bot.PaperBroker(quotes, "2026-12-14"), at("2026-12-14"), acct, quotes, [SETUP], {},
                         "neutral", set(), RULES))
    assert not s["pending"] and "day trade" in s["log"][0]["text"]


def test_order_shapes_for_schwab():
    b = bot.bracket("XYZ", 3, 50.15, 46.0, 58.0)
    assert b["orderStrategyType"] == "TRIGGER" and b["price"] == "50.15" and b["duration"] == "DAY"
    oco = b["childOrderStrategies"][0]
    assert oco["orderStrategyType"] == "OCO"
    kinds = {c["orderType"]: c for c in oco["childOrderStrategies"]}
    assert kinds["STOP"]["stopPrice"] == "46.00" and kinds["LIMIT"]["price"] == "58.00"
    assert all(c["duration"] == "GOOD_TILL_CANCEL" and c["orderLegCollection"][0]["instruction"] == "SELL"
               for c in oco["childOrderStrategies"])
    n = bot.normalize_order({"orderId": 9, "status": "FILLED", "filledQuantity": 3,
                             "orderActivityCollection": [{"executionLegs": [{"quantity": 3, "price": 50.1}]}],
                             "childOrderStrategies": [{"orderStrategyType": "OCO", "childOrderStrategies": [
                                 {"orderId": 10, "orderType": "LIMIT", "status": "WORKING"},
                                 {"orderId": 11, "orderType": "STOP", "status": "WORKING"}]}]})
    assert n["price"] == 50.1 and [x["kind"] for x in n["exits"]] == ["target", "stop"]


def test_my_plan_leaves_out_the_bots_shares():
    s = started()
    s["positions"]["XYZ"] = {"qty": 2, "entry": 50}
    mine = bot.my_positions([{"symbol": "XYZ", "quantity": 10, "marketValue": 500, "weight": 10},
                             {"symbol": "AAA", "quantity": 1, "marketValue": 100, "weight": 2}], s)
    assert mine[0]["quantity"] == 8 and mine[0]["marketValue"] == 400 and mine[1]["symbol"] == "AAA"
    s["positions"]["AAA"] = {"qty": 1, "entry": 100}
    assert [p["symbol"] for p in bot.my_positions([{"symbol": "AAA", "quantity": 1, "marketValue": 100}], s)] == []


def test_account_names_use_schwab_nicknames():
    from engine.schwab_client import account_name
    assert account_name("CASH", "12345678", "Individual Brokerage") == "Individual Brokerage ••••5678 (cash)"
    assert account_name("MARGIN", "87654321", "Trading") == "Trading ••••4321 (margin)"
    assert account_name("MARGIN", "87654321") == "Margin ••••4321"


def test_add_money_keeps_trades_and_record():
    s = started(500)
    run(s, "2026-12-14", 50.0)
    run(s, "2026-12-14", 49.9, hh=12)                       # a trade is open
    cash_before, pos_before = s["cash"], dict(s["positions"])
    bot.apply_control(s, cmd(addId="a1", addAmount=300, dt=1), [ACCT], {})
    assert s["positions"] == pos_before and s["cash"] == round(cash_before + 300, 2)
    assert s["start"] == 800 and s["added"] == 300 and s["peak"] >= 800
    bot.apply_control(s, cmd(addId="a1", addAmount=300, dt=2), [ACCT], {})   # same add again: ignored
    assert s["start"] == 800
    eq = bot.equity(s, {"XYZ": {"price": 49.9}})
    assert round(eq - s["start"], 2) == round(eq - 800, 2)                  # P/L still counts only trading


def test_last_check_explains_skipped_setups():
    s = started(500)
    pricey = {**SETUP, "symbol": "BIG", "entryLow": 299.0, "entryHigh": 301.0, "entry": 300.0, "stop": 290.0, "target": 320.0}
    quotes = {"BIG": {"price": 300.0}}
    asyncio.run(bot.step(s, bot.PaperBroker(quotes, "2026-12-14"), at("2026-12-14", 11), ACCT, quotes, [pricey], {},
                         "neutral", set(), RULES))
    assert not s["pending"]
    assert "none of the 1 setups" in s["scan"]["status"]
    assert s["scan"]["notes"][0]["symbol"] == "BIG" and "Too expensive" in s["scan"]["notes"][0]["why"]
    run(s, "2026-12-14", 50.0)                                             # a cheap one in range: it buys
    assert s["scan"]["status"].startswith("Placed 1 buy")


def test_no_limit_on_number_of_trades():
    s = started(5000)
    setups = [{**SETUP, "symbol": f"S{i}", "sector": f"Sector {i}"} for i in range(5)]
    quotes = {x["symbol"]: {"price": 50.0} for x in setups}
    asyncio.run(bot.step(s, bot.PaperBroker(quotes, "2026-12-14"), at("2026-12-14", 11), ACCT, quotes, setups, {},
                         "neutral", set(), RULES))
    assert len(s["pending"]) == 5                       # more than the old limit of 3


def test_two_trades_only_in_top_sectors_and_sector_risk_cap():
    s = started(5000)
    mk = lambda sym, sec: {**SETUP, "symbol": sym, "sector": sec}
    setups = [mk("T1", "Tech"), mk("T2", "Tech"), mk("T3", "Tech"), mk("E1", "Energy"), mk("E2", "Energy")]
    quotes = {x["symbol"]: {"price": 50.0} for x in setups}
    asyncio.run(bot.step(s, bot.PaperBroker(quotes, "2026-12-14"), at("2026-12-14", 11), ACCT, quotes, setups, {},
                         "neutral", set(), RULES, top_sectors=["Tech", "Health", "Utilities"]))
    held = sorted(p["symbol"] for p in s["pending"].values())
    assert held == ["E1", "T1", "T2"]                   # Tech is top-3: two; Energy isn't: one
    risk = sum((p["limit"] - p["stop"]) * p["qty"] for p in s["pending"].values() if p["sector"] == "Tech")
    assert risk <= 5000 * bot.SECTOR_RISK_PCT / 100 + 0.01
    why = {n["symbol"]: n["why"] for n in s["scan"]["notes"]}
    assert "most in one sector" in why["T3"] and "one per sector" in why["E2"]
