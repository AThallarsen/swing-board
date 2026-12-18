"""Numbers for judging a variant: per-trade stats with a confidence interval, account results against SPY
buy-and-hold, results by era, and the deflated Sharpe ratio (Bailey & Lopez de Prado) to discount the fact
that several variants were tried."""
import math
from statistics import NormalDist

ERAS = [("2007-01-01", "2010-12-31", "2007-10 (crisis)"), ("2011-01-01", "2015-12-31", "2011-15"),
        ("2016-01-01", "2019-12-31", "2016-19"), ("2020-01-01", "2022-12-31", "2020-22 (covid, bear)"),
        ("2023-01-01", "2024-12-31", "2023-24")]
N = NormalDist()


def trade_stats(trades: list[dict]) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0}
    r = [t["r"] for t in trades]
    ret = [t["ret"] * 100 for t in trades]
    mu = sum(r) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in r) / (n - 1)) if n > 1 else 0
    wins = [x for x in ret if x > 0]
    gross_w, gross_l = sum(x for x in ret if x > 0), -sum(x for x in ret if x < 0)
    return {"n": n, "winRate": round(len(wins) / n * 100, 1), "avgR": round(mu, 3),
            "ci95R": round(1.96 * sd / math.sqrt(n), 3) if n > 1 else None,
            "avgRetPct": round(sum(ret) / n, 3), "profitFactor": round(gross_w / gross_l, 2) if gross_l else None,
            "avgDays": round(sum(t["days"] for t in trades) / n, 1),
            "exits": {k: sum(1 for t in trades if t["reason"] == k) for k in ("stop", "target", "signal", "time")}}


def curve_stats(points: list[tuple]) -> dict:
    """points = [(day, equity, open_positions)]"""
    if len(points) < 2:
        return {}
    eq = [p[1] for p in points]
    rets = [eq[i] / eq[i - 1] - 1 for i in range(1, len(eq))]
    years = len(eq) / 252
    cagr = (eq[-1] / eq[0]) ** (1 / years) - 1 if eq[0] > 0 and eq[-1] > 0 else -1
    peak, mdd = eq[0], 0.0
    for x in eq:
        peak = max(peak, x)
        mdd = min(mdd, x / peak - 1)
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)) if len(rets) > 1 else 0
    sharpe = mu / sd * math.sqrt(252) if sd else 0
    exposure = sum(1 for p in points if p[2] > 0) / len(points)
    return {"start": points[0][0], "end": points[-1][0], "endValue": round(eq[-1], 2), "cagrPct": round(cagr * 100, 2),
            "maxDrawdownPct": round(mdd * 100, 2), "sharpe": round(sharpe, 2), "exposurePct": round(exposure * 100, 1),
            "mar": round(cagr / -mdd, 2) if mdd < 0 else None, "_rets": rets}


def buy_hold(spy: dict, start: str, end: str) -> dict:
    pts = [(d, c, 1) for d, c in zip(spy["d"], spy["c"]) if start <= d <= end]
    s = curve_stats(pts)
    s.pop("_rets", None)
    return s


def by_era(trades: list[dict]) -> list[dict]:
    out = []
    for a, b, label in ERAS:
        st = trade_stats([t for t in trades if a <= t["entryDay"] <= b])
        out.append({"era": label, **{k: st.get(k) for k in ("n", "avgR", "ci95R", "winRate", "avgRetPct")}})
    return out


def _moments(rets):
    n = len(rets)
    mu = sum(rets) / n
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (n - 1))
    if not sd:
        return mu, 0, 0, 3
    skew = sum(((r - mu) / sd) ** 3 for r in rets) / n
    kurt = sum(((r - mu) / sd) ** 4 for r in rets) / n
    return mu, sd, skew, kurt


def deflated_sharpe(rets: list[float], trial_sharpes: list[float]) -> float | None:
    """Probability that the true (per-period) Sharpe is above zero after allowing for the best of N trials."""
    if len(rets) < 30 or len(trial_sharpes) < 2:
        return None
    mu, sd, skew, kurt = _moments(rets)
    if not sd:
        return None
    sr = mu / sd
    n_trials = len(trial_sharpes)
    m = sum(trial_sharpes) / n_trials
    var = sum((s - m) ** 2 for s in trial_sharpes) / (n_trials - 1)
    emc = 0.5772156649
    sr0 = math.sqrt(var) * ((1 - emc) * N.inv_cdf(1 - 1 / n_trials) + emc * N.inv_cdf(1 - 1 / (n_trials * math.e)))
    denom = math.sqrt(max(1e-12, 1 - skew * sr + (kurt - 1) / 4 * sr ** 2))
    return round(N.cdf((sr - sr0) * math.sqrt(len(rets) - 1) / denom), 3)


def per_period_sharpe(rets: list[float]) -> float:
    if len(rets) < 2:
        return 0.0
    mu, sd, _, _ = _moments(rets)
    return mu / sd if sd else 0.0


def text(result: dict) -> str:
    """A plain-text table for the workflow log."""
    lines = [f"Backtest {result['window']['start']} to {result['window']['end']} ({result['data']['symbols']} stocks with data, "
             f"{result['data']['missing']} index members without Schwab data)", ""]
    bh = result["spy"]
    lines.append(f"SPY buy-and-hold: CAGR {bh.get('cagrPct')}%, max drawdown {bh.get('maxDrawdownPct')}%, Sharpe {bh.get('sharpe')}")
    lines.append("")
    hdr = f"{'variant':34} {'trades':>6} {'avgR':>6} {'±95%':>6} {'win%':>5} {'ret%':>6} | {'acct CAGR':>9} {'maxDD':>7} {'Sharpe':>6} {'DSR':>5} | holdout avgR (n)"
    lines.append(hdr)
    lines.append("-" * len(hdr))
    for v in result["variants"]:
        s, a, h = v["signals"], v["account"], v["holdout"]
        lines.append(f"{v['name'][:34]:34} {s.get('n', 0):>6} {s.get('avgR', 0):>6} {s.get('ci95R') or 0:>6} {s.get('winRate', 0):>5} "
                     f"{s.get('avgRetPct', 0):>6} | {a.get('cagrPct', 0):>8}% {a.get('maxDrawdownPct', 0):>6}% {a.get('sharpe', 0):>6} "
                     f"{v.get('dsr') if v.get('dsr') is not None else '-':>5} | {h.get('avgR')} ({h.get('n', 0)})")
    lines.append("")
    base = result["variants"][0]
    lines.append("Baseline by setup: " + "; ".join(f"{k} {s['n']} trades {s.get('avgR')}R" for k, s in base["bySetup"].items()))
    lines.append("Baseline by era:   " + "; ".join(f"{e['era']} {e['avgR']}R ({e['n']})" for e in base["eras"]))
    return "\n".join(lines)
