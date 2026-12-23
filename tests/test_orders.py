"""The app's Buy / Sell / Trim buttons: hard rules checked server-side."""
import asyncio
import time
from datetime import datetime

import pytest

from engine import bot, orders, schwab_client, swing

ET = swing.ET
OPEN = datetime(2026, 12, 21, 11, 0, tzinfo=ET)       # Monday 11 am
CASH = {"id": "h-cash", "name": "Individual ••••1111 (cash)", "type": "CASH",
        "positions": [{"symbol": "ABC", "quantity": 20, "avgPrice": 40.0, "assetType": "EQUITY"}],
        "trading": {"type": "CASH", "cashForTrading": 1000.0, "closingOnly": False}}
MARGIN = {**CASH, "id": "h-margin", "name": "Margin ••••2222", "type": "MARGIN", "trading": {**CASH["trading"], "type": "MARGIN"}}
BOT_OFF = {"live": False, "accountId": None, "positions": {}, "pending": {}, "cash": 0}


class FakeBroker:
    def __init__(self):
        self.placed, self.cancelled = [], []

    async def place(self, body, entry=False):
        self.placed.append(body)
        return str(100 + len(self.placed))

    async def cancel(self, oid):
        self.cancelled.append(oid)

    async def market_open(self, day):
        return True


@pytest.fixture(autouse=True)
def fake_schwab(monkeypatch):
    async def quotes(syms):
        return {s: {"last": 50.0} for s in syms}

    async def acct_orders(h, days=60):
        return [{"orderId": 9, "orderStrategyType": "OCO", "status": "WORKING", "childOrderStrategies": [
            {"orderId": 10, "orderStrategyType": "SINGLE", "status": "WORKING",
             "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "ABC"}}]},
            {"orderId": 11, "orderStrategyType": "SINGLE", "status": "WORKING",
             "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "ABC"}}]}]},
            {"orderId": 12, "orderStrategyType": "SINGLE", "status": "WORKING",
             "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "OTHER"}}]}]

    monkeypatch.setattr(schwab_client, "get_quotes", quotes)
    monkeypatch.setattr(schwab_client, "get_account_orders", acct_orders)


def run(cmd, accts=(CASH, MARGIN), s=BOT_OFF, now=OPEN, rec=None):
    rec = rec if rec is not None else {"done": [], "recent": []}
    br = FakeBroker()
    res = asyncio.run(orders.execute(cmd, list(accts), s, rec, now, broker=br))
    return res, br, rec


def buy(**kw):
    return {"kind": "buy", "id": kw.pop("id", f"id-{time.time()}"), "ts": time.time(), "symbol": "XYZ", "qty": 10,
            "accountId": "h-cash", "limit": 50.5, "stop": 47.0, "target": 57.0, **kw}


def test_buy_places_a_bracket_in_the_cash_account():
    res, br, rec = run(buy())
    assert res["status"] == "placed"
    body = br.placed[0]
    assert body["orderStrategyType"] == "TRIGGER" and body["price"] == "50.50" and body["duration"] == "DAY"
    oco = body["childOrderStrategies"][0]["childOrderStrategies"]
    assert {c["orderType"] for c in oco} == {"LIMIT", "STOP"}
    assert rec["done"] == [res["id"]]
    assert body["specialInstruction"] == "ALL_OR_NONE"
    assert "specialInstruction" not in bot.bracket("XYZ", 1, 50.5, 47.0, 57.0)   # Schwab refuses all-or-none on 1 share


def test_margin_account_spends_only_real_cash():
    poor = {**MARGIN, "trading": {**MARGIN["trading"], "cashForTrading": 0.0}}   # negative cash = borrowed: nothing to spend
    res, br, _ = run(buy(accountId="h-margin"), accts=(poor,))
    assert res["status"] == "rejected" and "never borrows" in res["message"] and not br.placed
    res, br, _ = run(buy(accountId="h-margin"))
    assert res["status"] == "placed"


def test_open_buy_orders_reduce_cash_to_spend():
    raw = [{"orderStrategyType": "TRIGGER", "status": "WORKING", "quantity": 10, "filledQuantity": 0, "price": "30.00",
            "orderLegCollection": [{"instruction": "BUY"}], "childOrderStrategies": [
                {"orderStrategyType": "OCO", "childOrderStrategies": [
                    {"orderStrategyType": "SINGLE", "status": "AWAITING_PARENT_ORDER", "quantity": 10, "price": "40.00",
                     "orderLegCollection": [{"instruction": "SELL"}]}]}]},
           {"orderStrategyType": "SINGLE", "status": "FILLED", "quantity": 5, "price": "10.00", "orderLegCollection": [{"instruction": "BUY"}]}]
    assert orders.open_buy_value(raw) == 300.0


def test_buy_limits():
    assert "Not enough cash" in run(buy(qty=30))[0]["message"]                  # 30 x 50.5 > 1000
    assert "3%" in run(buy(limit=52.0, stop=48.0, target=60.0))[0]["message"]  # stale: > 3% above 50
    assert "stop" in run(buy(stop=51.0))[0]["message"]


def test_closed_market_replay_and_expiry():
    assert "closed" in run(buy(), now=datetime(2026, 12, 21, 17, 0, tzinfo=ET))[0]["message"]
    rec = {"done": ["same"], "recent": []}
    assert "already" in run(buy(id="same"), rec=rec)[0]["message"]
    assert "expired" in run(buy(ts=time.time() - 3600))[0]["message"]


def test_sell_cancels_open_exits_then_sells_at_a_limit():
    res, br, _ = run({"kind": "sell", "id": "s1", "ts": time.time(), "symbol": "ABC", "qty": 20, "accountId": "h-cash"})
    assert res["status"] == "placed"
    assert br.cancelled == ["10", "11"]                       # only ABC's stop + target, not OTHER's
    assert br.placed[0]["orderType"] == "LIMIT" and br.placed[0]["price"] == "49.85"


def test_trim_sells_half_and_stops_the_rest():
    res, br, _ = run({"kind": "trim", "id": "t1", "ts": time.time(), "symbol": "ABC", "qty": 10, "accountId": "h-cash",
                      "stop": 40.0, "planStop": 45.0})
    assert res["status"] == "placed" and len(br.placed) == 2
    stop = br.placed[1]
    assert stop["orderType"] == "STOP" and stop["stopPrice"] == "40.00" and stop["orderLegCollection"][0]["quantity"] == 10


def test_cannot_sell_more_than_held_or_the_bots_shares():
    assert "hold 20" in run({"kind": "sell", "id": "s2", "ts": time.time(), "symbol": "ABC", "qty": 25, "accountId": "h-cash"})[0]["message"]
    s = {"live": True, "accountId": "h-cash", "positions": {"ABC": {"qty": 20}}, "pending": {}, "cash": 0}
    res, br, _ = run({"kind": "sell", "id": "s3", "ts": time.time(), "symbol": "ABC", "qty": 5, "accountId": "h-cash"}, s=s)
    assert res["status"] == "rejected" and not br.placed


def test_phone_view_lists_cash_accounts_first_and_leaves_the_bots_cash_alone():
    s = {"live": True, "accountId": "h-cash", "positions": {"ABC": {"qty": 5}}, "pending": {}, "cash": 300.0, "unsettled": []}
    v = orders.phone_view([MARGIN, CASH], s, {"recent": []})
    assert [a["id"] for a in v["accounts"]] == ["h-cash", "h-margin"]        # cash account first
    assert v["accounts"][0]["held"]["ABC"]["qty"] == 15 and v["accounts"][0]["cash"] == 700.0


def test_bot_default_account():
    assert bot.default_account([CASH, MARGIN]) == "h-cash"      # the one cash account
    assert bot.default_account([MARGIN]) == "h-margin"          # your only account (cash-only spending)
    assert bot.default_account([MARGIN, {**MARGIN, "id": "m2"}]) is None   # two margin accounts: you pick


def _protect(monkeypatch, stuck=False, **kw):
    br = FakeBroker()
    base = [{"orderId": 10, "orderStrategyType": "SINGLE", "status": "WORKING", "orderType": "STOP", "stopPrice": 44.0,
             "quantity": 20, "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "ABC"}}]}]

    async def acct_orders(h, days=60):
        return [o for o in base if stuck or str(o["orderId"]) not in br.cancelled]

    monkeypatch.setattr(schwab_client, "get_account_orders", acct_orders)
    accts = [{**CASH, "trading": {**CASH["trading"], "sellOrders": orders.sell_orders(base)}}]
    cmd = {"kind": "protect", "id": f"p-{time.time()}", "ts": time.time(), "symbol": "ABC", "qty": 20, "accountId": "h-cash",
           "stop": 46.0, "target": 58.0, **kw}
    rec = {"done": [], "recent": []}
    res = asyncio.run(orders.execute(cmd, accts, BOT_OFF, rec, kw.pop("now", OPEN), broker=br))
    return res, br


def test_sell_orders_summary():
    raw = [{"orderId": 1, "orderStrategyType": "OCO", "status": "WORKING", "childOrderStrategies": [
        {"orderStrategyType": "SINGLE", "status": "WORKING", "orderType": "STOP", "stopPrice": 44.0, "quantity": 20,
         "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "ABC"}}]},
        {"orderStrategyType": "SINGLE", "status": "WORKING", "orderType": "LIMIT", "price": 60.0, "quantity": 20,
         "orderLegCollection": [{"instruction": "SELL", "instrument": {"symbol": "ABC"}}]}]}]
    assert orders.sell_orders(raw)["ABC"] == {"stop": 44.0, "target": 60.0, "stopQty": 20, "trailing": False}


def test_update_sell_orders_cancels_old_then_places_new_pair(monkeypatch):
    res, br = _protect(monkeypatch)
    assert res["status"] == "placed", res
    assert br.cancelled == ["10"]
    body = br.placed[0]
    assert body["orderStrategyType"] == "OCO"
    legs = {c["orderType"]: c for c in body["childOrderStrategies"]}
    assert legs["STOP"]["stopPrice"] == "46.00" and legs["LIMIT"]["price"] == "58.00"


def test_update_sell_orders_works_after_hours_and_without_target(monkeypatch):
    res, br = _protect(monkeypatch, target=None, now=datetime(2026, 12, 21, 19, 0, tzinfo=ET))
    assert res["status"] == "placed" and br.placed[0]["orderType"] == "STOP"


def test_update_sell_orders_never_stacks_if_cancel_not_confirmed(monkeypatch):
    async def no_wait(_):
        return None
    monkeypatch.setattr(orders.asyncio, "sleep", no_wait)
    res, br = _protect(monkeypatch, stuck=True)
    assert res["status"] == "error" and not br.placed


def test_update_sell_orders_refuses_stop_above_price(monkeypatch):
    res, br = _protect(monkeypatch, stop=50.0)
    assert res["status"] == "rejected" and "sell it instead" in res["message"] and not br.placed
