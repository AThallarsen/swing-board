"""Sector board: how the 11 S&P sector ETFs are trending versus the S&P 500.

Python computes every number. A weighted "sector score" ranks the sectors; its weights
are a rule that Claude may propose to change in the weekly review, but a change is only
applied if it beats the current weights when replayed over past prices (back-test), on
both the older and the more recent half of the history.
"""
import time
from statistics import mean, pstdev

from . import market_data, storage

WEIGHT_KEYS = {
    "rs1M": "1-month return vs S&P 500",
    "rs3M": "3-month return vs S&P 500",
    "rs6M": "6-month return vs S&P 500",
    "trend": "Price vs its long-term (200-day) average",
}
DEFAULT_WEIGHTS = {"rs1M": 0.2, "rs3M": 0.4, "rs6M": 0.3, "trend": 0.1}
TOP_N = 3  # the back-test holds the top 3 sectors


def normalize(weights: dict) -> dict:
    w = {k: max(0.0, float(weights.get(k, 0) or 0)) for k in WEIGHT_KEYS}
    total = sum(w.values())
    if total <= 0:
        raise ValueError("at least one weight must be positive")
    return {k: round(v / total, 3) for k, v in w.items()}


def active_formula() -> dict:
    for f in storage.list_docs("sector_formula", limit=50):
        if f.get("active"):
            return f
    return {"id": "default", "version": 1, "weights": DEFAULT_WEIGHTS, "author": "app", "note": "Starting weights"}


def save_formula(weights: dict, note: str, author: str, evidence: dict | None = None) -> dict:
    weights = normalize(weights)
    versions = storage.list_docs("sector_formula", limit=50)
    for v in versions:
        if v.get("active"):
            storage.put("sector_formula", {**v, "active": False}, v["id"])
    n = max([v.get("version", 1) for v in versions] + [1]) + 1
    return storage.put("sector_formula", {"version": n, "weights": weights, "note": note, "author": author,
                                          "evidence": evidence, "active": True})


def activate(formula_id: str) -> dict:
    if formula_id == "default":
        for v in storage.list_docs("sector_formula", limit=50):
            if v.get("active"):
                storage.put("sector_formula", {**v, "active": False}, v["id"])
        return active_formula()
    target = storage.get("sector_formula", formula_id)
    if not target:
        raise KeyError(formula_id)
    for v in storage.list_docs("sector_formula", limit=50):
        if v.get("active") and v["id"] != formula_id:
            storage.put("sector_formula", {**v, "active": False}, v["id"])
    return storage.put("sector_formula", {**target, "active": True}, formula_id)


# --------------------------------------------------------------------------- scoring

def _ret(closes, n):
    return (closes[-1] / closes[-1 - n] - 1) * 100 if len(closes) > n and closes[-1 - n] else None


def _components(closes: list[float], spy: list[float], bars: dict) -> dict | None:
    """Raw inputs for one sector at the last point of `closes` (aligned with `spy`)."""
    out = {}
    for key, n in (("rs1M", bars["1M"]), ("rs3M", bars["3M"]), ("rs6M", bars["6M"])):
        a, b = _ret(closes, n), _ret(spy, n)
        if a is None or b is None:
            return None
        out[key] = a - b
    window = closes[-bars["trend"]:]
    if len(window) < bars["trend"]:
        return None
    out["trend"] = (closes[-1] / mean(window) - 1) * 100
    return out


def _scores(raw: dict[str, dict], weights: dict) -> dict[str, float]:
    """Weighted sum of each component's z-score across sectors, so components on different scales are comparable."""
    scores = {s: 0.0 for s in raw}
    for key, w in weights.items():
        vals = [r[key] for r in raw.values()]
        mu, sd = mean(vals), pstdev(vals) or 1.0
        for s, r in raw.items():
            scores[s] += w * (r[key] - mu) / sd
    return scores


DAILY_BARS = {"1M": 21, "3M": 63, "6M": 126, "trend": 200}


async def board() -> dict:
    """Today's sector table, ranked by the active sector score."""
    syms = list(market_data.SECTOR_ETF.values()) + ["SPY"]
    hist = await market_data.histories(syms)
    hist.pop("_errors", None)
    spy = [p["close"] for p in hist.get("SPY", [])]
    formula = active_formula()
    raw, rows = {}, []
    for sector, etf in market_data.SECTOR_ETF.items():
        closes = [p["close"] for p in hist.get(etf, [])]
        n = min(len(closes), len(spy))
        comp = _components(closes[-n:], spy[-n:], DAILY_BARS) if n > 130 else None
        if comp:
            raw[sector] = comp
    scores = _scores(raw, formula["weights"]) if len(raw) >= 3 else {}
    for sector, etf in market_data.SECTOR_ETF.items():
        closes = [p["close"] for p in hist.get(etf, [])]
        rows.append({
            "sector": sector, "etf": etf, "score": round(scores[sector], 2) if sector in scores else None,
            "return1MPct": round(_ret(closes, 21), 1) if _ret(closes, 21) is not None else None,
            "return3MPct": round(_ret(closes, 63), 1) if _ret(closes, 63) is not None else None,
            "vsSpy3MPct": round(raw[sector]["rs3M"], 1) if sector in raw else None,
            "vsMa200Pct": round(raw[sector]["trend"], 1) if sector in raw else None,
        })
    rows.sort(key=lambda r: (r["score"] is None, -(r["score"] or 0)))
    for i, r in enumerate(rows):
        r["rank"] = i + 1 if r["score"] is not None else None
    return {"asOf": time.time() * 1000, "sectors": rows, "formula": {k: formula.get(k) for k in ("id", "version", "weights", "note", "author")},
            "weightLabels": WEIGHT_KEYS}


# --------------------------------------------------------------------------- back-test

# Long history is weekly in live mode (about 5 years): 4 weeks ≈ 1 month, 40 weeks ≈ 200 days.
LONG_BARS = {"1M": 4, "3M": 13, "6M": 26, "trend": 40}
HOLD = 4  # re-pick the top sectors every 4 bars (about monthly)


async def _long_series() -> tuple[dict[str, list[float]], list[float]]:
    out = {}
    for sector, etf in market_data.SECTOR_ETF.items():
        out[sector] = [p["close"] for p in await market_data.long_history(etf)]
    spy = [p["close"] for p in await market_data.long_history("SPY")]
    n = min([len(spy)] + [len(v) for v in out.values()])
    return {s: v[-n:] for s, v in out.items()}, spy[-n:]


def _replay(series: dict[str, list[float]], spy: list[float], weights: dict) -> list[float]:
    """Each period: hold the top-scoring sectors for HOLD bars; record their return minus SPY's, in %."""
    start = max(LONG_BARS.values()) + 1
    excess = []
    for t in range(start, len(spy) - HOLD, HOLD):
        raw = {}
        for s, closes in series.items():
            c = _components(closes[:t + 1], spy[:t + 1], LONG_BARS)
            if c:
                raw[s] = c
        if len(raw) < TOP_N + 2:
            continue
        sc = _scores(raw, weights)
        top = sorted(sc, key=sc.get, reverse=True)[:TOP_N]
        fwd = mean(series[s][t + HOLD] / series[s][t] - 1 for s in top)
        excess.append((fwd - (spy[t + HOLD] / spy[t] - 1)) * 100)
    return excess


def _summary(xs: list[float]) -> dict:
    return {"periods": len(xs), "avgExcessPct": round(mean(xs), 2) if xs else None,
            "hitRate": round(sum(x > 0 for x in xs) / len(xs) * 100) if xs else None}


async def backtest(weights: dict) -> dict:
    series, spy = await _long_series()
    xs = _replay(series, spy, normalize(weights))
    half = len(xs) // 2
    return {"all": _summary(xs), "older": _summary(xs[:half]), "recent": _summary(xs[half:]),
            "holdBars": HOLD, "topN": TOP_N}


MIN_PERIODS = 12


async def test_change(new_weights: dict) -> dict:
    """Compare proposed weights with the active ones on past prices. Passes only if better on both halves."""
    current = active_formula()["weights"]
    cur, new = await backtest(current), await backtest(new_weights)
    enough = (cur["all"]["periods"] or 0) >= MIN_PERIODS
    better = enough and all(
        new[h]["avgExcessPct"] is not None and cur[h]["avgExcessPct"] is not None
        and new[h]["avgExcessPct"] > cur[h]["avgExcessPct"] for h in ("older", "recent"))
    return {"passed": bool(better), "enoughHistory": enough, "current": cur, "proposed": new,
            "currentWeights": current, "proposedWeights": normalize(new_weights)}
