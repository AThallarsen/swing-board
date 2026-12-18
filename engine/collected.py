"""Data Schwab doesn't keep history of, collected once a day so it can be tested later.

- Option features per stock (30-day implied volatility, put skew, call-put IV spread, put/call ratios, term
  structure, the implied move to the nearest expiry). Research shows expensive puts and steep put skew tend to
  come before weaker returns, but Schwab has no option history, so we have to build our own.
- Upcoming earnings dates (Nasdaq's calendar, plus an estimate from Schwab's last earnings date + 91 days).
- VIX family and breadth index levels, and which of those symbols Schwab supports.

Stored compressed and encrypted (STATE_KEY) in .state/collected.enc, separate from the main state.
"""
import gzip
import json
import math
import urllib.request
from datetime import date, datetime, timedelta

from . import config, crypto

PATH = config.ROOT / ".state" / "collected.enc"
OPTION_FIELDS = ["price", "iv30", "ivFront", "ivBack", "termRatio", "cpSpread", "putSkew", "pcVolume", "pcOI",
                 "impliedMovePct", "frontDays", "optVolume"]
INDEX_SYMBOLS = ["$SPX", "$VIX", "$VIX9D", "$VIX3M", "$VVIX", "$ADVN", "$DECN", "$TICK", "$TRIN", "$PCALL", "$NYA",
                 "$COMPX", "$DJI"]


# --------------------------------------------------------------------------- file

def empty() -> dict:
    return {"fields": OPTION_FIELDS, "days": {}, "earnings": {}, "earningsAt": None, "probe": {}, "index": {}}


def load() -> dict:
    if not PATH.exists() or not config.STATE_KEY:
        return empty()
    try:
        return {**empty(), **json.loads(gzip.decompress(crypto.decrypt_bytes(PATH.read_bytes(), config.STATE_KEY)))}
    except Exception:
        return empty()


def save(data: dict) -> None:
    PATH.parent.mkdir(exist_ok=True)
    raw = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), compresslevel=9)
    PATH.write_bytes(crypto.encrypt_bytes(raw, config.STATE_KEY))


def summary(data: dict) -> dict:
    days = sorted(data.get("days") or {})
    return {"snapshotDays": len(days), "firstDay": days[0] if days else None, "lastDay": days[-1] if days else None,
            "stocksLastDay": len((data["days"][days[-1]].get("opts") or {})) if days else 0,
            "earningsKnown": sum(1 for e in (data.get("earnings") or {}).values() if not e.get("estimated")),
            "earningsEstimated": sum(1 for e in (data.get("earnings") or {}).values() if e.get("estimated")),
            "earningsAt": data.get("earningsAt"), "symbols": data.get("probe") or {}}


# --------------------------------------------------------------------------- option features

def _contracts(exp_map: dict) -> list[dict]:
    out = []
    for exp_key, strikes in (exp_map or {}).items():
        for strike, cs in strikes.items():
            for c in cs:
                c = dict(c)
                c["_exp"] = exp_key.split(":")[0]
                c["_dte"] = c.get("daysToExpiration") if c.get("daysToExpiration") is not None else int(exp_key.split(":")[1])
                c["_strike"] = float(strike)
                out.append(c)
    return out


def _iv(c: dict) -> float | None:
    v = c.get("volatility")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if 1 <= v <= 300 and not math.isnan(v) else None  # deep in-the-money contracts report garbage


def _mid(c: dict) -> float | None:
    b, a = c.get("bid"), c.get("ask")
    if b and a and a >= b:
        return (a + b) / 2
    return c.get("mark") or c.get("last") or None


def option_features(chain: dict) -> dict | None:
    """One stock's option snapshot -> a few numbers. None if the chain is too thin."""
    price = chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last")
    calls, puts = _contracts(chain.get("callExpDateMap")), _contracts(chain.get("putExpDateMap"))
    if not price or not calls or not puts:
        return None
    exps = sorted({c["_dte"] for c in calls if c["_dte"] >= 1})
    if not exps:
        return None
    front = exps[0]
    back = min(exps, key=lambda d: abs(d - 30))

    def atm(cs, dte):
        same = [c for c in cs if c["_dte"] == dte]
        return min(same, key=lambda c: abs(c["_strike"] - price)) if same else None

    def atm_iv(dte):
        c, p = atm(calls, dte), atm(puts, dte)
        vals = [v for v in (_iv(c) if c else None, _iv(p) if p else None) if v]
        return (sum(vals) / len(vals) if vals else None), c, p

    iv_front, cf, pf = atm_iv(front)
    iv_back, cb, pb = atm_iv(back)
    cp_spread = (_iv(cb) - _iv(pb)) if cb and pb and _iv(cb) and _iv(pb) else None
    # put skew: ~25-delta put IV minus the at-the-money call IV, 30-day expiry (Xing, Zhang & Zhao 2010)
    otm_puts = [p for p in puts if p["_dte"] == back and p.get("delta") is not None and _iv(p)]
    p25 = min(otm_puts, key=lambda p: abs(abs(float(p["delta"])) - 0.25)) if otm_puts else None
    skew = (_iv(p25) - _iv(cb)) if p25 and cb and _iv(cb) and abs(abs(float(p25["delta"])) - 0.25) < 0.12 else None
    move = None
    if cf and pf and _mid(cf) and _mid(pf):
        move = (_mid(cf) + _mid(pf)) / price * 100
    cv = sum(c.get("totalVolume") or 0 for c in calls)
    pv = sum(c.get("totalVolume") or 0 for c in puts)
    co = sum(c.get("openInterest") or 0 for c in calls)
    po = sum(c.get("openInterest") or 0 for c in puts)
    r = lambda x, n=2: round(x, n) if x is not None else None  # noqa: E731
    return {"price": r(price), "iv30": r(iv_back), "ivFront": r(iv_front), "ivBack": r(iv_back),
            "termRatio": r(iv_front / iv_back, 3) if iv_front and iv_back else None,
            "cpSpread": r(cp_spread), "putSkew": r(skew), "pcVolume": r(pv / cv, 3) if cv else None,
            "pcOI": r(po / co, 3) if co else None, "impliedMovePct": r(move), "frontDays": front, "optVolume": cv + pv}


def pack(f: dict) -> list:
    return [f.get(k) for k in OPTION_FIELDS]


# --------------------------------------------------------------------------- earnings

def nasdaq_earnings(start: date, days: int = 35) -> dict:
    """{symbol: {date, time}} from Nasdaq's public earnings calendar. Best effort: {} if it refuses."""
    out = {}
    d = start
    for _ in range(days):
        if d.weekday() < 5:
            try:
                req = urllib.request.Request(f"https://api.nasdaq.com/api/calendar/earnings?date={d.isoformat()}",
                                             headers={"User-Agent": "Mozilla/5.0 (compatible; swing-board)",
                                                      "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    rows = ((json.loads(r.read()).get("data") or {}).get("rows")) or []
            except Exception:
                rows = []
            for row in rows:
                sym = (row.get("symbol") or "").upper()
                t = (row.get("time") or "").replace("time-", "")
                if sym and sym not in out:
                    out[sym] = {"date": d.isoformat(), "time": t if t in ("pre-market", "after-hours") else None}
        d += timedelta(days=1)
    return out


def estimated_earnings(last_dates: dict, today: date) -> dict:
    """Last report + 91 days (companies report about quarterly). Marked estimated, with a week of slack:
    the blackout starts 7 days before the estimate."""
    out = {}
    for sym, last in last_dates.items():
        try:
            d = date.fromisoformat(last) + timedelta(days=91)
        except (TypeError, ValueError):
            continue
        while d < today - timedelta(days=7):
            d += timedelta(days=91)
        out[sym] = {"date": (d - timedelta(days=7)).isoformat(), "time": None, "estimated": True, "estimate": d.isoformat()}
    return out


def merged_earnings(confirmed: dict, estimated: dict) -> dict:
    return {**estimated, **confirmed}


def now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def demo(symbols: list[str], today: date) -> dict:
    """Made-up collected data for demo builds (so the page shows what real data will look like)."""
    import random
    rnd = random.Random(7)
    d = empty()
    for i in range(3):
        day = (today - timedelta(days=i)).isoformat()
        d["days"][day] = {"opts": {s: [100, 25, 26, 25, 1.04, -0.5, 4.2, 0.8, 0.9, 3.1, 7, 1000] for s in symbols[:300]}}
    for s in symbols:
        dd = today + timedelta(days=rnd.randint(1, 80))
        d["earnings"][s] = {"date": dd.isoformat(), "time": rnd.choice(["pre-market", "after-hours"]), **(
            {"estimated": True, "estimate": dd.isoformat()} if rnd.random() < 0.3 else {})}
    d["earningsAt"] = now_iso()
    d["probe"] = {s: s in ("$SPX", "$VIX", "$VIX9D", "$VIX3M", "$COMPX", "$DJI") for s in INDEX_SYMBOLS}
    return d
