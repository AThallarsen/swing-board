"""Backtester: fills, exits and costs on hand-made bars, membership, overfitting math, and a small demo run."""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEMO_MODE"] = "1"

from backtest import data as bdata  # noqa: E402
from backtest import report, sim  # noqa: E402


def cols(bars):
    """bars = [(o, h, l, c)]"""
    return {"d": [f"2026-01-{i + 1:02d}" for i in range(len(bars))], "o": [b[0] for b in bars], "h": [b[1] for b in bars],
            "l": [b[2] for b in bars], "c": [b[3] for b in bars], "v": [1] * len(bars)}


SETUP = {"setup": "pullback", "entryLow": 99, "entryHigh": 101, "entry": 100, "stop": 96, "target": 108, "maxDays": 5}
FLAT_ATR = [1.0] * 20
MA5 = [100.0] * 20


def test_range_entry_fills_and_target():
    c = cols([(100, 100, 100, 100), (100.5, 102, 99.5, 101), (101, 109, 100, 108)])
    t = sim.play(c, MA5, FLAT_ATR, 0, SETUP, "bracket")
    assert t["reason"] == "target" and t["entry"] == pytest.approx(100.5 * 1.0004)
    assert t["exit"] == pytest.approx(108 * 0.9996) and t["days"] == 2


def test_missed_when_price_never_trades_in_the_range():
    c = cols([(100, 100, 100, 100), (104, 106, 103, 105)])
    assert sim.play(c, MA5, FLAT_ATR, 0, SETUP, "bracket") is None


def test_stop_counts_first_when_both_hit_and_gaps_fill_at_the_open():
    wide = [2.0] * 20  # trail = 101 - 2.5 x 2 = 96: not above the stop yet
    c = cols([(100, 100, 100, 100), (100, 101, 99.8, 100), (100, 110, 95, 100)])
    t = sim.play(c, MA5, wide, 0, SETUP, "bracket")
    assert t["reason"] == "stop" and t["exit"] == pytest.approx(96 * 0.9993 * 0.9996)
    c = cols([(100, 100, 100, 100), (100, 101, 99.8, 100), (90, 91, 89, 90)])
    t = sim.play(c, MA5, wide, 0, SETUP, "bracket")
    assert t["exit"] == pytest.approx(90 * 0.9993 * 0.9996) and t["r"] < -2  # the gap costs more than 1R


def test_time_limit_and_mean_reversion_exit():
    c = cols([(100, 100, 100, 100)] + [(100, 100.5, 99.5, 100)] * 6)
    t = sim.play(c, MA5, FLAT_ATR, 0, SETUP, "bracket")
    assert t["reason"] == "time" and t["days"] == 5
    ma5 = [101.0] * 3 + [100.0] * 4
    c = cols([(100, 100, 100, 100), (100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100), (100, 101, 99.5, 100.8)])
    t = sim.play(c, ma5, FLAT_ATR, 0, {**SETUP, "entryMode": "open"}, "mr")
    assert t["reason"] == "signal" and t["exitIdx"] == 3 and t["stop0"] == pytest.approx(100 - 3)


def test_variant_choice_rules():
    feats = {"down": True, "relvol": 2.0, "rsi2": True}
    base = sim.VARIANTS[0]
    quiet = next(v for v in sim.VARIANTS if v["quiet_dips"] and not v["rsi2"])
    assert sim.choose([SETUP], feats, base, "neutral")["setup"] == "pullback"
    assert sim.choose([SETUP], feats, quiet, "neutral") is None
    split = next(v for v in sim.VARIANTS if v["name"] == "trend setups off in weak markets")
    assert sim.choose([{**SETUP, "setup": "breakout"}], {}, split, "risk-off") is None
    allv = sim.VARIANTS[-1]
    assert sim.choose([], feats, allv, "neutral")["setup"] == "rsi2"


def test_membership_is_point_in_time():
    m = bdata.parse_membership("entity_id,symbol,opt_in,opt_out\nus:a,AAA,2010-01-01,2015-06-01\nus:a,AAA,2018-01-01,\n")
    assert bdata.member_on(m["AAA"], "2012-05-05") and not bdata.member_on(m["AAA"], "2016-01-01")
    assert bdata.member_on(m["AAA"], "2026-01-01")


def test_deflated_sharpe_discounts_many_trials():
    import random
    rnd = random.Random(3)
    good = [rnd.gauss(0.001, 0.01) for _ in range(2000)]
    assert report.deflated_sharpe(good, [0.1, 0.0, 0.02]) > 0.9
    noise = [rnd.gauss(0.0, 0.01) for _ in range(300)]
    assert report.deflated_sharpe(noise, [0.08, -0.05, 0.03, 0.06, -0.02]) < 0.5


def test_small_demo_run_produces_every_variant():
    import run_backtest as bt
    hist, members = bdata.demo_universe(n=12, years=3, seed=5)
    res = bt.run(hist, members, {}, start=hist["SPY"]["d"][260], log=lambda *_: None)
    assert [v["name"] for v in res["variants"]] == [v["name"] for v in sim.VARIANTS]
    base = res["variants"][0]
    assert base["signals"]["n"] > 0 and base["account"]["endValue"] > 0
    assert "Baseline by setup" in report.text(res)


def test_trailing_stop_rises_with_the_price():
    c = cols([(100, 100, 100, 100), (100, 101, 99.8, 100), (100, 104, 99.9, 103.5), (103, 103.2, 100.4, 101)])
    t = sim.play(c, MA5, FLAT_ATR, 0, SETUP, "bracket")
    assert t["reason"] == "stop" and t["exit"] > 101 * 0.99  # stopped near 104 - 2.5, well above the first 96
