"""Turn signals into trades (fills, exits, costs) and run them through a small account with the bot's rules.

Fill rules (conservative on purpose):
- A signal on day i's close can only trade on day i+1 or later.
- Range entries (the live setups): a limit at the top of the buy range for one day. Filled at the open if the
  open is inside the range, at the range top if the price trades down into it, at the range bottom if it opens
  below and trades back up into it; otherwise missed.
- Open entries (RSI(2)): bought at the next open.
- Stop and target touched on the same day: the stop is assumed to hit first. An open below the stop fills at the
  open (gap risk). An open above the target fills at the open.
- Costs: 4 bps a side (spread + fees), plus 7 bps extra slippage on stop fills.
"""
import math

COST = 0.0004
STOP_SLIP = 0.0007
MR_STOP_ATR = 3.0     # mean reversion: only a wide disaster stop
MR_MAX_DAYS = 10
TREND = {"breakout", "trend_turn"}


def _fill_range(cols, j, lo, hi):
    o, h, l_ = cols["o"][j], cols["h"][j], cols["l"][j]
    if lo <= o <= hi:
        return o
    if o > hi and l_ <= hi:
        return hi
    if o < lo and h >= lo:
        return lo
    return None


def play(cols: dict, ma5: list, atr: list, i: int, setup: dict, exit_style: str, trail_atr: float = 2.5) -> dict | None:
    """One trade from a signal on day i. Returns entry/exit index and price, reason, return % and R (vs the initial stop)."""
    n = len(cols["c"])
    j = i + 1
    if j >= n:
        return None
    if setup.get("entryMode") == "open":
        px = cols["o"][j]
    else:
        px = _fill_range(cols, j, setup["entryLow"], setup["entryHigh"])
    if px is None or px <= 0:
        return None
    entry = px * (1 + COST)
    a = atr[i] or (px * 0.02)
    if exit_style == "mr":
        stop, target, max_days = px - MR_STOP_ATR * a, None, MR_MAX_DAYS
    else:
        stop, target, max_days = setup["stop"], setup["target"], setup["maxDays"]
        if stop >= px:
            return None
    init_stop = stop
    highest = px
    k = j
    while k < n:
        o, h, l_, c = cols["o"][k], cols["h"][k], cols["l"][k], cols["c"][k]
        exit_px = reason = None
        if k > j and o <= stop:
            exit_px, reason = o * (1 - STOP_SLIP), "stop"
        elif l_ <= stop:
            exit_px, reason = stop * (1 - STOP_SLIP), "stop"
        elif target and (o >= target if k > j else False):
            exit_px, reason = o, "target"
        elif target and h >= target:
            exit_px, reason = target, "target"
        elif exit_style == "mr" and k > j and ma5[k] and c > ma5[k]:
            exit_px, reason = c, "signal"
        elif k - j + 1 >= max_days:
            exit_px, reason = c, "time"
        if exit_px is not None:
            out = exit_px * (1 - COST)
            risk = entry - init_stop
            return {"i": i, "entryIdx": j, "entry": entry, "exitIdx": k, "exit": out, "reason": reason,
                    "ret": out / entry - 1, "r": (out - entry) / risk if risk > 0 else 0.0,
                    "days": k - j + 1, "stop0": init_stop}
        if exit_style != "mr":  # trailing stop, moved the way the bot moves it
            highest = max(highest, h)
            if atr[k]:
                ns = highest - trail_atr * atr[k]
                if ns > stop + max(0.25 * atr[k], c * 0.005) and ns < c * 0.995:
                    stop = ns
        k += 1
    return None  # still open at the end of the data


# --------------------------------------------------------------------------- variants

BASE = {"name": "baseline", "setups": {"pullback", "breakout", "trend_turn", "bounce"}, "mr_exits": False,
        "quiet_dips": False, "rsi2": False, "regime_split": False, "rank": "baseline"}
VARIANTS = [
    BASE,
    {**BASE, "name": "mean-reversion exits for dips", "mr_exits": True},
    {**BASE, "name": "drop MACD trend turn", "setups": BASE["setups"] - {"trend_turn"}},
    {**BASE, "name": "drop breakouts", "setups": BASE["setups"] - {"breakout"}},
    {**BASE, "name": "skip heavy-volume dips", "quiet_dips": True},
    {**BASE, "name": "add RSI(2) dip buys", "rsi2": True},
    {**BASE, "name": "trend setups off in weak markets", "regime_split": True},
    {**BASE, "name": "momentum ranking", "rank": "momentum"},
    {**BASE, "name": "all proposed changes", "setups": BASE["setups"] - {"trend_turn"}, "mr_exits": True,
     "quiet_dips": True, "rsi2": True, "regime_split": True, "rank": "momentum"},
]


def choose(setups: list[dict], feats: dict, v: dict, regime: str) -> dict | None:
    """The setup a variant would take from one day's signals for one stock (first in the live detect order)."""
    for s in setups:
        if s["setup"] not in v["setups"]:
            continue
        if v["quiet_dips"] and s["setup"] in ("pullback", "bounce") and feats.get("down") and (feats.get("relvol") or 0) > 1.5:
            continue
        if v["regime_split"] and s["setup"] in TREND and regime in ("cautious", "risk-off"):
            continue
        return s
    if v["rsi2"] and feats.get("rsi2"):
        return {"setup": "rsi2", "entryMode": "open", "maxDays": MR_MAX_DAYS}
    return None


def exit_style(setup: str, v: dict) -> str:
    if setup == "rsi2":
        return "mr"
    if v["mr_exits"] and setup in ("pullback", "bounce"):
        return "mr"
    return "bracket"


def rank_score(feats: dict, v: dict) -> float:
    if v["rank"] == "momentum":
        return (feats.get("ma21_200") or 0) * 2 + (feats.get("mom12_1") or 0)
    return 0.15 * (feats.get("signalScore") or 0) + (feats.get("ret126") or 0)


# --------------------------------------------------------------------------- regime from SPY (stand-in)

def regimes(spy: dict) -> list[str]:
    """The live regime uses a market-health score that can't be rebuilt for the past; this stand-in uses SPY's
    trend and 20-day volatility: risk-on / neutral / cautious / risk-off."""
    c = spy["c"]
    out = []
    for i in range(len(c)):
        if i < 200:
            out.append("neutral")
            continue
        s50, s200 = sum(c[i - 49:i + 1]) / 50, sum(c[i - 199:i + 1]) / 200
        rets = [c[k] / c[k - 1] - 1 for k in range(i - 19, i + 1)]
        mu = sum(rets) / 20
        vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / 19) * math.sqrt(252)
        if c[i] > s200 and s50 > s200 and vol < 0.20:
            out.append("risk-on")
        elif c[i] > s200:
            out.append("neutral")
        elif vol < 0.30:
            out.append("cautious")
        else:
            out.append("risk-off")
    return out


REGIME_RISK = {"risk-on": (1.0, 6), "neutral": (1.0, 5), "cautious": (0.75, 3), "risk-off": (0.5, 2)}


# --------------------------------------------------------------------------- all trades for a variant

def variant_trades(data: dict, v: dict, start: str, end: str | None = None) -> list[dict]:
    """Every trade a variant's signals produce, one open trade per stock at a time (signal-level view).
    data = {sym: {"cols", "events", "ma5", "atr", "member": fn(day)->bool, "sector"}}, plus "_regime": {day: regime}."""
    reg = data["_regime"]
    out = []
    for sym, d in data.items():
        if sym.startswith("_"):
            continue
        cols, busy_until = d["cols"], -1
        for i, setups, feats in d["events"]:
            day = cols["d"][i]
            if day < start or (end and day > end) or i <= busy_until or not d["member"](day):
                continue
            s = choose(setups, feats, v, reg.get(day, "neutral"))
            if not s:
                continue
            t = play(cols, d["ma5"], d["atr"], i, s, exit_style(s["setup"], v))
            if not t:
                continue
            t.update(symbol=sym, setup=s["setup"], day=day, entryDay=cols["d"][t["entryIdx"]], exitDay=cols["d"][t["exitIdx"]],
                     score=rank_score(feats, v), sector=d.get("sector"))
            out.append(t)
            busy_until = t["exitIdx"]
    out.sort(key=lambda t: (t["entryDay"], -t["score"]))
    return out


# --------------------------------------------------------------------------- the account

def portfolio(trades: list[dict], days: list[str], closes: dict, regime: dict, capital: float = 1000.0,
              risk_pct: float = 2.0, max_trades: int = 3, max_frac: float = 1 / 3, min_price: float = 5.0,
              one_per_sector: bool = True) -> dict:
    """The auto-trader's rules on a day-by-day calendar: whole shares, risk-based size capped at a third of the
    money, regime-scaled risk and slots, one trade per sector, sale money usable the next day (T+1)."""
    by_entry: dict[str, list] = {}
    for t in trades:
        by_entry.setdefault(t["entryDay"], []).append(t)
    cash, unsettled, open_pos, equity, taken = capital, [], [], [], []
    for day in days:
        cash += sum(a for a in unsettled)
        unsettled = []
        # exits first (money settles tomorrow)
        still = []
        for p in open_pos:
            if p["t"]["exitDay"] == day:
                proceeds = p["shares"] * p["t"]["exit"]
                unsettled.append(proceeds)
                taken.append({**p["t"], "shares": p["shares"], "pnl": proceeds - p["cost"]})
            else:
                still.append(p)
        open_pos = still
        mv = sum(p["shares"] * closes[p["t"]["symbol"]].get(day, p["t"]["entry"]) for p in open_pos)
        eq = cash + mv + sum(unsettled)
        mult, reg_max = REGIME_RISK.get(regime.get(day, "neutral"), (1.0, 5))
        slots = min(max_trades, reg_max) - len(open_pos)
        held = {p["t"]["symbol"] for p in open_pos}
        sectors = {p["t"].get("sector") for p in open_pos if p["t"].get("sector")}
        for t in by_entry.get(day, []):
            if slots <= 0:
                break
            if t["symbol"] in held or (one_per_sector and t.get("sector") and t["sector"] in sectors):
                continue
            px = t["entry"]
            if px < min_price:
                continue
            rps = px - t["stop0"]
            if rps <= 0:
                continue
            shares = math.floor(min(eq * risk_pct / 100 * mult / rps, eq * max_frac / px, cash / px))
            if shares < 1:
                continue
            cost = shares * px
            cash -= cost
            open_pos.append({"t": t, "shares": shares, "cost": cost})
            held.add(t["symbol"])
            if t.get("sector"):
                sectors.add(t["sector"])
            slots -= 1
            if t["exitDay"] == day:  # in and out the same day
                proceeds = shares * t["exit"]
                unsettled.append(proceeds)
                taken.append({**t, "shares": shares, "pnl": proceeds - cost})
                open_pos.pop()
        mv = sum(p["shares"] * closes[p["t"]["symbol"]].get(day, p["t"]["entry"]) for p in open_pos)
        equity.append((day, cash + mv + sum(unsettled), len(open_pos)))
    return {"equity": equity, "trades": taken}
