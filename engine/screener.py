"""Runs screens (filters written by you or by Claude) over the screener universe.

The universe is the S&P 500 plus Nasdaq-100 members outside it (see universe.json).
Price-history metrics (returns, trend, volatility) are computed once per day and saved,
so a restart doesn't re-download ~520 price histories; quotes and fundamentals refresh
every 15 minutes.
"""
import asyncio
import math
import time
from datetime import datetime
from statistics import mean
from zoneinfo import ZoneInfo

from . import market_data, storage

ET = ZoneInfo("America/New_York")
SNAPSHOT_TTL = 15 * 60
_snapshot: tuple[float, dict] | None = None
_build_lock = asyncio.Lock()

SECTORS = list(market_data.SECTOR_ETF)

FIELDS = {
    "price": "Last price, USD", "changePct": "Today's change, %",
    "marketCapB": "Market value, $ billions",
    "peRatio": "Price / earnings (trailing)", "pegRatio": "P/E divided by earnings growth",
    "pbRatio": "Price / book value", "eps": "Earnings per share (trailing), USD",
    "divYield": "Dividend yield, %",
    "grossMarginPct": "Gross margin, % (trailing 12 months)", "operatingMarginPct": "Operating margin, %",
    "netMarginPct": "Net profit margin, %", "roePct": "Return on equity, %",
    "debtToEquity": "Total debt / equity", "revenueGrowthPct": "Revenue growth, % (trailing 12 months vs prior)",
    "epsGrowthPct": "EPS growth, % (trailing 12 months vs prior)",
    "pctFromHigh52": "% below the 52-week high (negative number; -10 means 10% below)",
    "return1MPct": "1-month price return, %", "return3MPct": "3-month price return, %",
    "return6MPct": "6-month price return, %", "return1YPct": "1-year price return, %",
    "vsSector3MPct": "3-month return minus its sector ETF's, % points (relative strength)",
    "vsMa50Pct": "% above (+) or below (-) the 50-day average",
    "vsMa200Pct": "% above (+) or below (-) the 200-day average",
    "volatilityPct": "Annualized volatility, %", "beta": "Beta vs the market",
    "volume": "Today's share volume",
}
OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b}


def _ret(closes: list[float], n: int):
    return round((closes[-1] / closes[-1 - n] - 1) * 100, 1) if len(closes) > n and closes[-1 - n] else None


def price_metrics(closes: list[float]) -> dict:
    if len(closes) < 60:
        return {}
    daily = [b / a - 1 for a, b in zip(closes[-253:], closes[-252:]) if a]
    m = mean(daily)
    out = {"return1MPct": _ret(closes, 21), "return3MPct": _ret(closes, 63), "return6MPct": _ret(closes, 126),
           "return1YPct": round((closes[-1] / closes[0] - 1) * 100, 1) if len(closes) > 200 else None,
           "vsMa50Pct": round((closes[-1] / mean(closes[-50:]) - 1) * 100, 1),
           "vsMa200Pct": round((closes[-1] / mean(closes[-200:]) - 1) * 100, 1) if len(closes) >= 200 else None,
           "volatilityPct": round(math.sqrt(sum((d - m) ** 2 for d in daily) / (len(daily) - 1) * 252) * 100, 1)}
    return {k: v for k, v in out.items() if v is not None}


async def daily_metrics() -> dict:
    """Return-and-trend metrics for every stock and sector ETF, computed once per trading day and saved."""
    day = datetime.now(ET).date().isoformat()
    saved = storage.get("universe_metrics", day)
    if saved and len(saved.get("rows", {})) >= len(market_data.SCREEN_UNIVERSE) * 0.9:
        return saved
    syms = market_data.SCREEN_UNIVERSE + list(market_data.SECTOR_ETF.values())
    hist = await market_data.histories(syms)
    errors = hist.pop("_errors", {})
    rows = {s: price_metrics([p["close"] for p in hist[s]]) for s in syms if s in hist}
    for s in market_data.SCREEN_UNIVERSE:
        etf = market_data.SECTOR_ETF.get(market_data.STOCKS[s]["sector"])
        a, b = rows.get(s, {}).get("return3MPct"), rows.get(etf, {}).get("return3MPct")
        if a is not None and b is not None:
            rows[s]["vsSector3MPct"] = round(a - b, 1)
    doc = storage.put("universe_metrics", {"rows": rows, "errors": errors}, day)
    for old in storage.list_docs("universe_metrics", limit=20)[3:]:  # keep a few days
        storage.delete("universe_metrics", old["id"])
    return doc


async def universe_snapshot() -> dict:
    """Quote fundamentals + daily price metrics + sector for every stock in the universe."""
    global _snapshot
    if _snapshot and time.time() - _snapshot[0] < SNAPSHOT_TTL:
        return _snapshot[1]
    async with _build_lock:  # one build at a time; others wait and reuse it
        if _snapshot and time.time() - _snapshot[0] < SNAPSHOT_TTL:
            return _snapshot[1]
        syms = market_data.SCREEN_UNIVERSE
        metrics = await daily_metrics()
        funds = await market_data.fundamentals(syms)
        rows = {}
        for s in syms:
            info = market_data.STOCKS[s]
            row = {"symbol": s, "description": info["name"], **(funds.get(s) or {}), **metrics["rows"].get(s, {})}
            row["sector"] = info["sector"]
            rows[s] = row
        snap = {"asOf": time.time() * 1000, "rows": rows, "errors": metrics.get("errors", {}), "universe": syms,
                "universeAsOf": market_data.UNIVERSE_AS_OF}
        _snapshot = (time.time(), snap)
        return snap


async def run(filters: list[dict], sort_field: str, descending: bool = True, sectors: list[str] | None = None) -> dict:
    snap = await universe_snapshot()
    sectors = [s for s in (sectors or []) if s in SECTORS]
    passed, incomplete = [], []
    for sym, row in snap["rows"].items():
        if sectors and row.get("sector") not in sectors:
            continue
        reasons, ok, missing = [], True, []
        for f in filters:
            v = row.get(f["field"])
            if v is None:
                missing.append(f["field"])
                ok = False
                continue
            if not OPS[f["op"]](v, f["value"]):
                ok = False
                break
            # "Barely met": within 10% of the threshold (relative), so the owner can see marginal passes.
            margin = abs(v - f["value"]) / (abs(f["value"]) or 1)
            reasons.append({"field": f["field"], "value": v, "barely": margin < 0.10})
        if ok:
            passed.append({**row, "reasons": reasons})
        elif missing and len(missing) + len(reasons) == len(filters):
            incomplete.append({"symbol": sym, "missing": missing})
    passed.sort(key=lambda r: (r.get(sort_field) is None, -(r.get(sort_field) or 0) if descending else (r.get(sort_field) or 0)))
    return {
        "asOf": snap["asOf"], "universeSize": len(snap["universe"]), "universeAsOf": snap.get("universeAsOf"),
        "sectors": sectors, "results": passed, "count": len(passed),
        "incomplete": incomplete,  # would need data we don't have to decide
        "dataErrors": snap["errors"],
    }
