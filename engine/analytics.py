"""Portfolio risk analytics and the what-if simulator (pure Python, no AI).

All figures look back one year using the portfolio's *current* holdings, i.e.
"how would today's portfolio have behaved over the past year". That is stated
in every response so it is never mistaken for your actual historical returns.
"""
import math
from statistics import mean

from . import market_data

BENCHMARKS = ["SPY", "QQQ"]
TRADING_DAYS = 252


def _aligned_returns(hist: dict[str, list[dict]], symbols: list[str]) -> tuple[list[int], dict[str, list[float]]]:
    """Daily simple returns on the dates every symbol has in common."""
    common = None
    for s in symbols:
        ts = {p["t"] // 86_400_000 for p in hist[s]}  # by calendar day
        common = ts if common is None else common & ts
    days = sorted(common or [])
    rets = {}
    for s in symbols:
        by_day = {p["t"] // 86_400_000: p["close"] for p in hist[s]}
        closes = [by_day[d] for d in days]
        rets[s] = [b / a - 1 for a, b in zip(closes, closes[1:])]
    return days[1:], rets


def _cov(a: list[float], b: list[float]) -> float:
    ma, mb = mean(a), mean(b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (len(a) - 1)


def _max_drawdown(rets: list[float]) -> tuple[float, list[float]]:
    level, peak, worst, curve = 1.0, 1.0, 0.0, []
    for r in rets:
        level *= 1 + r
        peak = max(peak, level)
        dd = level / peak - 1
        worst = min(worst, dd)
        curve.append(dd)
    return worst, curve


def _growth(rets: list[float]) -> list[float]:
    level, out = 100.0, []
    for r in rets:
        level *= 1 + r
        out.append(level)
    return out


def _clusters(symbols: list[str], corr: dict, weights: dict, threshold: float = 0.7) -> list[dict]:
    """Groups of holdings that move together (pairwise correlation >= threshold)."""
    parent = {s: s for s in symbols}

    def find(s):
        while parent[s] != s:
            parent[s] = parent[parent[s]]
            s = parent[s]
        return s

    for i, a in enumerate(symbols):
        for b in symbols[i + 1:]:
            if corr[a][b] >= threshold:
                parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for s in symbols:
        groups.setdefault(find(s), []).append(s)
    return sorted(
        ({"symbols": g, "weight": round(sum(weights[s] for s in g) * 100, 1)} for g in groups.values() if len(g) > 1),
        key=lambda c: -c["weight"],
    )


def _downsample(days: list[int], *series: list[float], every: int = 5) -> list[dict]:
    idx = list(range(0, len(days), every))
    if idx and idx[-1] != len(days) - 1:
        idx.append(len(days) - 1)
    return [{"t": days[i] * 86_400_000, **{f"s{k}": round(s[i], 4) for k, s in enumerate(series)}} for i in idx]


async def analyze(holdings: list[dict], cash: float) -> dict:
    """holdings: [{"symbol", "marketValue", "assetType"?}]. Returns risk metrics and chart series."""
    holdings = [h for h in holdings if h.get("marketValue") and h.get("symbol")]
    total = sum(h["marketValue"] for h in holdings) + (cash or 0)
    if not holdings or total <= 0:
        return {"empty": True}

    hist = await market_data.histories([h["symbol"] for h in holdings] + BENCHMARKS)
    errors = hist.pop("_errors", {})
    usable = [h for h in holdings if h["symbol"] in hist and len(hist[h["symbol"]]) > 60]
    missing = [h["symbol"] for h in holdings if h not in usable]
    if not usable or any(b not in hist for b in BENCHMARKS):
        return {"empty": True, "missing": missing, "errors": errors}

    syms = [h["symbol"] for h in usable]
    days, rets = _aligned_returns(hist, syms + BENCHMARKS)
    weights = {h["symbol"]: h["marketValue"] / total for h in usable}  # cash earns ~0 here
    port = [sum(weights[s] * rets[s][i] for s in syms) for i in range(len(days))]
    spy, qqq = rets["SPY"], rets["QQQ"]

    var_p = _cov(port, port)
    vol = math.sqrt(var_p * TRADING_DAYS)
    beta = _cov(port, spy) / _cov(spy, spy)
    mdd, dd_curve = _max_drawdown(port)

    # Correlation + each holding's share of total portfolio risk.
    stdev = {s: math.sqrt(_cov(rets[s], rets[s])) for s in syms}
    corr = {a: {b: (_cov(rets[a], rets[b]) / (stdev[a] * stdev[b]) if stdev[a] and stdev[b] else 0) for b in syms} for a in syms}
    risk = []
    for s in syms:
        marginal = sum(weights[t] * _cov(rets[s], rets[t]) for t in syms)
        risk.append({
            "symbol": s,
            "weight": round(weights[s] * 100, 1),
            "riskShare": round(weights[s] * marginal / var_p * 100, 1) if var_p else 0,
            "beta": round(_cov(rets[s], spy) / _cov(spy, spy), 2),
            "vol": round(stdev[s] * math.sqrt(TRADING_DAYS) * 100, 1),
        })
    risk.sort(key=lambda r: -r["riskShare"])

    by_type: dict[str, float] = {}
    for h in holdings:
        kind = {"EQUITY": "Stocks", "COLLECTIVE_INVESTMENT": "ETFs & funds", "MUTUAL_FUND": "ETFs & funds",
                "OPTION": "Options", "FIXED_INCOME": "Bonds"}.get(h.get("assetType") or "", "Other")
        by_type[kind] = by_type.get(kind, 0) + h["marketValue"]
    if cash:
        by_type["Cash"] = by_type.get("Cash", 0) + cash

    top_corr = sorted(syms, key=lambda s: -weights[s])[:10]
    growth_p, growth_spy, growth_qqq = _growth(port), _growth(spy), _growth(qqq)
    return {
        "basis": "Today's holdings and weights, applied to the past year of daily prices.",
        "asOf": days[-1] * 86_400_000,
        "days": len(days),
        "metrics": {
            "annualVolPct": round(vol * 100, 1),
            "beta": round(beta, 2),
            "maxDrawdownPct": round(mdd * 100, 1),
            "return1YPct": round(growth_p[-1] - 100, 1),
            "spy1YPct": round(growth_spy[-1] - 100, 1),
            "qqq1YPct": round(growth_qqq[-1] - 100, 1),
            "largestPositionPct": round(max(weights.values()) * 100, 1),
            "top5Pct": round(sum(sorted(weights.values(), reverse=True)[:5]) * 100, 1),
            "cashPct": round((cash or 0) / total * 100, 1),
        },
        "allocation": [{"label": k, "value": round(v, 2), "pct": round(v / total * 100, 1)}
                       for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])],
        "risk": risk,
        "correlation": {"symbols": top_corr, "matrix": [[round(corr[a][b], 2) for b in top_corr] for a in top_corr]},
        "clusters": _clusters(syms, corr, weights),
        "performance": _downsample(days, growth_p, growth_spy, growth_qqq),  # s0 portfolio, s1 SPY, s2 QQQ
        "drawdown": _downsample(days, [d * 100 for d in dd_curve]),
        "missing": missing,
    }


async def what_if(holdings: list[dict], cash: float, add_cash: float = 0, buys: dict | None = None,
                  sells: dict | None = None) -> dict:
    """Simulate new money and/or trades, then compare risk before and after.

    buys:  {"SYMBOL": dollars}  - funded first from add_cash, then from existing cash
    sells: {"SYMBOL": fraction 0..1 of the position}
    """
    buys, sells = buys or {}, sells or {}
    before = await analyze(holdings, cash)
    after_h = {h["symbol"]: dict(h) for h in holdings}
    new_cash = (cash or 0) + (add_cash or 0)
    notes = []
    for sym, frac in sells.items():
        if sym not in after_h:
            notes.append(f"{sym}: not held, sell ignored.")
            continue
        frac = max(0.0, min(1.0, float(frac)))
        proceeds = after_h[sym]["marketValue"] * frac
        after_h[sym]["marketValue"] -= proceeds
        new_cash += proceeds
    spend = sum(max(0.0, float(v)) for v in buys.values())
    if spend > new_cash + 0.01:
        notes.append(f"Buys total ${spend:,.0f} but only ${new_cash:,.0f} is available; buys scaled down to fit.")
        scale = new_cash / spend if spend else 0
        buys = {k: float(v) * scale for k, v in buys.items()}
        spend = new_cash
    for sym, dollars in buys.items():
        sym = sym.upper()
        if sym in after_h:
            after_h[sym]["marketValue"] += dollars
        else:
            after_h[sym] = {"symbol": sym, "marketValue": dollars, "assetType": "EQUITY"}
    new_cash -= spend
    after = await analyze([h for h in after_h.values() if h["marketValue"] > 0.5], new_cash)

    def weights(a):
        return {r["symbol"]: r["weight"] for r in a.get("risk", [])}

    wb, wa = weights(before), weights(after)
    changes = [{"symbol": s, "before": wb.get(s, 0), "after": wa.get(s, 0)}
               for s in sorted(set(wb) | set(wa), key=lambda s: -wa.get(s, 0))]
    return {
        "before": before.get("metrics"), "after": after.get("metrics"),
        "weights": changes, "clustersAfter": after.get("clusters", []),
        "cashAfter": round(new_cash, 2), "notes": notes,
        "basis": before.get("basis"),
    }
