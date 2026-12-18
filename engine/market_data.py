"""Daily price history and screener fundamentals for every engine in the hub.

Live mode reads Schwab's Market Data API; demo mode generates deterministic
sample series that share a common "market" factor, so beta, correlation and the
market-health engine behave realistically. Results are cached in memory.
"""
import asyncio
import hashlib
import json
import math
import random
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import config, demo_data, schwab_client as schwab

CACHE_TTL = 15 * 60
_cache: dict[str, tuple[float, list[dict]]] = {}
_sem = asyncio.Semaphore(6)  # stay well under Schwab's ~120 requests/minute

# The screener's universe: the S&P 500 plus Nasdaq-100 members outside it, with GICS sectors.
# A dated snapshot (index membership changes a few times a year); the UI shows its date.
_UNIVERSE = json.loads((Path(__file__).with_name("universe.json")).read_text())
UNIVERSE_AS_OF = _UNIVERSE["asOf"]
STOCKS: dict[str, dict] = _UNIVERSE["stocks"]
SCREEN_UNIVERSE = list(STOCKS)
SECTOR_ETF = {
    "Information Technology": "XLK", "Financials": "XLF", "Health Care": "XLV", "Energy": "XLE",
    "Industrials": "XLI", "Consumer Discretionary": "XLY", "Consumer Staples": "XLP", "Utilities": "XLU",
    "Materials": "XLB", "Real Estate": "XLRE", "Communication Services": "XLC",
}

# ETFs the market-health engine reads.
SECTOR_ETFS = ["XLK", "XLF", "XLV", "XLE", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC"]
MARKET_SYMBOLS = ["SPY", "QQQ", "IWM", "RSP", "HYG", "IEF", "$VIX", *SECTOR_ETFS]


# --------------------------------------------------------------------------- history

async def history(symbol: str) -> list[dict]:
    """About one year of daily closes: [{"t": epoch_ms, "close": float}, ...], oldest first."""
    hit = _cache.get(symbol)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    if config.DEMO_MODE:
        data = _demo_history(symbol)
    else:
        async with _sem:
            await _pace()
            data = await schwab.get_price_history(symbol, "1Y")
    _cache[symbol] = (time.time(), data)
    return data


_last_call = 0.0
_pace_lock = asyncio.Lock()
MIN_GAP = 0.55  # seconds between Schwab market-data calls: about 110 a minute, under Schwab's 120 limit


async def _pace():
    global _last_call
    async with _pace_lock:
        wait = _last_call + MIN_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = time.monotonic()


async def long_history(symbol: str) -> list[dict]:
    """About five years of weekly closes (live), used for back-testing sector rules.

    Demo mode returns the demo daily series; the back-test treats each point as one period either way.
    """
    key = "long:" + symbol
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 12 * 3600:
        return hit[1]
    if config.DEMO_MODE:
        data = _demo_history(symbol)
    else:
        async with _sem:
            await _pace()
            data = await schwab.get_price_history(symbol, "5Y")
    _cache[key] = (time.time(), data)
    return data


async def histories(symbols: list[str]) -> dict[str, list[dict]]:
    """Fetch many symbols concurrently. Symbols that fail are left out (and listed under '_errors')."""
    unique = list(dict.fromkeys(symbols))
    results = await asyncio.gather(*(history(s) for s in unique), return_exceptions=True)
    out, errors = {}, {}
    for sym, res in zip(unique, results):
        if isinstance(res, Exception):
            errors[sym] = str(res)[:120]
        elif res:
            out[sym] = res
    if errors:
        out["_errors"] = errors  # type: ignore[assignment]
    return out


def _seed(*parts) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def _business_days(n: int) -> list[int]:
    days, d = [], date.today()
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    return [int(datetime(x.year, x.month, x.day, 21, tzinfo=timezone.utc).timestamp() * 1000) for x in days]


_DEMO_N = 260
_market_returns: list[float] | None = None


def _market_factor() -> list[float]:
    global _market_returns
    if _market_returns is None:
        rnd = random.Random(_seed("market-factor"))
        # Calm uptrend with one sharp pullback, so drawdown and volatility have something to show.
        _market_returns = [
            rnd.gauss(0.0006, 0.009) + (-0.012 if 150 <= i < 158 else 0) + (0.004 if 158 <= i < 170 else 0)
            for i in range(_DEMO_N)
        ]
    return _market_returns


_DEMO_PROFILE = {  # beta to the market factor, idiosyncratic daily vol
    "SPY": (1.0, 0.0015), "RSP": (0.95, 0.003), "QQQ": (1.25, 0.004), "IWM": (1.2, 0.007),
    "HYG": (0.25, 0.002), "IEF": (-0.1, 0.003), "XLU": (0.45, 0.008), "XLP": (0.5, 0.006),
    "XLE": (0.8, 0.013), "XLK": (1.3, 0.006), "NVDA": (1.9, 0.022), "VTI": (1.0, 0.002),
    "SCHD": (0.75, 0.005),
}


def _demo_history(symbol: str) -> list[dict]:
    times = _business_days(_DEMO_N)
    mkt = _market_factor()
    if symbol == "$VIX":
        rnd, v, out = random.Random(_seed(symbol)), 15.0, []
        for t, r in zip(times, mkt):
            v = max(10.0, v + 0.15 * (15.5 - v) - 180 * (r - 0.0005) + rnd.gauss(0, 0.6))
            out.append({"t": t, "close": round(v, 2)})
        return out
    rnd = random.Random(_seed("demo", symbol))
    beta, idio = _DEMO_PROFILE.get(symbol, (0.7 + rnd.random() * 0.8, 0.008 + rnd.random() * 0.012))
    drift = rnd.gauss(0.0002, 0.0004)
    level, closes = 1.0, []
    for r in mkt:
        level *= 1 + drift + beta * r + rnd.gauss(0, idio)
        closes.append(level)
    end = demo_data.quotes([symbol])[symbol]["last"] if symbol in demo_data.KNOWN else _demo_fundamentals(symbol)["price"]
    scale = end / closes[-1]
    bar = random.Random(_seed("bars", symbol))  # separate stream: closes stay the same as before
    base = 2_000_000 + bar.random() * 20_000_000
    out = []
    for t, c in zip(times, closes):
        c = c * scale
        out.append({"t": t, "close": round(c, 2), "high": round(c * (1 + bar.random() * 0.015), 2),
                    "low": round(c * (1 - bar.random() * 0.015), 2), "volume": int(base * (0.6 + bar.random() * 0.8))})
    return out


# --------------------------------------------------------------------------- screener data

async def fundamentals(symbols: list[str]) -> dict[str, dict]:
    """Quote + basic fundamentals per symbol (P/E, EPS, dividend yield, 52-week range...)."""
    if config.DEMO_MODE:
        return {s: _demo_fundamentals(s) for s in symbols}
    out: dict[str, dict] = {}
    for i in range(0, len(symbols), 50):
        batch = symbols[i:i + 50]
        await _pace()
        out.update(await schwab.get_fundamentals(batch))
        try:
            await _pace()
            extra = await schwab.get_instrument_fundamentals(batch)
        except schwab.SchwabAPIError:
            extra = {}  # the quote fields above still work without these
        for sym, row in extra.items():
            if sym in out:
                out[sym].update({k: v for k, v in row.items() if v is not None})
    for sym, row in out.items():
        if sym in STOCKS:
            row["sector"] = STOCKS[sym]["sector"]
            row["description"] = row.get("description") or STOCKS[sym]["name"]
    return out


def _demo_fundamentals(symbol: str) -> dict:
    rnd = random.Random(_seed("fund", symbol))
    q = demo_data.quotes([symbol])[symbol] if symbol in demo_data.KNOWN else None
    price = q["last"] if q else round(20 + rnd.random() * 480, 2)
    low52, high52 = price * (0.6 + rnd.random() * 0.3), price * (1.02 + rnd.random() * 0.35)
    pe = round(8 + rnd.random() * 55, 1) if rnd.random() > 0.07 else None
    info = STOCKS.get(symbol, {})
    return {
        "symbol": symbol, "description": q["description"] if q else info.get("name", f"{symbol} (demo)"),
        "sector": info.get("sector"),
        "price": price, "changePct": round(rnd.gauss(0, 1.4), 2),
        "peRatio": pe, "eps": round(price / pe, 2) if pe else None,
        "divYield": round(max(0.0, rnd.gauss(1.2, 1.1)), 2),
        "high52": round(high52, 2), "low52": round(low52, 2),
        "pctFromHigh52": round((price / high52 - 1) * 100, 1),
        "marketCapB": round(30 + rnd.random() * 2500, 0),
        "beta": round(0.6 + rnd.random() * 1.2, 2),
        "volume": int(2e6 + rnd.random() * 6e7),
        "pegRatio": round(0.5 + rnd.random() * 3, 2), "pbRatio": round(1 + rnd.random() * 12, 1),
        "grossMarginPct": round(20 + rnd.random() * 60, 1), "operatingMarginPct": round(5 + rnd.random() * 35, 1),
        "netMarginPct": round(2 + rnd.random() * 28, 1), "roePct": round(rnd.gauss(18, 12), 1),
        "debtToEquity": round(rnd.random() * 2.5, 2), "revenueGrowthPct": round(rnd.gauss(8, 10), 1),
        "epsGrowthPct": round(rnd.gauss(10, 20), 1),
    }


def log_returns(series: list[dict]) -> list[float]:
    closes = [p["close"] for p in series]
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
