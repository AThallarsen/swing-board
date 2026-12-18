"""Per-stock precompute: every day's setups (the live code's own chart read and setup rules on a trailing year of
bars), plus the few extra numbers the proposed variants need. Runs one stock at a time, in parallel."""
from engine import pipeline, swing

WINDOW = 252          # the live app reads about one year of daily bars
DETECT_ORDER = ("pullback", "breakout", "trend_turn", "bounce")


def _sma(xs, n, i):
    return sum(xs[i - n + 1:i + 1]) / n if i >= n - 1 else None


def extras(cols: dict) -> dict:
    """Arrays: ma5, sma200, atr14 (same formula as the live chart read), rsi2, relative volume, IBS, momentum."""
    c, h, lo, v = cols["c"], cols["h"], cols["l"], cols["v"]
    n = len(c)
    ma5, sma200, atr, rsi2, relvol, ibs, ret126, ma21_200, mom12_1 = ([None] * n for _ in range(9))
    tr = [None] + [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, n)]
    up = dn = None
    for i in range(n):
        ma5[i] = _sma(c, 5, i)
        sma200[i] = _sma(c, 200, i)
        if i >= 14:
            atr[i] = sum(tr[i - 13:i + 1]) / 14
        if i >= 1:  # Wilder RSI(2)
            ch = c[i] - c[i - 1]
            g, l_ = max(ch, 0), max(-ch, 0)
            if up is None:
                up, dn = g, l_
            else:
                up, dn = (up * 1 + g) / 2, (dn * 1 + l_) / 2
            rsi2[i] = 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)
        if i >= 50:
            avg = sum(v[i - 50:i]) / 50
            relvol[i] = v[i] / avg if avg else None
        rng = h[i] - lo[i]
        ibs[i] = (c[i] - lo[i]) / rng if rng > 0 else 0.5
        if i >= 126:
            ret126[i] = c[i] / c[i - 126] - 1
        if i >= 200:
            ma21_200[i] = _sma(c, 21, i) / sma200[i] - 1
        if i >= 252:
            mom12_1[i] = c[i - 21] / c[i - 252] - 1
    return {"ma5": ma5, "sma200": sma200, "atr": atr, "rsi2": rsi2, "relvol": relvol, "ibs": ibs,
            "ret126": ret126, "ma21_200": ma21_200, "mom12_1": mom12_1}


def symbol_events(cols: dict, rules: dict = swing.DEFAULT_RULES) -> dict:
    """{events: [(i, setups, feats)], ...extras}. setups = the live detect() output (enabled setups only),
    feats = numbers for ranking and the variants. Also flags RSI(2) mean-reversion candidates."""
    x = extras(cols)
    c = cols["c"]
    bars = [{"close": c[i], "high": cols["h"][i], "low": cols["l"][i], "volume": cols["v"][i]} for i in range(len(c))]
    events = []
    for i in range(WINDOW - 1, len(c)):
        rsi2_cand = x["sma200"][i] is not None and c[i] > x["sma200"][i] and x["rsi2"][i] is not None and x["rsi2"][i] < 10
        chart = pipeline.technicals(bars[i - WINDOW + 1:i + 1])
        found = swing.detect(chart, rules) if chart.get("available") else []
        if not found and not rsi2_cand:
            continue
        setups = sorted(({k: s[k] for k in ("setup", "entryLow", "entryHigh", "entry", "stop", "target", "maxDays")}
                         for s in found), key=lambda s: DETECT_ORDER.index(s["setup"]))
        feats = {"signalScore": chart.get("signalScore", 0), "relvol": x["relvol"][i],
                 "down": i > 0 and c[i] < c[i - 1], "ret126": x["ret126"][i], "ma21_200": x["ma21_200"][i],
                 "mom12_1": x["mom12_1"][i], "rsi2": rsi2_cand}
        events.append((i, setups, feats))
    return {"events": events, **{k: x[k] for k in ("ma5", "atr")}}
