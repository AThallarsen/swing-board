"""The weekly pipeline: market grade -> sectors -> stocks -> chart read -> ranked list.

Python computes every number here. Claude judges (in Monday's deep run) and the Friday review
tunes the rules. How it fits together:

1. The market grade (market_health) sets a *regime*: risk-on, neutral, cautious or risk-off,
   plus whether the grade is improving or weakening. The regime doesn't mean "buy" or "don't
   buy". It picks which stock traits to favor, through the *playbook*: per regime, a weight for
   each factor (momentum, relative strength, trend, nearness to the 52-week high, quality,
   growth, value, low volatility).
2. Sectors: Monday's market analysis rates the 11 sectors from the sector board, the grade,
   the economy and the news. Its overweights are the week's sectors, topped up from the board.
3. Stocks: every stock in those sectors gets a factor score with this regime's weights. The
   best ~50 get a chart read: trend, moving averages, RSI, MACD, breakouts, pullbacks, tight
   bases, volume, support and a stop level.
4. Claude researches those ~50 (news, chart read, fundamentals) and ranks its top 25 from the
   strongest buy down to hold. Holds go to the watchlist. The list stays fixed until next Monday.
5. Every pick is graded at Friday's close against the S&P 500. Each Monday Python also logs
   every stock's factor values, so the playbook can be re-tested on real past weeks.

The playbook is a versioned rule. The Friday review may propose new weights. They're applied
only if they beat the current ones on past prices (about 5 years of weekly bars, on both the
older and the recent half) and, once enough weeks are logged, on the logged weeks too.
"""
import asyncio
import json
import math
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import market_data, market_health, screener, sectors, storage

ET = ZoneInfo("America/New_York")


def mean(xs) -> float:
    """Plain float mean (statistics.mean is exact but ~20x slower, and the back-test calls it a million times)."""
    xs = list(xs)
    return sum(xs) / len(xs)


def pstdev(xs) -> float:
    xs = list(xs)
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))

FACTORS = {
    "momentum": "6- and 3-month price return",
    "relStrength": "3-month return vs its sector",
    "trend": "Price vs its 50- and 200-day averages",
    "nearHigh": "Closeness to the 52-week high",
    "quality": "Return on equity, operating margin, low debt",
    "growth": "Revenue and earnings growth",
    "value": "Low P/E and PEG (cheapness)",
    "lowVol": "Low volatility and beta",
}
PRICE_FACTORS = ["momentum", "relStrength", "trend", "nearHigh", "lowVol"]  # testable on past prices
REGIMES = {
    "risk-on": "Market grade 65 or higher (Strong / Constructive)",
    "neutral": "Market grade 50 to 65",
    "cautious": "Market grade 35 to 50",
    "risk-off": "Market grade below 35 (Weak)",
}
DEFAULT_WEIGHTS = {
    "risk-on": {"momentum": .25, "relStrength": .15, "trend": .15, "nearHigh": .10, "quality": .10, "growth": .15, "value": .05, "lowVol": .05},
    "neutral": {"momentum": .20, "relStrength": .10, "trend": .15, "nearHigh": .05, "quality": .20, "growth": .10, "value": .10, "lowVol": .10},
    "cautious": {"momentum": .10, "relStrength": .10, "trend": .15, "nearHigh": .05, "quality": .25, "growth": .05, "value": .15, "lowVol": .15},
    "risk-off": {"momentum": .05, "relStrength": .10, "trend": .10, "nearHigh": .00, "quality": .30, "growth": .00, "value": .20, "lowVol": .25},
}
CANDIDATES = 50          # stocks that get a chart read and go to Claude
LIST_SIZE = 25           # the weekly list
MIN_MARKET_CAP_B = 2.0
MIN_PRICE = 5.0
MIN_LOGGED_WEEKS = 4     # logged weeks needed before they count in a playbook test
MIN_BACKTEST_PERIODS = 40

RATINGS = {"strong_buy": "Strong buy", "buy": "Buy", "hold": "Hold (watchlist)"}


def week_of(d: date) -> str:
    """The Monday that starts d's week, as an ISO date: the weekly list's key. Saturday and Sunday
    belong to the coming week, so a list built on a weekend is graded on the next Friday."""
    return (d + timedelta(days=7 - d.weekday()) if d.weekday() >= 5 else d - timedelta(days=d.weekday())).isoformat()


def week_end(week: str) -> datetime:
    """Friday 4 pm ET of that week: when its picks are graded."""
    return datetime.combine(date.fromisoformat(week) + timedelta(days=4), datetime.min.time()).replace(hour=16, tzinfo=ET)


# --------------------------------------------------------------------------- regime

def regime_of(score: float) -> str:
    return "risk-on" if score >= 65 else "neutral" if score >= 50 else "cautious" if score >= 35 else "risk-off"


async def market_regime() -> dict:
    h = await market_health.compute(history_days=25)
    if not h.get("available"):
        return {"available": False, "regime": "neutral", "direction": "steady", "score": None,
                "note": "Market grade unavailable; using the neutral playbook."}
    hist = h["history"]
    prev = hist[-21]["score"] if len(hist) > 21 else hist[0]["score"]
    change = round(h["score"] - prev, 1)
    reg = regime_of(h["score"])
    return {"available": True, "score": h["score"], "band": h["band"], "regime": reg, "regimeLabel": REGIMES[reg],
            "direction": "improving" if change >= 5 else "weakening" if change <= -5 else "steady", "change20d": change,
            "components": {c["key"]: c["score"] for c in h["components"]}}


# --------------------------------------------------------------------------- playbook (versioned rule)

def normalize(weights: dict) -> dict:
    out = {}
    for reg in REGIMES:
        w = {f: max(0.0, float((weights.get(reg) or {}).get(f, 0) or 0)) for f in FACTORS}
        total = sum(w.values())
        if total <= 0:
            raise ValueError(f"{reg}: at least one weight must be positive")
        out[reg] = {f: round(v / total, 3) for f, v in w.items()}
    return out


def active_playbook() -> dict:
    for p in storage.list_docs("playbook", limit=50):
        if p.get("active"):
            return p
    return {"id": "default", "version": 1, "weights": DEFAULT_WEIGHTS, "author": "app", "note": "Starting weights"}


def save_playbook(weights: dict, note: str, author: str, evidence: dict | None = None) -> dict:
    weights = normalize(weights)
    versions = storage.list_docs("playbook", limit=50)
    for v in versions:
        if v.get("active"):
            storage.put("playbook", {**v, "active": False}, v["id"])
    n = max([v.get("version", 1) for v in versions] + [1]) + 1
    return storage.put("playbook", {"version": n, "weights": weights, "note": note, "author": author,
                                    "evidence": evidence, "active": True})


def activate_playbook(playbook_id: str) -> dict:
    for v in storage.list_docs("playbook", limit=50):
        if v.get("active") and v["id"] != playbook_id:
            storage.put("playbook", {**v, "active": False}, v["id"])
    if playbook_id == "default":
        return active_playbook()
    target = storage.get("playbook", playbook_id)
    if not target:
        raise KeyError(playbook_id)
    return storage.put("playbook", {**target, "active": True}, playbook_id)


# --------------------------------------------------------------------------- factor scores

# factor -> [(field, sign, clip low, clip high)]; each field is z-scored across the universe, then averaged.
SUBMETRICS = {
    "momentum": [("return6MPct", 1, -80, 200), ("return3MPct", 1, -60, 120)],
    "relStrength": [("vsSector3MPct", 1, -60, 100)],
    "trend": [("vsMa50Pct", 1, -30, 30), ("vsMa200Pct", 1, -50, 60)],
    "nearHigh": [("pctFromHigh52", 1, -80, 0)],
    "quality": [("roePct", 1, -50, 80), ("operatingMarginPct", 1, -50, 60), ("debtToEquity", -1, 0, 5)],
    "growth": [("revenueGrowthPct", 1, -50, 100), ("epsGrowthPct", 1, -100, 200)],
    "value": [("peRatio", -1, 0, 100), ("pegRatio", -1, 0, 6)],
    "lowVol": [("volatilityPct", -1, 5, 120), ("beta", -1, -1, 4)],
}
LOSS_MAKER_VALUE_Z = -1.5  # negative earnings: no P/E, scored as expensive


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def zscores(values: dict[str, float]) -> dict[str, float]:
    if len(values) < 5:
        return {}
    xs = list(values.values())
    m, s = mean(xs), pstdev(xs)
    if not s:
        return {k: 0.0 for k in values}
    return {k: _clip((v - m) / s, -3, 3) for k, v in values.items()}


def factor_scores(rows: dict[str, dict]) -> dict[str, dict[str, float]]:
    """Each stock's factor z-scores (about -3 to +3; 0 = average). Missing data leaves the factor out."""
    out: dict[str, dict[str, float]] = {s: {} for s in rows}
    for factor, subs in SUBMETRICS.items():
        parts = []
        for field, sign, lo, hi in subs:
            vals = {}
            for s, r in rows.items():
                v = _num(r.get(field))
                if v is None:
                    continue
                if factor == "value" and v <= 0:
                    continue
                if field == "debtToEquity" and v < 0:  # negative equity: treat as heavily indebted
                    v = hi
                vals[s] = sign * _clip(v, lo, hi)
            parts.append(zscores(vals))
        for s, r in rows.items():
            got = [p[s] for p in parts if s in p]
            if factor == "value" and _num(r.get("peRatio")) is not None and r["peRatio"] <= 0:
                out[s][factor] = LOSS_MAKER_VALUE_Z  # losing money: not cheap, whatever its PEG says
            elif got:
                out[s][factor] = round(mean(got), 3)
    return out


def composite(fz: dict, weights: dict) -> float:
    """Weighted factor score; a missing factor counts as average (0)."""
    return sum(weights.get(f, 0) * fz.get(f, 0.0) for f in FACTORS)


def eligible(row: dict) -> bool:
    price, cap = _num(row.get("price")), _num(row.get("marketCapB"))
    return bool(price and price >= MIN_PRICE and (cap is None or cap >= MIN_MARKET_CAP_B)
                and _num(row.get("return3MPct")) is not None)


def rank_stocks(rows: dict[str, dict], chosen: list[str], weights: dict, fz: dict, n: int) -> tuple[list[dict], int]:
    pool = [s for s, r in rows.items() if r.get("sector") in chosen and eligible(r)]
    pool.sort(key=lambda s: -composite(fz.get(s, {}), weights))
    return [{"symbol": s, "pythonRank": i + 1, "score": round(composite(fz.get(s, {}), weights), 3),
             "factors": fz.get(s, {})} for i, s in enumerate(pool[:n])], len(pool)


def choose_sectors(views: dict | None, board_rows: list[dict], today: str) -> dict:
    """This week's sectors: the market analysis's overweights (fresh, at most 5), topped up to 3 from the board."""
    fresh = bool(views and views.get("date") and 0 <= (date.fromisoformat(today) - date.fromisoformat(views["date"])).days <= 3)
    rank = {r["sector"]: r.get("rank") or 99 for r in board_rows}
    stance = {v["sector"]: v["stance"] for v in (views or {}).get("sectors", [])} if fresh else {}
    chosen = sorted([s for s, st in stance.items() if st == "overweight"], key=lambda s: rank.get(s, 99))[:5]
    added = []
    for r in sorted(board_rows, key=lambda r: r.get("rank") or 99):
        if len(chosen) >= 3:
            break
        if r.get("rank") and r["sector"] not in chosen and stance.get(r["sector"]) != "underweight":
            chosen.append(r["sector"])
            added.append(r["sector"])
    return {"sectors": chosen, "fromMarketAnalysis": [s for s in chosen if s not in added], "fromBoard": added,
            "source": "market analysis + sector board" if fresh else "sector board (no fresh market analysis)"}


# --------------------------------------------------------------------------- chart read

def _sma(xs: list[float], n: int, end: int | None = None) -> float | None:
    xs = xs[:end] if end else xs
    return mean(xs[-n:]) if len(xs) >= n else None


def _ema(xs: list[float], n: int) -> list[float]:
    k, out = 2 / (n + 1), [xs[0]]
    for x in xs[1:]:
        out.append(out[-1] + k * (x - out[-1]))
    return out


def _rsi_series(c: list[float], n: int = 14) -> list[float]:
    if len(c) <= n:
        return []
    gains = [max(0.0, b - a) for a, b in zip(c, c[1:])]
    losses = [max(0.0, a - b) for a, b in zip(c, c[1:])]
    ag, al = mean(gains[:n]), mean(losses[:n])
    out = []
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
        out.append(100.0 if al == 0 else 100 - 100 / (1 + ag / al))
    return out


SIGNALS = {
    "uptrend": ("Uptrend: price above the 50-day, 50-day above the 200-day", True),
    "downtrend": ("Downtrend: price below the 50-day, 50-day below the 200-day", False),
    "golden_cross": ("Golden cross: 50-day moved above the 200-day in the last month", True),
    "death_cross": ("Death cross: 50-day moved below the 200-day in the last month", False),
    "breakout": ("Breakout above its 50-day high", True),
    "breakout_volume": ("Breakout on heavy volume (1.5x normal or more)", True),
    "new_high": ("At a 52-week high", True),
    "pullback": ("Pullback to support in an uptrend (near the 20- or 50-day average)", True),
    "tight_base": ("Tight base near the 52-week high (a quiet range before a possible move)", True),
    "oversold_bounce": ("Bouncing from oversold (RSI was under 30)", True),
    "macd_bull_cross": ("MACD turned up (bullish crossover this week)", True),
    "macd_bear_cross": ("MACD turned down (bearish crossover this week)", False),
    "overbought": ("Overbought (RSI above 75): better to wait for a pullback", False),
    "below_200": ("Below its 200-day average", False),
    "accumulation": ("Accumulation: more volume on up days than down days", True),
    "distribution": ("Distribution: more volume on down days than up days", False),
}


def technicals(hist: list[dict]) -> dict:
    """A rule-based chart read from about a year of daily bars (close; high, low and volume when available)."""
    c = [p["close"] for p in hist if _num(p.get("close"))]
    if len(c) < 60:
        return {"available": False}
    bars = [p for p in hist if _num(p.get("close"))]
    hi = [_num(p.get("high")) or p["close"] for p in bars]
    lo = [_num(p.get("low")) or p["close"] for p in bars]
    vol = [_num(p.get("volume")) or 0 for p in bars]
    has_vol = all(v > 0 for v in vol[-60:])
    last = c[-1]
    s20, s50, s200 = _sma(c, 20), _sma(c, 50), _sma(c, 200)
    rsi = _rsi_series(c)
    macd = [a - b for a, b in zip(_ema(c, 12), _ema(c, 26))]
    hist_m = [m - s for m, s in zip(macd, _ema(macd, 9))]
    tr = [max(hi[i] - lo[i], abs(hi[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, len(c))]
    atr = mean(tr[-14:])
    high52, low52 = max(hi[-252:]), min(lo[-252:])
    found: list[str] = []

    if s200:
        trend = "uptrend" if last > s50 > s200 else "downtrend" if last < s50 < s200 else "mixed"
    else:
        trend = "uptrend" if last > s20 > s50 else "downtrend" if last < s20 < s50 else "mixed"
    if trend != "mixed":
        found.append(trend)
    if len(c) >= 220:
        p50, p200 = _sma(c, 50, -20), _sma(c, 200, -20)
        if p50 <= p200 and s50 > s200:
            found.append("golden_cross")
        elif p50 >= p200 and s50 < s200:
            found.append("death_cross")
    prior_high = max(hi[-56:-5])
    if max(c[-5:]) > prior_high and last >= prior_high * 0.98:
        found.append("breakout")
        if has_vol and max(vol[-5:]) >= 1.5 * mean(vol[-55:-5]):
            found.append("breakout_volume")
    if last >= high52 * 0.995:
        found.append("new_high")
    if trend == "uptrend" and rsi and 35 <= rsi[-1] <= 55 and (abs(last / s50 - 1) <= 0.03 or abs(last / s20 - 1) <= 0.015):
        found.append("pullback")
    if (max(hi[-15:]) - min(lo[-15:])) / last < 0.07 and last >= high52 * 0.9:
        found.append("tight_base")
    if len(rsi) > 6 and min(rsi[-6:-1]) < 30 and rsi[-1] > 35 and rsi[-1] > rsi[-2]:
        found.append("oversold_bounce")
    if hist_m[-1] > 0 and min(hist_m[-5:-1]) <= 0:
        found.append("macd_bull_cross")
    elif hist_m[-1] < 0 and max(hist_m[-5:-1]) >= 0:
        found.append("macd_bear_cross")
    if rsi and rsi[-1] > 75:
        found.append("overbought")
    if s200 and last < s200:
        found.append("below_200")
    vol_ratio = None
    if has_vol:
        up = sum(vol[i] for i in range(len(c) - 20, len(c)) if c[i] > c[i - 1])
        down = sum(vol[i] for i in range(len(c) - 20, len(c)) if c[i] < c[i - 1])
        if down and up / down > 1.4:
            found.append("accumulation")
        elif up and down / up > 1.4:
            found.append("distribution")
        vol_ratio = round(mean(vol[-5:]) / mean(vol[-55:-5]), 2) if mean(vol[-55:-5]) else None
    stop = last - 2 * atr
    if trend == "uptrend" and s50 and s50 * 0.98 < last:
        stop = max(stop, min(s50 * 0.97, last - atr))  # just under the 50-day if that's tighter but not too tight
    signals = [{"key": k, "label": SIGNALS[k][0], "bullish": SIGNALS[k][1]} for k in found]
    r2 = lambda x: round(x, 2) if x is not None else None  # noqa: E731
    return {
        "available": True, "price": r2(last), "trend": trend,
        "sma20": r2(s20), "sma50": r2(s50), "sma200": r2(s200),
        "vsMa50Pct": round((last / s50 - 1) * 100, 1), "vsMa200Pct": round((last / s200 - 1) * 100, 1) if s200 else None,
        "rsi14": round(rsi[-1], 1) if rsi else None, "macdHistogram": round(hist_m[-1], 3),
        "atr14": r2(atr), "atrPct": round(atr / last * 100, 2),
        "high52": r2(high52), "low52": r2(low52), "pctFromHigh52": round((last / high52 - 1) * 100, 1),
        "support20d": r2(min(lo[-20:])), "resistance": r2(high52 if last < high52 * 0.995 else None),
        "suggestedStop": r2(stop), "volumeRatio5d": vol_ratio,
        "signals": signals, "signalScore": sum(1 if s["bullish"] else -1 for s in signals),
    }


# --------------------------------------------------------------------------- Monday: build the week's candidates

KEEP = ("description", "sector", "price", "marketCapB", "peRatio", "pegRatio", "roePct", "operatingMarginPct",
        "revenueGrowthPct", "epsGrowthPct", "debtToEquity", "divYield", "return1MPct", "return3MPct", "return6MPct",
        "vsSector3MPct", "beta", "volatilityPct")


async def prepare_week(today: str) -> dict:
    """Regime, sectors and the ~50 best-scoring stocks with a chart read. Also logs every stock's factors."""
    week = week_of(date.fromisoformat(today))
    reg = await market_regime()
    try:
        board = (await sectors.board())["sectors"]
    except Exception:
        board = []
    views = storage.latest("sector_views")
    chosen = choose_sectors(views, board, today)
    snap = await screener.universe_snapshot()
    rows = snap["rows"]
    fz = factor_scores(rows)
    pb = active_playbook()
    weights = pb["weights"][reg["regime"]]
    ranked, pool = rank_stocks(rows, chosen["sectors"], weights, fz, CANDIDATES)
    hist = await market_data.histories([r["symbol"] for r in ranked])
    hist.pop("_errors", None)
    for r in ranked:
        r.update({k: rows[r["symbol"]].get(k) for k in KEEP})
        r["chart"] = technicals(hist.get(r["symbol"]) or [])
    spy = (await market_data.fundamentals(["SPY"])).get("SPY", {}).get("price")
    _log_week(week, today, reg, chosen["sectors"], rows, fz, spy)
    doc = {"week": week, "date": today, "regime": reg, "sectors": chosen, "board": board,
           "playbook": {"id": pb["id"], "version": pb["version"], "weights": weights},
           "poolSize": pool, "candidates": ranked, "pythonTop": [r["symbol"] for r in ranked[:LIST_SIZE]], "spy": spy}
    return storage.put("week_candidates", doc, week)


def _log_week(week: str, today: str, reg: dict, chosen: list[str], rows: dict, fz: dict, spy: float | None):
    entries = {s: {"f": fz.get(s, {}), "p": r.get("price"), "sec": r.get("sector"), "ok": eligible(r)}
               for s, r in rows.items() if _num(r.get("price"))}
    storage.put("factor_log", {"week": week, "date": today, "regime": reg["regime"], "direction": reg.get("direction"),
                               "score": reg.get("score"), "sectors": chosen, "rows": entries, "spy": spy,
                               "resolved": False}, week)
    for old in storage.list_docs("factor_log", limit=200)[52:]:  # about a year (keeps the encrypted state small)
        storage.delete("factor_log", old["id"])


def _close_on_or_before(hist: list[dict], t_ms: float) -> tuple[float | None, float | None]:
    best = None
    for p in hist:
        if p["t"] <= t_ms:
            best = p
    return (best["close"], best["t"]) if best else (None, None)


def close_at(hist: list[dict], when: float) -> float | None:
    """The close on the day of `when` (epoch seconds; or the last trading day before it), once that day's bar is
    published. A day with no bar (a holiday) falls back to the day before, after 3 days."""
    price, t = _close_on_or_before(hist, when * 1000)
    if price is None:
        return None
    if datetime.fromtimestamp(t / 1000, ET).date() == datetime.fromtimestamp(when, ET).date() or time.time() > when + 3 * 86400:
        return price
    return None


def week_graded_close(hist: list[dict], week: str) -> float | None:
    """The close on that week's Friday (or the last trading day before it), once it's published."""
    return close_at(hist, week_end(week).timestamp())


async def resolve_logs() -> int:
    """Fill in each logged week's Monday-to-Friday returns, once that Friday's close is in."""
    due = [l for l in storage.list_docs("factor_log", limit=200)
           if not l.get("resolved") and time.time() > week_end(l["week"]).timestamp()]
    if not due:
        return 0
    syms = sorted({s for l in due for s in l["rows"]} | {"SPY"})
    hist = await market_data.histories(syms)
    done = 0
    for l in due:
        spy_end = week_graded_close(hist.get("SPY") or [], l["week"])
        if not spy_end or not l.get("spy"):
            continue
        rows = {}
        for s, e in l["rows"].items():
            end = week_graded_close(hist.get(s) or [], l["week"])
            rows[s] = {**e, "fwd": round((end / e["p"] - 1) * 100, 3) if end and e.get("p") else None}
        storage.put("factor_log", {**l, "rows": rows, "spyFwd": round((spy_end / l["spy"] - 1) * 100, 3),
                                   "resolved": True}, l["id"])
        done += 1
    return done


# --------------------------------------------------------------------------- tests of the playbook

def replay_logs(weights_by_regime: dict, logs: list[dict]) -> list[float]:
    """For each logged week: the top 25 (by these weights, in that week's sectors) minus the S&P 500, in %."""
    out = []
    for l in logs:
        w = weights_by_regime[l["regime"]]
        pool = [(s, e) for s, e in l["rows"].items() if e.get("ok") and e.get("sec") in l["sectors"] and e.get("fwd") is not None]
        if len(pool) < LIST_SIZE:
            continue
        pool.sort(key=lambda x: -composite(x[1]["f"], w))
        out.append(mean(e["fwd"] for _, e in pool[:LIST_SIZE]) - l["spyFwd"])
    return out


def resolved_logs() -> list[dict]:
    return [l for l in storage.list_docs("factor_log", limit=200, newest_first=False) if l.get("resolved")]


async def _weekly_series() -> tuple[dict[str, list[float | None]], int]:
    syms = market_data.SCREEN_UNIVERSE + list(market_data.SECTOR_ETF.values()) + ["SPY", "QQQ", "RSP", "HYG", "IEF", "$VIX"]
    syms = list(dict.fromkeys(syms))
    res = await asyncio.gather(*(market_data.long_history(s) for s in syms), return_exceptions=True)
    raw = {s: [p["close"] for p in r] for s, r in zip(syms, res) if not isinstance(r, Exception) and r}
    n = len(raw.get("SPY") or [])
    return {s: ([None] * (n - len(v)) + v)[-n:] for s, v in raw.items()}, n


def _weekly_grade(h: dict, t: int, weights: dict) -> float:
    """The market grade at weekly bar t, using the same formulas on weekly bars (10 ≈ 50 days, 40 ≈ 200, 13 ≈ 3 months)."""
    def ret(x, n):
        return x[t] / x[t - n] - 1
    spy = h["SPY"]
    scale = market_health.scale
    comps = {"trend": {"score": (scale(spy[t] / mean(spy[t - 39:t + 1]) - 1, -.10, .10)
                                 + scale(spy[t] / mean(spy[t - 9:t + 1]) - 1, -.05, .05)) / 2}}
    if h.get("QQQ") and h["QQQ"][t - 13]:
        comps["momentum"] = {"score": (scale(ret(spy, 13), -.10, .10) + scale(ret(h["QQQ"], 13), -.12, .12)) / 2}
    etfs = [e for e in market_data.SECTOR_ETFS if h.get(e) and h[e][t - 9]]
    if etfs:
        above = sum(h[e][t] > mean(h[e][t - 9:t + 1]) for e in etfs) / len(etfs)
        rel = ret(h["RSP"], 13) - ret(spy, 13) if h.get("RSP") and h["RSP"][t - 13] else 0.0
        comps["breadth"] = {"score": (above * 100 + scale(rel, -.05, .05)) / 2}
    if h.get("$VIX") and h["$VIX"][t]:
        comps["volatility"] = {"score": scale(-h["$VIX"][t], -35, -12)}
    if h.get("HYG") and h.get("IEF") and h["HYG"][t - 13] and h["IEF"][t - 13]:
        comps["credit"] = {"score": scale(ret(h["HYG"], 13) - ret(h["IEF"], 13), -.04, .04)}
    if all(h.get(e) and h[e][t - 13] for e in ("XLK", "XLY", "XLU", "XLP")):
        comps["rotation"] = {"score": scale((ret(h["XLK"], 13) + ret(h["XLY"], 13)) / 2
                                            - (ret(h["XLU"], 13) + ret(h["XLP"], 13)) / 2, -.08, .08)}
    return market_health._composite(comps, weights)


def _price_rows(h: dict, t: int) -> dict[str, dict]:
    """The price-based screener fields for every stock at weekly bar t (same names as the daily ones)."""
    rows = {}
    etf_3m = {}
    for sector, etf in market_data.SECTOR_ETF.items():
        x = h.get(etf)
        if x and x[t - 13]:
            etf_3m[sector] = (x[t] / x[t - 13] - 1) * 100
    for s in market_data.SCREEN_UNIVERSE:
        x = h.get(s)
        if not x or x[t - 52] is None or not x[t] or x[t] < MIN_PRICE:
            continue
        w = x[t - 51:t + 1]
        rets = [b / a - 1 for a, b in zip(x[t - 26:t], x[t - 25:t + 1])]
        r3 = (x[t] / x[t - 13] - 1) * 100
        sector = market_data.STOCKS[s]["sector"]
        rows[s] = {"sector": sector, "return6MPct": (x[t] / x[t - 26] - 1) * 100, "return3MPct": r3,
                   "vsSector3MPct": r3 - etf_3m[sector] if sector in etf_3m else None,
                   "vsMa50Pct": (x[t] / mean(x[t - 9:t + 1]) - 1) * 100, "vsMa200Pct": (x[t] / mean(x[t - 39:t + 1]) - 1) * 100,
                   "pctFromHigh52": (x[t] / max(w) - 1) * 100,
                   "volatilityPct": pstdev(rets) * math.sqrt(52) * 100}
    return rows


def _top_sectors(h: dict, t: int) -> list[str]:
    spy = h["SPY"][:t + 1]
    raw = {}
    for sector, etf in market_data.SECTOR_ETF.items():
        x = h.get(etf)
        if x and x[0] is not None:
            c = sectors._components(x[:t + 1], spy, sectors.LONG_BARS)
            if c:
                raw[sector] = c
    if len(raw) < 5:
        return []
    sc = sectors._scores(raw, sectors.active_formula()["weights"])
    return sorted(sc, key=sc.get, reverse=True)[:3]


def _summary(xs: list[float]) -> dict:
    return {"periods": len(xs), "avgExcessPct": round(mean(xs), 3) if xs else None,
            "hitRate": round(sum(x > 0 for x in xs) / len(xs) * 100) if xs else None}


_bt_data: tuple[float, str, list] | None = None


async def _backtest_weeks() -> list[tuple]:
    """Per past week: regime, factor scores of the stocks in the top 3 sectors, and next-week excess returns.
    Built once (about 5 minutes of Schwab requests live) and reused for 6 hours."""
    global _bt_data
    key = json.dumps([sectors.active_formula().get("id"), market_health.active_methodology().get("id")])
    if _bt_data and _bt_data[1] == key and time.time() - _bt_data[0] < 6 * 3600:
        return _bt_data[2]
    h, n = await _weekly_series()
    mh_weights = market_health.active_methodology()["weights"]
    weeks = []
    for t in range(53, n - 1):
        top = _top_sectors(h, t)
        if not top:
            continue
        rows = _price_rows(h, t)
        fz = factor_scores(rows)
        spy_fwd = (h["SPY"][t + 1] / h["SPY"][t] - 1) * 100
        pool = {s: (fz[s], (h[s][t + 1] / h[s][t] - 1) * 100 - spy_fwd) for s in rows if rows[s]["sector"] in top}
        if len(pool) >= LIST_SIZE:
            weeks.append((regime_of(_weekly_grade(h, t, mh_weights)), pool))
    _bt_data = (time.time(), key, weeks)
    return weeks


async def backtest(weights_by_regime: dict) -> dict:
    """Replay the pipeline's Python part on about 5 years of weekly prices: each week, the regime from the
    market grade formulas, the top 3 sectors by the sector score, then the top 25 stocks there by the
    playbook's price factors (fundamentals have no free history, so they're left out). Result: the
    25 stocks' next-week return minus the S&P 500's, in %."""
    weights_by_regime = normalize(weights_by_regime)
    xs, by_reg = [], {r: [] for r in REGIMES}
    for reg, pool in await _backtest_weeks():
        w = weights_by_regime[reg]
        top = sorted(pool, key=lambda s: -composite(pool[s][0], w))[:LIST_SIZE]
        ex = mean(pool[s][1] for s in top)
        xs.append(ex)
        by_reg[reg].append(ex)
    half = len(xs) // 2
    return {"all": _summary(xs), "older": _summary(xs[:half]), "recent": _summary(xs[half:]),
            "byRegime": {r: _summary(v) for r, v in by_reg.items()}, "factorsTested": PRICE_FACTORS,
            "computedAt": time.time()}


def _price_part(w: dict) -> dict:
    total = sum(w.get(f, 0) for f in PRICE_FACTORS) or 1
    return {f: round(w.get(f, 0) / total, 3) for f in PRICE_FACTORS}


async def test_change(new_weights: dict) -> dict:
    """Passes only if the new playbook does better on every test that can judge it, and at least one can."""
    cur = active_playbook()["weights"]
    new = normalize(new_weights)
    out = {"currentWeights": cur, "proposedWeights": new, "tests": {}}
    if any(abs(_price_part(cur[r])[f] - _price_part(new[r])[f]) > 0.005 for r in REGIMES for f in PRICE_FACTORS):
        a, b = await backtest(cur), await backtest(new)
        enough = (a["all"]["periods"] or 0) >= MIN_BACKTEST_PERIODS
        better = enough and all(b[h]["avgExcessPct"] is not None and a[h]["avgExcessPct"] is not None
                                and b[h]["avgExcessPct"] > a[h]["avgExcessPct"] for h in ("older", "recent"))
        out["tests"]["pastPrices"] = {"better": bool(better), "enoughHistory": enough, "current": a, "proposed": b}
    logs = resolved_logs()
    if len(logs) >= MIN_LOGGED_WEEKS:
        a, b = replay_logs(cur, logs), replay_logs(new, logs)
        out["tests"]["loggedWeeks"] = {"better": bool(a and b and mean(b) > mean(a)), "weeks": len(a),
                                       "currentAvgExcessPct": round(mean(a), 3) if a else None,
                                       "proposedAvgExcessPct": round(mean(b), 3) if b else None}
    verdicts = [t["better"] for t in out["tests"].values()]
    out["passed"] = bool(verdicts) and all(verdicts)
    if not verdicts:
        out["why"] = (f"Only fundamental weights changed and fewer than {MIN_LOGGED_WEEKS} weeks are logged, "
                      "so nothing can test it yet.")
    return out


# --------------------------------------------------------------------------- the live record

def _corr(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    mx, my = mean(xs), mean(ys)
    sx, sy = math.sqrt(sum((x - mx) ** 2 for x in xs)), math.sqrt(sum((y - my) ** 2 for y in ys))
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy), 3) if sx and sy else None


def _stat(edges: list[float]) -> dict:
    return {"n": len(edges), "avgEdgePct": round(mean(edges), 2) if edges else None,
            "hitRate": round(sum(e > 0 for e in edges) / len(edges) * 100) if edges else None}


def weekly_record(weeks: int = 26) -> dict:
    """How the weekly lists have done: each pick's Monday-to-Friday return minus the S&P 500's."""
    preds = [p for p in storage.list_docs("predictions", limit=5000) if p.get("kind") in ("weekly", "idea", "holding")]
    graded = [p for p in preds if p.get("resolved") and p.get("kind") == "weekly"]
    logs = {l["week"]: l for l in resolved_logs()}
    lists = {w["week"]: w for w in storage.list_docs("weekly_lists", limit=weeks)}
    out_weeks = []
    for week in sorted({p.get("week") for p in graded if p.get("week")}, reverse=True)[:weeks]:
        ps = [p for p in graded if p.get("week") == week]
        edges = [p["edgePct"] for p in ps]
        ranked = [(p.get("rank") or 99, p["edgePct"]) for p in ps]
        top10 = [e for r, e in ranked if r <= 10]
        rest = [e for r, e in ranked if r > 10]
        py = None
        l, wl = logs.get(week), lists.get(week)
        if l and wl and wl.get("pythonTop"):
            fwd = [l["rows"][s]["fwd"] for s in wl["pythonTop"] if s in l["rows"] and l["rows"][s].get("fwd") is not None]
            py = round(mean(fwd) - l["spyFwd"], 2) if fwd else None
        out_weeks.append({
            "week": week, "regime": (wl or {}).get("regime", {}).get("regime"), **_stat(edges),
            "top10AvgEdgePct": _stat(top10)["avgEdgePct"], "restAvgEdgePct": _stat(rest)["avgEdgePct"],
            "rankVsEdgeCorrelation": _corr([r for r, _ in ranked], [e for _, e in ranked]),
            "pythonTop25AvgEdgePct": py,
            "byRating": {k: _stat([p["edgePct"] for p in ps if p.get("rating") == k]) for k in RATINGS}})
    signal_stats: dict[str, list[float]] = {}
    for p in graded:
        for k in p.get("signals") or []:
            signal_stats.setdefault(k, []).append(p["edgePct"])
    ideas = [p for p in preds if p.get("kind") == "idea" and p.get("resolved")]
    py_edges = [w["pythonTop25AvgEdgePct"] for w in out_weeks if w["pythonTop25AvgEdgePct"] is not None]
    cl_edges = [w["avgEdgePct"] for w in out_weeks if w["pythonTop25AvgEdgePct"] is not None]
    return {
        "weeks": out_weeks,
        "overall": _stat([p["edgePct"] for p in graded]),
        "byRating": {k: _stat([p["edgePct"] for p in graded if p.get("rating") == k]) for k in RATINGS},
        "byConviction": {k: _stat([p["edgePct"] for p in graded if p.get("confidence") == k]) for k in ("high", "medium", "low")},
        "bySignal": {k: {**_stat(v), "label": SIGNALS.get(k, (k,))[0]} for k, v in sorted(signal_stats.items(), key=lambda kv: -len(kv[1]))},
        "claudeVsPython": {"weeks": len(py_edges), "claudeAvgEdgePct": _stat(cl_edges)["avgEdgePct"],
                           "pythonAvgEdgePct": _stat(py_edges)["avgEdgePct"]},
        "newsIdeas": _stat([p["edgePct"] for p in ideas]),
        "holdingDecisions": {a: _stat([p["edgePct"] for p in preds if p.get("kind") == "holding" and p.get("resolved")
                                       and p.get("action") == a]) for a in ("add", "trim", "sell")},
        "note": "Each pick is graded Monday-to-Friday close against the S&P 500 (edge = its return minus SPY's).",
    }


def factor_ic() -> dict:
    """How well each factor lined up with the next week's returns (correlation across stocks), by regime."""
    by_reg: dict[str, dict[str, list[float]]] = {}
    for l in resolved_logs():
        rows = [e for e in l["rows"].values() if e.get("ok") and e.get("fwd") is not None]
        for f in FACTORS:
            pts = [(e["f"][f], e["fwd"]) for e in rows if f in e["f"]]
            c = _corr([a for a, _ in pts], [b for _, b in pts]) if len(pts) > 30 else None
            if c is not None:
                by_reg.setdefault(l["regime"], {}).setdefault(f, []).append(c)
    return {reg: {f: {"weeks": len(v), "avgIC": round(mean(v), 3)} for f, v in fs.items()} for reg, fs in by_reg.items()}


# --------------------------------------------------------------------------- this week

def current_list(today: date | None = None) -> dict | None:
    today = today or datetime.now(ET).date()
    return storage.get("weekly_lists", week_of(today)) or storage.latest("weekly_lists")


async def monitor(today: date | None = None) -> dict | None:
    """This week's list now: move since Monday vs the S&P 500, stop and entry status, and new chart signals."""
    wl = current_list(today)
    if not wl or not wl.get("picks"):
        return None
    syms = [p["symbol"] for p in wl["picks"]]
    q = await market_data.fundamentals(syms + ["SPY"])
    hist = await market_data.histories(syms)
    hist.pop("_errors", None)
    spy_now = q.get("SPY", {}).get("price")
    spy_move = round((spy_now / wl["spy"] - 1) * 100, 2) if spy_now and wl.get("spy") else None
    out = []
    for p in wl["picks"]:
        price = q.get(p["symbol"], {}).get("price")
        chart = technicals(hist.get(p["symbol"]) or [])
        was = {s["key"] for s in (p.get("chart") or {}).get("signals", [])}
        now = {s["key"] for s in chart.get("signals", [])}
        move = round((price / p["priceAtList"] - 1) * 100, 2) if price and p.get("priceAtList") else None
        alerts = []
        if price and p.get("stop") and price <= p["stop"]:
            alerts.append(f"At or below the stop ({p['stop']})")
        for k in sorted(now - was):
            if not SIGNALS.get(k, ("", True))[1]:
                alerts.append(SIGNALS[k][0])
        out.append({"symbol": p["symbol"], "rank": p["rank"], "rating": p["rating"], "price": price,
                    "sinceListPct": move, "vsSpyPct": round(move - spy_move, 2) if move is not None and spy_move is not None else None,
                    "inEntryZone": bool(price and p.get("entryLow") and p.get("entryHigh") and p["entryLow"] <= price <= p["entryHigh"]),
                    "stop": p.get("stop"), "newSignals": [SIGNALS[k][0] for k in sorted(now - was) if k in SIGNALS],
                    "lostSignals": [SIGNALS[k][0] for k in sorted(was - now) if k in SIGNALS],
                    "trend": chart.get("trend"), "rsi14": chart.get("rsi14"), "alerts": alerts})
    return {"week": wl["week"], "regime": wl.get("regime"), "sectors": wl.get("sectors"), "spySinceListPct": spy_move,
            "picks": out, "ideas": wl.get("ideas", [])}


# --------------------------------------------------------------------------- Monday: your holdings vs the week's list

async def holdings_inputs(positions: list[dict]) -> list[dict]:
    """For each holding: weight and P/L, sector and this week's stance on it, its trait score under this week's
    playbook (and where that ranks vs the list), and a chart read. Python's numbers for the Monday portfolio review."""
    wl = current_list() or {}
    regime = (wl.get("regime") or {}).get("regime", "neutral")
    weights = active_playbook()["weights"][regime]
    chosen = set((wl.get("sectors") or {}).get("sectors", []))
    views = {v["sector"]: v["stance"] for v in (storage.latest("sector_views") or {}).get("sectors", [])}
    snap = await screener.universe_snapshot()
    rows = snap["rows"]
    fz = factor_scores(rows)
    scores = sorted((composite(fz[s], weights) for s, r in rows.items() if eligible(r)), reverse=True)
    list_scores = [p["score"] for p in wl.get("picks", []) if p.get("score") is not None]
    held = [p for p in positions if p.get("symbol") and (p.get("assetType") or "EQUITY") in ("EQUITY", "ETF", "COLLECTIVE_INVESTMENT", "MUTUAL_FUND")]
    hist = await market_data.histories([p["symbol"] for p in held])
    hist.pop("_errors", None)
    out = []
    for p in held:
        sym = p["symbol"]
        row = rows.get(sym)
        sector = (market_data.STOCKS.get(sym) or {}).get("sector")
        item = {"symbol": sym, "description": p.get("description"), "weightPct": round(p.get("weight") or 0, 1),
                "marketValue": round(p.get("marketValue") or 0), "unrealizedPLPct": round(p["unrealizedPLPct"], 1) if p.get("unrealizedPLPct") is not None else None,
                "sector": sector, "sectorThisWeek": ("chosen" if sector in chosen else views.get(sector, "not rated")) if sector else "n/a (ETF or outside the universe)",
                "onThisWeeksList": next((f"#{x['rank']} {x['rating']}" for x in wl.get("picks", []) if x["symbol"] == sym), None)}
        if row:
            sc = composite(fz.get(sym, {}), weights)
            item.update({"traitScore": round(sc, 3), "traits": fz.get(sym, {}),
                         "percentileInUniverse": round(100 * sum(x <= sc for x in scores) / len(scores)) if scores else None,
                         "vsWeakestListPick": round(sc - min(list_scores), 3) if list_scores else None,
                         **{k: row.get(k) for k in ("peRatio", "revenueGrowthPct", "epsGrowthPct", "roePct", "return3MPct", "vsSector3MPct")}})
        ch = technicals(hist.get(sym) or [])
        if ch.get("available"):
            item["chart"] = {k: ch.get(k) for k in ("trend", "rsi14", "vsMa50Pct", "vsMa200Pct", "pctFromHigh52", "support20d", "suggestedStop")} \
                | {"signals": [s["key"] for s in ch["signals"]]}
        out.append(item)
    return out
