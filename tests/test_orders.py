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


def test_margin_account_is_never_used():
    res, br, _ = run(buy(accountId="h-margin"))
    assert res["status"] == "rejected" and "margin" in res["message"] and not br.placed


def test_buy_limits():
    assert "settled cash" in run(buy(qty=30))[0]["message"]                  # 30 x 50.5 > 1000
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


def test_phone_view_only_lists_cash_accounts_and_leaves_the_bots_cash_alone():
    s = {"live": True, "accountId": "h-cash", "positions": {"ABC": {"qty": 5}}, "pending": {}, "cash": 300.0, "unsettled": []}
    v = orders.phone_view([CASH, MARGIN], s, {"recent": []})
    assert [a["id"] for a in v["accounts"]] == ["h-cash"]
    assert v["accounts"][0]["held"]["ABC"]["qty"] == 15 and v["accounts"][0]["cash"] == 700.0


def test_bot_refuses_a_margin_account():
    s = bot.state() if False else {"enabled": False, "live": False, "accountId": None, "start": None, "positions": {},
                                   "pending": {}, "control": {"ts": 0}, "log": [], "paused": None, "cash": 0, "unsettled": []}
    bot.apply_control(s, {"ts": time.time(), "accountId": "h-margin"}, [CASH, MARGIN], {})
    assert s["accountId"] is None and "margin" in s["log"][0]["text"]
    bot.apply_control(s, {"ts": time.time() + 1, "accountId": "h-cash"}, [CASH, MARGIN], {})
    assert s["accountId"] == "h-cash"
