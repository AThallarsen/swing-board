"""Backtest data: who was in the S&P 500 / Nasdaq-100 on each date, and ~20 years of Schwab daily bars.

Membership comes from the MIT-licensed unliftedq/index-constitution dataset (entry and exit dates per ticker
since 2006), so a stock is only traded while it was really in an index: no picking today's winners in hindsight.
Schwab has no data for many delisted tickers, so some survivorship bias remains; the report counts it.
"""
import asyncio
import csv
import gzip
import io
import json
import math
import random
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from engine import config, market_data, pipeline, schwab_client

MEMBERSHIP_URLS = {
    "sp500": "https://raw.githubusercontent.com/unliftedq/index-constitution/main/history/sp500.csv",
    "nasdaq100": "https://raw.githubusercontent.com/unliftedq/index-constitution/main/history/nasdaq100.csv",
}
CACHE = config.ROOT / ".bt"


# --------------------------------------------------------------------------- membership

def parse_membership(text: str) -> dict[str, list[tuple[str, str | None]]]:
    out: dict[str, list] = {}
    for row in csv.DictReader(io.StringIO(text)):
        sym = (row.get("symbol") or "").strip().upper()
        if sym:
            out.setdefault(sym, []).append((row["opt_in"], row.get("opt_out") or None))
    return out


def load_membership() -> dict[str, list[tuple[str, str | None]]]:
    merged: dict[str, list] = {}
    for url in MEMBERSHIP_URLS.values():
        with urllib.request.urlopen(url, timeout=60) as r:
            for sym, spans in parse_membership(r.read().decode()).items():
                merged.setdefault(sym, []).extend(spans)
    return merged


def member_on(spans: list[tuple[str, str | None]], day: str) -> bool:
    return any(a <= day and (b is None or day < b) for a, b in spans)


# --------------------------------------------------------------------------- history

def _bars_from_candles(candles: list[dict]) -> dict:
    """Compact columns: d (YYYY-MM-DD), o, h, l, c, v."""
    cols = {"d": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    for k in candles:
        if not k.get("close") or not k.get("open"):
            continue
        d = datetime.fromtimestamp(k["datetime"] / 1000, pipeline.ET).date().isoformat()
        if cols["d"] and d <= cols["d"][-1]:
            continue
        cols["d"].append(d)
        for key, src in (("o", "open"), ("h", "high"), ("l", "low"), ("c", "close")):
            cols[key].append(round(float(k[src]), 4))
        cols["v"].append(int(k.get("volume") or 0))
    return cols


async def fetch_history(symbols: list[str], log=print) -> dict[str, dict]:
    """20 years of daily bars per symbol from Schwab (about 110 calls a minute). Missing symbols are left out."""
    out, missing = {}, []
    for i, sym in enumerate(symbols):
        got = None
        for alias in dict.fromkeys([sym, sym.replace(".", "/"), sym.replace(".", "")]):
            try:
                await market_data._pace()
                data = await schwab_client._get(f"{config.MARKET_BASE}/pricehistory",
                                                {"symbol": alias, **schwab_client.PRICE_RANGES["20Y"]})
                candles = (data or {}).get("candles") or []
                if len(candles) > 60:
                    got = _bars_from_candles(candles)
                    break
            except Exception:
                continue
        if got:
            out[sym] = got
        else:
            missing.append(sym)
        if (i + 1) % 100 == 0:
            log(f"history: {i + 1}/{len(symbols)} ({len(missing)} without data)")
    out["_missing"] = missing  # type: ignore[assignment]
    return out


def save_cache(hist: dict, name: str = "hist.json.gz") -> None:
    CACHE.mkdir(exist_ok=True)
    (CACHE / name).write_bytes(gzip.compress(json.dumps(hist, separators=(",", ":")).encode(), compresslevel=6))


def load_cache(name: str = "hist.json.gz") -> dict | None:
    p = CACHE / name
    if not p.exists():
        return None
    return json.loads(gzip.decompress(p.read_bytes()))


# --------------------------------------------------------------------------- demo data (tests, no Schwab)

def demo_universe(n: int = 60, years: int = 8, seed: int = 1) -> tuple[dict, dict]:
    """Synthetic but realistic-ish daily bars (a shared market factor with bull/bear phases, stock betas, fat-ish
    tails, volume) plus membership with some stocks joining and leaving."""
    rnd = random.Random(seed)
    days, d = [], date(2026, 12, 18) - timedelta(days=int(years * 365.25))
    while d <= date(2026, 12, 18):
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    mkt, vol = [], 0.01
    for i in range(len(days)):
        phase = math.sin(i / 260)  # slow cycles of good and bad markets
        vol = max(0.005, min(0.04, vol + 0.05 * (0.011 - 0.004 * phase - vol) + rnd.gauss(0, 0.0015)))
        mkt.append(rnd.gauss(0.0004 + 0.0003 * phase, vol))
    hist, members = {}, {}
    syms = ["SPY"] + [f"S{i:03d}" for i in range(n)]
    for s in syms:
        beta = 1.0 if s == "SPY" else 0.6 + rnd.random() * 0.9
        idio = 0.0 if s == "SPY" else 0.008 + rnd.random() * 0.012
        drift = 0.0 if s == "SPY" else rnd.gauss(0.0001, 0.0003)
        px, cols = 20 + rnd.random() * 200, {"d": [], "o": [], "h": [], "l": [], "c": [], "v": []}
        for day, m in zip(days, mkt):
            r = drift + beta * m + rnd.gauss(0, idio) * (2.5 if rnd.random() < 0.02 else 1)
            o = px * (1 + rnd.gauss(0, 0.004))
            c = px * (1 + r)
            h, lo = max(o, c) * (1 + abs(rnd.gauss(0, 0.006))), min(o, c) * (1 - abs(rnd.gauss(0, 0.006)))
            cols["d"].append(day)
            for k, v in (("o", o), ("h", h), ("l", lo), ("c", c)):
                cols[k].append(round(v, 4))
            cols["v"].append(int(1e6 * (1 + abs(r) * 40) * (0.7 + rnd.random() * 0.6)))
            px = c
        hist[s] = cols
        if s != "SPY":
            start = days[0] if rnd.random() < 0.8 else days[rnd.randrange(300, len(days) // 2)]
            end = None if rnd.random() < 0.85 else days[rnd.randrange(len(days) // 2, len(days) - 10)]
            members[s] = [(start, end)]
    return hist, members
