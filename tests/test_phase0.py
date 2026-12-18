"""Guardrails and daily collection: earnings blackout, kill switch, sector cap, order pre-check, option features."""
import asyncio
import os
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEMO_MODE"] = "1"

from engine import bot, collected, schwab_client, storage  # noqa: E402
from tests.test_bot import ACCT, RULES, SETUP, at, run, started  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_store():
    storage.load({})
    yield


def step(s, day, quotes, setups, earnings=None, hh=11, acct=ACCT):
    return asyncio.run(bot.step(s, bot.PaperBroker(quotes, day), at(day, hh), acct, quotes, setups, {}, "neutral",
                                set(), RULES, earnings or {}))


def test_no_new_buy_when_earnings_fall_inside_the_trade():
    s = started()
    step(s, "2026-12-14", {"XYZ": {"price": 50.0}}, [SETUP], {"XYZ": {"date": "2026-12-22", "time": "after-hours"}})
    assert not s["pending"]
    step(s, "2026-12-14", {"XYZ": {"price": 50.0}}, [SETUP], {"XYZ": {"date": "2027-02-20"}})
    assert s["pending"]


def test_sells_before_a_confirmed_report_but_not_on_an_estimate():
    s = started()
    run(s, "2026-12-14", 50.0)
    run(s, "2026-12-14", 49.9, hh=12)
    q = {"XYZ": {"price": 51.0}}
    step(s, "2026-12-15", q, [], {"XYZ": {"date": "2026-12-16", "estimated": True}})
    assert not s["positions"]["XYZ"].get("closing")
    step(s, "2026-12-15", q, [], {"XYZ": {"date": "2026-12-16", "time": "pre-market"}})
    assert s["positions"]["XYZ"]["closeReason"] == "earnings"
    step(s, "2026-12-15", q, [], hh=12)
    assert s["closed"][0]["reason"] == "earnings"


def test_kill_switch_stops_new_buys_after_a_10pct_drop():
    s = started(500)
    s["cash"] = 440.0  # lost $60 = 12% from the $500 peak
    step(s, "2026-12-14", {"XYZ": {"price": 50.0}}, [SETUP])
    assert not s["enabled"] and "fell 10%" in s["paused"] and not s["pending"]


def test_one_trade_per_sector():
    s = started(1000)
    a = {**SETUP, "sector": "Tech"}
    b = {**SETUP, "symbol": "ABC", "sector": "Tech"}
    c = {**SETUP, "symbol": "DEF", "sector": "Energy"}
    q = {"XYZ": {"price": 50.0}, "ABC": {"price": 50.0}, "DEF": {"price": 50.0}}
    step(s, "2026-12-14", q, [a, b, c])
    assert sorted(p["symbol"] for p in s["pending"].values()) == ["DEF", "XYZ"]


def test_margin_call_blocks_new_buys():
    s = started()
    acct = {**ACCT, "trading": {**ACCT["trading"], "inCall": True}}
    step(s, "2026-12-14", {"XYZ": {"price": 50.0}}, [SETUP], acct=acct)
    assert not s["pending"] and "margin call" in s["log"][0]["text"]


def test_real_buys_need_schwabs_order_check(monkeypatch):
    sent = []

    async def preview(acct, body):
        return ["Not enough settled funds"]

    async def place(acct, body):
        sent.append(body)
        return "1"

    monkeypatch.setattr(schwab_client, "preview_order", preview)
    monkeypatch.setattr(schwab_client, "place_order", place)
    b = bot.SchwabBroker("h")
    with pytest.raises(RuntimeError, match="rejected"):
        asyncio.run(b.place(bot.bracket("XYZ", 1, 50, 46, 58), entry=True))
    assert not sent

    async def broken(acct, body):
        raise schwab_client.SchwabAPIError(503, "down")

    monkeypatch.setattr(schwab_client, "preview_order", broken)
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(b.place(bot.bracket("XYZ", 1, 50, 46, 58), entry=True))
    assert asyncio.run(b.place(bot.exit_pair("XYZ", 1, 46, 58))) == "1"  # protection still goes out


def chain():
    def c(kind, strike, dte, iv, delta, bid, ask, vol, oi):
        return {"putCall": kind, "strikePrice": strike, "daysToExpiration": dte, "volatility": iv, "delta": delta,
                "bid": bid, "ask": ask, "totalVolume": vol, "openInterest": oi}
    calls = {"2027-01-02:7": {"100.0": [c("CALL", 100, 7, 30, 0.5, 2.0, 2.2, 100, 1000)]},
             "2027-01-30:35": {"100.0": [c("CALL", 100, 35, 28, 0.5, 4.0, 4.2, 50, 800)],
                               "80.0": [c("CALL", 80, 35, 7805, 0.99, 20, 21, 1, 10)]}}
    puts = {"2027-01-02:7": {"100.0": [c("PUT", 100, 7, 32, -0.5, 2.1, 2.3, 120, 900)]},
            "2027-01-30:35": {"100.0": [c("PUT", 100, 35, 30, -0.5, 4.1, 4.3, 60, 700)],
                              "90.0": [c("PUT", 90, 35, 36, -0.24, 1.0, 1.1, 40, 500)]}}
    return {"underlyingPrice": 100.0, "callExpDateMap": calls, "putExpDateMap": puts}


def test_option_features_from_one_chain():
    f = collected.option_features(chain())
    assert f["ivFront"] == 31.0 and f["iv30"] == 29.0           # garbage 7805 IV ignored
    assert f["cpSpread"] == -2.0 and f["putSkew"] == 8.0        # 36 - 28
    assert f["impliedMovePct"] == 4.3 and f["frontDays"] == 7   # (2.1 + 2.2) / 100
    assert f["pcVolume"] == pytest.approx(220 / 151, abs=0.001)
    assert len(collected.pack(f)) == len(collected.OPTION_FIELDS)


def test_earnings_estimates_and_merge():
    est = collected.estimated_earnings({"AAA": "2026-10-28", "BBB": "bad"}, date(2026, 12, 18))
    assert est["AAA"]["estimate"] == "2027-01-27" and est["AAA"]["date"] == "2027-01-20" and est["AAA"]["estimated"]
    m = collected.merged_earnings({"AAA": {"date": "2027-01-29", "time": "after-hours"}}, est)
    assert m["AAA"] == {"date": "2027-01-29", "time": "after-hours"}


def test_collected_file_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(collected, "PATH", tmp_path / "c.enc")
    monkeypatch.setattr(collected.config, "STATE_KEY", "a-long-random-password-for-the-test-123")
    d = collected.empty()
    d["days"]["2026-12-18"] = {"opts": {"XYZ": [1, 2]}}
    collected.save(d)
    assert b"XYZ" not in (tmp_path / "c.enc").read_bytes()
    assert collected.load()["days"]["2026-12-18"]["opts"]["XYZ"] == [1, 2]
    assert collected.summary(collected.load())["snapshotDays"] == 1
