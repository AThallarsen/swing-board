"""Swing Board: encryption, rules, grading and a full demo build. No network, no Schwab account."""
import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEMO_MODE"] = "1"

from engine import crypto, pipeline, storage, swing  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_store():
    storage.load({})
    yield


def test_state_and_site_encryption_round_trip():
    key = base64.b64encode(os.urandom(32)).decode()
    blob = crypto.encrypt_state({"a": 1}, key)
    assert crypto.decrypt_state(blob, key) == {"a": 1} and b'"a"' not in blob
    pw = "Xk7#pQ2-mVr9-Lz4w-Ty8e-Hb3n-Jc6s"  # a password-manager password works too
    assert crypto.decrypt_state(crypto.encrypt_state({"b": 2}, pw), pw) == {"b": 2}
    env = crypto.encrypt_site({"value": 4766.62}, "correct horse")
    assert "4766" not in json.dumps(env)
    assert crypto.decrypt_site(env, "correct horse") == {"value": 4766.62}
    with pytest.raises(Exception):
        crypto.decrypt_site(env, "wrong")


def chart(**kw):
    base = {"available": True, "price": 100.0, "atr14": 2.0, "sma20": 99.0, "sma50": 96.0, "sma200": 90.0, "trend": "uptrend",
            "rsi14": 45.0, "signals": [], "signalScore": 1, "suggestedStop": 95.0}
    base.update(kw)
    base["signals"] = [{"key": k, "label": pipeline.SIGNALS[k][0], "bullish": pipeline.SIGNALS[k][1]} for k in base["signals"]]
    return base


def test_setups_have_stop_target_and_size_from_the_risk_budget():
    rules = swing.DEFAULT_RULES
    s = swing.detect(chart(signals=["uptrend", "pullback"]), rules)
    assert [x["setup"] for x in s] == ["pullback"]
    p = s[0]
    assert p["stop"] == round(p["entry"] - 2.0 * 2.0, 2) and p["target"] == round(p["entry"] + 2.0 * p["riskPerShare"], 2)
    budget = swing.risk_budget("neutral", 4800)
    assert budget["riskDollars"] == 48.0 and swing.risk_budget("risk-off", 4800)["riskDollars"] == 24.0
    sz = swing.size(p, budget, 4800, 25)
    assert sz["riskDollars"] <= 48 and sz["cost"] <= 4800 * 0.25 + p["entry"]
    # overbought or distribution blocks new entries
    assert swing.detect(chart(signals=["uptrend", "pullback", "overbought"]), rules) == []
    # a bounce only counts above the 200-day
    assert swing.detect(chart(price=85.0, signals=["oversold_bounce"]), rules) == []


def bars(closes, t0=1_700_000_000_000):
    return [{"t": t0 + i * 86_400_000, "close": c, "high": c * 1.01, "low": c * 0.99} for i, c in enumerate(closes)]


def test_outcome_in_r_target_stop_time_and_missed():
    s = {"t": 1_700_000_000_000, "entryLow": 99, "entryHigh": 101, "entry": 100, "stop": 96, "target": 108, "maxDays": 5}
    assert swing.outcome(bars([100, 100, 104, 109]), s)["status"] == "target"
    assert swing.outcome(bars([100, 100, 95]), s)["r"] == -1.0
    t = swing.outcome(bars([100, 100, 101, 102, 101, 102, 103]), s)
    assert t["status"] == "time" and 0 < t["r"] < 2
    assert swing.outcome(bars([100, 120, 121, 122, 123]), s)["status"] == "missed"
    assert swing.outcome(bars([100, 100]), s) is None  # still open


def test_every_holding_gets_a_rule_and_stops_only_move_up():
    rules = swing.DEFAULT_RULES
    positions = [{"symbol": "AAA", "quantity": 10, "price": 100, "avgPrice": 90, "marketValue": 1000, "weight": 30},
                 {"symbol": "BBB", "quantity": 5, "price": 50, "avgPrice": 60, "marketValue": 250, "weight": 10}]
    charts = {"AAA": chart(), "BBB": chart(price=50.0, atr14=1.0, sma200=60.0, suggestedStop=46.0, trend="downtrend", signals=["downtrend", "below_200"])}
    tracks = swing.update_tracks(positions, charts, rules, "2026-12-14")
    assert tracks["AAA"]["stop"] == 95.0  # 100 - 2.5 x 2
    charts["AAA"] = chart(price=90.0)
    positions[0]["price"] = 90
    tracks = swing.update_tracks(positions, charts, rules, "2026-12-15")
    assert tracks["AAA"]["stop"] == 95.0  # didn't move down
    inputs = [{"symbol": "AAA", "weightPct": 30}, {"symbol": "BBB", "weightPct": 10}]
    plan = {p["symbol"]: p for p in swing.plan_holdings(inputs, positions, charts, tracks, [], rules, "neutral", "2026-12-15")}
    assert plan["AAA"]["action"] == "sell" and "stop" in plan["AAA"]["why"][0]
    assert plan["BBB"]["action"] == "sell" and "200-day" in plan["BBB"]["why"][0]
    # sold: lands in the journal
    swing.update_tracks(positions[1:], charts, rules, "2026-12-16")
    assert [j["symbol"] for j in storage.list_docs("journal")] == ["AAA"]


def test_demo_build_writes_only_encrypted_data(tmp_path):
    shutil.rmtree(ROOT / ".state", ignore_errors=True)
    env = {**os.environ, "DEMO_MODE": "1", "SITE_PASSPHRASE": "pw", "STATE_KEY": base64.b64encode(os.urandom(32)).decode()}
    for mode in ("full", "quick", "grade"):
        r = subprocess.run([sys.executable, "build.py", "--mode", mode], cwd=ROOT, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    site = ROOT / "site"
    data = json.loads((site / "data.enc.json").read_text())
    d = crypto.decrypt_site(data, "pw")
    assert d["portfolio"]["totals"]["value"] > 0 and d["plan"] and d["week"]["picks"]
    assert str(int(d["portfolio"]["totals"]["value"])) not in (site / "data.enc.json").read_text()
    assert not (site / "state.enc").read_bytes().startswith(b"{")  # state is encrypted too
    assert (site / "login.html").exists() and (site / "index.html").exists()


def test_refuses_to_publish_without_a_passphrase():
    shutil.rmtree(ROOT / ".state", ignore_errors=True)
    env = {k: v for k, v in os.environ.items() if k not in ("SITE_PASSPHRASE",)}
    env.update(DEMO_MODE="", SCHWAB_APP_KEY="k", SCHWAB_APP_SECRET="s", STATE_KEY=base64.b64encode(os.urandom(32)).decode())
    r = subprocess.run([sys.executable, "build.py", "--mode", "quick"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "SITE_PASSPHRASE" in (r.stderr + r.stdout)


def test_unencrypted_demo_state_left_from_before_the_secrets_is_ignored():
    state = ROOT / ".state"
    shutil.rmtree(state, ignore_errors=True)
    state.mkdir()
    (state / "state.enc").write_text('{"meta": {}}')
    env = {**os.environ, "DEMO_MODE": "1", "SITE_PASSPHRASE": "pw", "STATE_KEY": base64.b64encode(os.urandom(32)).decode()}
    r = subprocess.run([sys.executable, "build.py", "--mode", "quick"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "starting fresh" in r.stdout


def test_live_setups_check_the_price_now():
    from engine import swing as sw
    base = {"entryLow": 99.0, "entryHigh": 101.0, "stop": 95.0}
    setups = [{**base, "symbol": "UP"}, {**base, "symbol": "IN"}, {**base, "symbol": "LOW"}, {**base, "symbol": "OFF"}]
    quotes = {"UP": {"price": 106.0}, "IN": {"last": 100.0}, "LOW": {"price": 97.0}, "OFF": {"price": 94.0}}
    out = sw.live_setups(setups, quotes)
    assert [(s["symbol"], s["zone"]) for s in out] == [("IN", "in"), ("LOW", "below"), ("UP", "above")]  # OFF: under its stop
    assert out[2]["abovePct"] == 5.0


def test_full_analysis_runs_at_931():
    import build
    from datetime import datetime
    from engine import storage
    storage.put("meta", {"date": "x"}, "last_full")
    storage.put("meta", {"lastFull": "2026-12-21"}, "runs")
    et = build.ET
    assert build.pick_mode(datetime(2026, 12, 22, 9, 30, tzinfo=et)) == "quick"
    assert build.pick_mode(datetime(2026, 12, 22, 9, 31, tzinfo=et)) == "full"
    storage.put("meta", {"lastFull": "2026-12-22"}, "runs")
    assert build.pick_mode(datetime(2026, 12, 22, 10, 1, tzinfo=et)) == "quick"
