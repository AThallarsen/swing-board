"""Backtest the live rules and the proposed changes on ~20 years of daily data.

    python run_backtest.py --demo            # synthetic data, no Schwab (checks the machinery)
    python run_backtest.py                   # Schwab history + historical index membership (GitHub Actions)

Design: research/train on 2007-2024, keep 2025 onward as a holdout nobody tuned on. Every variant is reported
per trade (with a 95% interval), as a $1,000 auto-trader account against SPY buy-and-hold, by era, and with a
deflated Sharpe ratio that discounts for having tried several variants. A change is worth adopting only if it
beats the baseline in most eras, in the holdout, and with enough trades for the difference to be real.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

from backtest import data as bdata
from backtest import report, signals, sim
from engine import market_data, swing

HOLDOUT_START = "2025-01-01"
TRAIN_START = "2007-06-01"
_HIST: dict = {}


def _work(sym: str):
    return sym, signals.symbol_events(_HIST[sym], swing.DEFAULT_RULES)


def precompute(hist: dict, log=print) -> dict:
    global _HIST
    _HIST = hist
    syms = [s for s in hist if not s.startswith("_") and len(hist[s]["c"]) > signals.WINDOW + 5]
    out, t0 = {}, time.time()
    workers = max(1, min(8, os.cpu_count() or 1))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for k, (sym, ev) in enumerate(ex.map(_work, syms, chunksize=4)):
            out[sym] = ev
            if (k + 1) % 100 == 0:
                log(f"signals: {k + 1}/{len(syms)} stocks ({time.time() - t0:.0f}s)")
    return out


def run(hist: dict, membership: dict, sectors: dict, start: str = TRAIN_START, log=print) -> dict:
    spy = hist["SPY"]
    reg_list = sim.regimes(spy)
    regime = dict(zip(spy["d"], reg_list))
    ev = precompute({k: v for k, v in hist.items() if k != "SPY"}, log)
    data = {"_regime": regime}
    for sym, e in ev.items():
        spans = membership.get(sym) or []
        data[sym] = {"cols": hist[sym], **e, "sector": sectors.get(sym),
                     "member": (lambda spans: (lambda day: bdata.member_on(spans, day)))(spans)}
    days = [d for d in spy["d"] if d >= start]
    end = days[-1]
    results, trial_sharpes = [], []
    for v in sim.VARIANTS:
        t0 = time.time()
        trades = sim.variant_trades(data, v, start)
        closes = {}
        for t in trades:
            if t["symbol"] not in closes:
                c = hist[t["symbol"]]
                closes[t["symbol"]] = dict(zip(c["d"], c["c"]))
        acct = sim.portfolio(trades, days, closes, regime)
        cs = report.curve_stats(acct["equity"])
        rets = cs.pop("_rets", [])
        trial_sharpes.append(report.per_period_sharpe(rets))
        train = [t for t in trades if t["entryDay"] < HOLDOUT_START]
        hold = [t for t in trades if t["entryDay"] >= HOLDOUT_START]
        results.append({"name": v["name"], "signals": report.trade_stats(train), "holdout": report.trade_stats(hold),
                        "account": cs, "accountTrades": len(acct["trades"]), "eras": report.by_era(train),
                        "bySetup": {k: report.trade_stats([t for t in train if t["setup"] == k])
                                    for k in sorted({t["setup"] for t in trades})},
                        "_rets": rets})
        log(f"variant '{v['name']}': {len(trades)} trades, {time.time() - t0:.0f}s")
    for r in results:
        r["dsr"] = report.deflated_sharpe(r.pop("_rets"), trial_sharpes)
    with_data = [s for s in membership if s in hist]
    return {"window": {"start": days[0], "end": end, "holdoutStart": HOLDOUT_START},
            "data": {"symbols": len(ev), "missing": len([s for s in membership if s not in hist]),
                     "membersWithData": len(with_data)},
            "spy": report.buy_hold(spy, days[0], end), "variants": results, "at": time.time(),
            "notes": ["Regime is a stand-in from SPY trend and volatility (the live market-health score can't be rebuilt for the past).",
                      "Baseline ranking uses price momentum and chart score (the live ranking's fundamentals have no history).",
                      "Earnings rules can't be tested yet: no free history of earnings dates is wired in.",
                      "Index members Schwab has no data for (mostly delisted) are missing: some survivorship bias remains."]}


async def load_real(log=print) -> tuple[dict, dict, dict]:
    import build
    from engine import schwab_client
    build.load_state()
    if not schwab_client.auth_status().get("connected"):
        sys.exit("backtest: Schwab login needed")
    membership = bdata.load_membership()
    log(f"membership: {len(membership)} tickers have been in the S&P 500 or Nasdaq-100 since 2006")
    hist = bdata.load_cache()
    want = sorted(set(membership) | {"SPY"})
    if hist and all(s in hist or s in hist.get("_missing", []) for s in want):
        log("history: from cache")
    else:
        hist = await bdata.fetch_history(want, log)
        bdata.save_cache(hist)
        (bdata.CACHE / "fresh").write_text("1")  # tells the workflow to save the new download
    sectors = {s: v.get("sector") for s, v in market_data.STOCKS.items()}
    return hist, membership, sectors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    if args.demo:
        hist, membership = bdata.demo_universe()
        sectors = {s: f"sector{int(s[1:]) % 8}" for s in membership}
        result = run(hist, membership, sectors, start=hist["SPY"]["d"][300])
    else:
        hist, membership, sectors = asyncio.run(load_real())
        result = run(hist, membership, sectors)
    print(report.text(result))
    if args.out:
        with open(args.out, "w") as f:
            json.dump(result, f)
    return result


if __name__ == "__main__":
    main()
