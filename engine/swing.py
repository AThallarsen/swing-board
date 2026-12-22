"""Swing-trading rules: setups, position sizes, a plan for every holding, trailing stops and alerts.

Everything here is a plain rule on numbers Python already computes (the chart read, the trait
scores, the market regime). No AI. The rules are a versioned document, and tune.py only changes
them when the change does better on the past year of daily bars, in both halves of it.

Setups (from the chart read):
- pullback    (medium, 1-3 weeks): an uptrend dipping to its 20- or 50-day average
- breakout    (short, 2-5 days):   a close above its 50-day high, best on heavy volume
- bounce      (short, 2-5 days):   a bounce from oversold while still above the 200-day
- trend_turn  (medium, 1-3 weeks): MACD turning up inside an uptrend

Every setup gets an entry range, a stop (a multiple of the stock's average daily range, ATR), a
target (a multiple of the risk, "R"), a time limit, and a size that risks a set share of the
account if the stop is hit (1% by default, less in weak markets).
"""
import math
from datetime import date, datetime

from . import pipeline, storage

ET = pipeline.ET

SETUPS = {
    "pullback": "Pullback to support in an uptrend",
    "breakout": "Breakout above the 50-day high",
    "bounce": "Bounce from oversold, above the 200-day",
    "trend_turn": "MACD turning up in an uptrend",
}
STYLES = {"short": "2-5 days", "medium": "1-3 weeks"}
DEFAULT_RULES = {
    "setups": {
        "pullback": {"style": "medium", "stopAtr": 2.0, "targetR": 2.0, "maxDays": 15, "enabled": True},
        "breakout": {"style": "short", "stopAtr": 1.5, "targetR": 2.0, "maxDays": 5, "enabled": True},
        "bounce": {"style": "short", "stopAtr": 1.5, "targetR": 1.5, "maxDays": 5, "enabled": True},
        "trend_turn": {"style": "medium", "stopAtr": 2.0, "targetR": 2.5, "maxDays": 15, "enabled": True},
    },
    "trailAtr": 2.5,           # trailing stop on holdings: highest close minus this many ATRs (only moves up)
    "maxPositionPct": 25.0,    # no single position above this share of the account
    "addMaxWeightPct": 15.0,   # don't add to a holding already this big
}
# Base risk per trade (% of account) is scaled by the market regime; fewer open trades in weak markets.
BASE_RISK_PCT = 1.0
REGIME_RISK = {"risk-on": (1.0, 6), "neutral": (1.0, 5), "cautious": (0.75, 3), "risk-off": (0.5, 2)}
ENTRY_WINDOW_DAYS = 3      # a setup that doesn't trade in its entry range within 3 days is "missed"


# --------------------------------------------------------------------------- rules (versioned)

def active_rules() -> dict:
    for r in storage.list_docs("swing_rules", limit=50):
        if r.get("active"):
            return r
    return save_rules(DEFAULT_RULES, "Starting rules", "app")


def save_rules(rules: dict, note: str, author: str, evidence: dict | None = None) -> dict:
    versions = storage.list_docs("swing_rules", limit=50)
    for v in versions:
        if v.get("active"):
            storage.put("swing_rules", {**v, "active": False}, v["id"])
    n = max((v.get("version", 0) for v in versions), default=0) + 1
    return storage.put("swing_rules", {"version": n, "rules": rules, "note": note, "author": author,
                                       "evidence": evidence or {}, "active": True}, f"v{n}")


# --------------------------------------------------------------------------- setups

def risk_budget(regime: str, account_value: float) -> dict:
    mult, max_open = REGIME_RISK.get(regime, REGIME_RISK["neutral"])
    pct = BASE_RISK_PCT * mult
    return {"riskPct": pct, "riskDollars": round(account_value * pct / 100, 2), "maxOpenTrades": max_open, "regime": regime}


def detect(chart: dict, rules: dict) -> list[dict]:
    """Setups on one chart read. Each has entry range, stop, target, time limit and R (risk per share)."""
    if not chart.get("available") or not chart.get("atr14") or not chart.get("price"):
        return []
    keys = {s["key"] for s in chart.get("signals", [])}
    price, atr = chart["price"], chart["atr14"]
    above200 = chart.get("sma200") is None or price > chart["sma200"]
    blocked = keys & {"distribution", "death_cross", "overbought"}
    found = []
    if not blocked:
        if "pullback" in keys:
            ref = min(price, chart.get("sma20") or price)
            found.append(("pullback", ref * 0.995, price * 1.005))
        if "breakout" in keys and chart.get("trend") != "downtrend" and (chart.get("rsi14") or 50) < 80:
            found.append(("breakout", price * 0.99, price * 1.02))
        if "macd_bull_cross" in keys and chart.get("trend") == "uptrend":
            found.append(("trend_turn", price * 0.99, price * 1.01))
    if "oversold_bounce" in keys and above200 and "death_cross" not in keys:
        found.append(("bounce", price * 0.99, price * 1.01))
    out = []
    for kind, lo, hi in found:
        r = rules["setups"][kind]
        if not r.get("enabled", True):
            continue
        entry = (lo + hi) / 2
        stop = entry - r["stopAtr"] * atr
        risk = entry - stop
        if risk <= 0 or stop <= 0:
            continue
        quality = []
        if kind == "breakout" and "breakout_volume" in keys:
            quality.append("on heavy volume")
        if "accumulation" in keys:
            quality.append("accumulation")
        if "tight_base" in keys:
            quality.append("from a tight base")
        out.append({"setup": kind, "label": SETUPS[kind], "style": r["style"], "styleLabel": STYLES[r["style"]],
                    "entryLow": round(lo, 2), "entryHigh": round(hi, 2), "entry": round(entry, 2),
                    "stop": round(stop, 2), "target": round(entry + r["targetR"] * risk, 2),
                    "riskPerShare": round(risk, 2), "targetR": r["targetR"], "maxDays": r["maxDays"],
                    "quality": quality})
    return out


def size(setup: dict, budget: dict, account_value: float, max_position_pct: float) -> dict:
    """Shares so that hitting the stop loses about the risk budget, capped at the max position size."""
    by_risk = math.floor(budget["riskDollars"] / setup["riskPerShare"]) if setup["riskPerShare"] else 0
    by_cap = math.floor(account_value * max_position_pct / 100 / setup["entry"]) if setup["entry"] else 0
    shares = max(0, min(by_risk, by_cap))
    note = None
    if shares == 0:
        note = "Too pricey for this risk budget: one share risks more than the budget."
    elif by_cap < by_risk:
        note = f"Capped at {max_position_pct:.0f}% of the account."
    return {"shares": shares, "cost": round(shares * setup["entry"], 2),
            "riskDollars": round(shares * setup["riskPerShare"], 2), "sizeNote": note}


def rank_setups(candidates: list[dict], charts: dict, rules: dict, budget: dict, account_value: float,
                held: set[str], stats: dict) -> list[dict]:
    """Every setup found among the candidates, best first: trait score, then chart strength, then the setup's record."""
    out = []
    for c in candidates:
        sym = c["symbol"]
        for s in detect(charts.get(sym) or {}, rules):
            st = stats.get(s["setup"]) or {}
            out.append({"symbol": sym, "description": c.get("description"), "sector": c.get("sector"),
                        "score": c.get("score"), "pythonRank": c.get("pythonRank"), "held": sym in held,
                        "signalScore": (charts.get(sym) or {}).get("signalScore"), **s,
                        **size(s, budget, account_value, rules["maxPositionPct"]),
                        "record": {"n": st.get("n", 0), "avgR": st.get("avgR"), "winRate": st.get("winRate")}})
    edge = lambda x: (x["record"]["avgR"] or 0) if x["record"]["n"] >= 20 else 0  # noqa: E731
    out.sort(key=lambda x: -((x["score"] or 0) + 0.15 * (x["signalScore"] or 0) + 0.5 * edge(x)))
    seen, best = set(), []
    for x in out:  # one setup per stock: its best
        if x["symbol"] not in seen:
            seen.add(x["symbol"])
            best.append(x)
    return best


def live_setups(setups: list[dict], quotes: dict) -> list[dict]:
    """Check each setup against the price now: in its buy range, below it, above it (missed: don't chase) or under
    its stop (the idea is off, dropped). Buyable ones first, then the closest to their range."""
    out = []
    for s in setups:
        px = (quotes.get(s["symbol"]) or {}).get("price") or (quotes.get(s["symbol"]) or {}).get("last")
        s = {**s, "livePrice": px}
        if not px:
            s["zone"] = "unknown"
        elif s.get("stop") and px <= s["stop"]:
            continue
        elif px > s["entryHigh"]:
            s["zone"], s["abovePct"] = "above", round((px / s["entryHigh"] - 1) * 100, 1)
        elif px < s["entryLow"]:
            s["zone"] = "below"
        else:
            s["zone"] = "in"
        out.append(s)
    order = {"in": 0, "below": 1, "unknown": 2, "above": 3}
    return sorted(out, key=lambda s: (order[s["zone"]], s.get("abovePct") or 0))


def with_cash(setups: list[dict], cash: float) -> list[dict]:
    """How many shares your cash covers today (the rules' size can need more than you have)."""
    for s in setups:
        s["cashShares"] = max(0, min(s["shares"], math.floor((cash or 0) / s["entry"]))) if s.get("entry") else 0
    return setups


# --------------------------------------------------------------------------- holdings: tracking + plan

def update_tracks(positions: list[dict], charts: dict, rules: dict, today: str) -> dict:
    """Give every holding a stop (and a target and time limit if it came from a setup). Stops only move up.
    Positions that are gone are closed into the trade journal."""
    tracks = {t["id"]: t for t in storage.list_docs("tracks", limit=500)}
    held = {p["symbol"]: p for p in positions if p.get("symbol") and (p.get("quantity") or 0) > 0}
    recent = [s for s in storage.list_docs("setups", limit=500)
              if (date.fromisoformat(today) - date.fromisoformat(s["date"])).days <= 7]
    for sym, p in held.items():
        ch = charts.get(sym) or {}
        price = p.get("price") or ch.get("price")
        t = tracks.get(sym)
        if not t:
            match = next((s for s in recent if s["symbol"] == sym), None)
            if match:
                t = {"symbol": sym, "since": today, "entry": p.get("avgPrice") or price, "stop": match["stop"],
                     "initialStop": match["stop"], "target": match["target"], "setup": match["setup"],
                     "style": match["style"], "maxDays": match["maxDays"], "source": "setup"}
            else:
                stop = ch.get("suggestedStop") or (price * 0.9 if price else None)
                if stop and price and stop >= price:  # a starting stop above the price makes no sense
                    stop = round(price * 0.9, 2)
                t = {"symbol": sym, "since": today, "entry": p.get("avgPrice") or price, "stop": stop,
                     "initialStop": stop, "target": None, "setup": None, "style": None, "maxDays": None,
                     "source": "existing holding"}
        if ch.get("available") and price:  # trail: only up
            trail = price - rules["trailAtr"] * ch["atr14"]
            if t.get("stop") is None or trail > t["stop"]:
                t["stop"] = round(trail, 2)
        t["lastPrice"] = price
        t["highest"] = max(t.get("highest") or 0, price or 0)
        storage.put("tracks", t, sym)
    for sym, t in tracks.items():
        if sym not in held:
            risk = (t["entry"] - t["initialStop"]) if t.get("entry") and t.get("initialStop") else None
            exit_price = t.get("lastPrice")
            storage.put("journal", {**{k: v for k, v in t.items() if k not in ("id", "created_at", "updated_at", "_seq")},
                                    "closed": today, "exit": exit_price,
                                    "returnPct": round((exit_price / t["entry"] - 1) * 100, 2) if exit_price and t.get("entry") else None,
                                    "r": round((exit_price - t["entry"]) / risk, 2) if risk and exit_price else None})
            storage.delete("tracks", sym)
    return {t["id"]: t for t in storage.list_docs("tracks", limit=500)}


def plan_holdings(inputs: list[dict], positions: list[dict], charts: dict, tracks: dict, clusters: list[dict],
                  rules: dict, regime: str, today: str) -> list[dict]:
    """keep / add / trim / sell for every holding, with the reasons in plain words. First matching rule wins."""
    pos = {p["symbol"]: p for p in positions}
    cluster_of = {}
    for c in clusters or []:
        for s in c.get("symbols", []):
            cluster_of[s] = c
    out = []
    for item in inputs:
        sym = item["symbol"]
        ch = charts.get(sym) or {}
        t = tracks.get(sym) or {}
        p = pos.get(sym, {})
        price = p.get("price") or ch.get("price")
        keys = {s["key"] for s in ch.get("signals", [])}
        weight = item.get("weightPct") or 0
        pctile = item.get("percentileInUniverse")
        risk = (t["entry"] - t["initialStop"]) if t.get("entry") and t.get("initialStop") and t["entry"] > t["initialStop"] else None
        held_days = (date.fromisoformat(today) - date.fromisoformat(t["since"])).days if t.get("since") else 0
        action, why = "keep", []
        c = cluster_of.get(sym)
        if not ch.get("available") or not price:
            why.append("No chart data, so no rule applies.")
        elif t.get("stop") and price <= t["stop"]:
            action, why = "sell", [f"At or below its stop (${t['stop']:.2f})."]
        elif t.get("target") and price >= t["target"]:
            action, why = "trim", [f"Reached its target (${t['target']:.2f}): take half off and move the stop to your cost."]
        elif t.get("maxDays") and held_days * 5 / 7 >= t["maxDays"] and risk and (price - t["entry"]) < risk:
            action, why = "sell", [f"Time stop: about {round(held_days * 5 / 7)} trading days in and it hasn't gained 1R."]
        elif "downtrend" in keys and "below_200" in keys:
            action, why = "sell", ["Downtrend and below its 200-day average."]
        elif weight > rules["maxPositionPct"]:
            action, why = "trim", [f"Too big: {weight:.0f}% of the account (limit {rules['maxPositionPct']:.0f}%)."]
        elif c and c.get("weightPct", 0) > 50 and c.get("weakest") == sym:
            action, why = "trim", [f"Weakest of a group that moves together and is {c['weightPct']:.0f}% of the account."]
        elif pctile is not None and pctile < 25 and ch.get("trend") != "uptrend":
            action, why = "trim", [f"Weak traits (bottom {pctile}% of stocks this week) and no uptrend."]
        else:
            setups = [s for s in detect(ch, rules) if s["setup"] in ("pullback", "trend_turn")]
            if setups and weight < rules["addMaxWeightPct"] and (pctile is None or pctile >= 50) and regime != "risk-off":
                action, why = "add", [f"{setups[0]['label']}; room to add (it's {weight:.0f}% of the account)."]
            else:
                why.append("No rule says to change it." if ch.get("trend") != "downtrend" else
                           "Downtrend but still above its 200-day: watch the stop.")
        if "overbought" in keys and action == "keep":
            why.append("Overbought: don't add here.")
        out.append({"symbol": sym, "action": action, "why": why, "price": price, "stop": t.get("stop"),
                    "target": t.get("target"), "setup": t.get("setup"), "style": t.get("style"),
                    "since": t.get("since"), "heldDays": held_days, "weightPct": weight,
                    "unrealizedPLPct": item.get("unrealizedPLPct"), "percentile": pctile,
                    "sector": item.get("sector"), "trend": ch.get("trend"), "rsi14": ch.get("rsi14"),
                    "signals": [s["label"] for s in ch.get("signals", [])],
                    "stopDistancePct": round((price / t["stop"] - 1) * 100, 1) if t.get("stop") and price else None})
    order = {"sell": 0, "trim": 1, "add": 2, "keep": 3}
    return sorted(out, key=lambda x: (order[x["action"]], -(x["weightPct"] or 0)))


# --------------------------------------------------------------------------- the week's list (rule ratings)

def rate(c: dict, chart: dict, rules: dict) -> tuple[str, list[str]]:
    """strong_buy / buy / hold for a weekly-list candidate, with the reasons."""
    keys = {s["key"] for s in chart.get("signals", [])}
    setups = detect(chart, rules)
    why = [s["label"] for s in setups]
    if not chart.get("available"):
        return "hold", ["No chart read."]
    if keys & {"overbought", "distribution", "death_cross"} or chart.get("trend") == "downtrend":
        return "hold", [s["label"] for s in chart["signals"] if not s["bullish"]] or ["Wait for a better entry."]
    if setups and (c.get("pythonRank") or 99) <= 15:
        return "strong_buy", why
    if setups or (chart.get("trend") == "uptrend" and (chart.get("signalScore") or 0) >= 1):
        return "buy", why or ["Uptrend with supportive signals."]
    return "hold", ["No entry signal yet."]


def build_week_list(cands: dict, rules: dict) -> list[dict]:
    """The Monday top 25 by rule: strong buys, then buys, then holds; each by trait score."""
    rated = []
    for c in cands["candidates"]:
        chart = c.get("chart") or {}
        rating, why = rate(c, chart, rules)
        setups = detect(chart, rules)
        best = setups[0] if setups else None
        price = chart.get("price") or c.get("price")
        rated.append({"symbol": c["symbol"], "description": c.get("description"), "sector": c.get("sector"),
                      "rating": rating, "why": why, "score": c.get("score"), "pythonRank": c.get("pythonRank"),
                      "priceAtList": price, "setup": best and best["setup"], "style": best and best["style"],
                      "entryLow": best["entryLow"] if best else (round(chart["sma20"], 2) if chart.get("sma20") else None),
                      "entryHigh": best["entryHigh"] if best else price,
                      "stop": best["stop"] if best else chart.get("suggestedStop"),
                      "target": best and best["target"],
                      "signals": [s["key"] for s in chart.get("signals", [])], "chart": chart,
                      "factors": c.get("factors")})
    order = {"strong_buy": 0, "buy": 1, "hold": 2}
    rated.sort(key=lambda r: (order[r["rating"]], -(r["score"] or 0)))
    picks = rated[:pipeline.LIST_SIZE]
    for i, p in enumerate(picks):
        p["rank"] = i + 1
    return picks


# --------------------------------------------------------------------------- grading setups (in R)

def outcome(bars: list[dict], s: dict) -> dict | None:
    """Replay daily bars after the signal: did it fill in its entry range within 3 days, then hit the stop,
    the target, or run out of time? Returns R (profit / risk per share), or None if it's still open."""
    after = [b for b in bars if b["t"] > s["t"]]
    entry_bar = None
    for i, b in enumerate(after[:ENTRY_WINDOW_DAYS]):
        lo, hi = b.get("low") or b["close"], b.get("high") or b["close"]
        if lo <= s["entryHigh"] and hi >= s["entryLow"]:
            entry_bar = i
            break
    if entry_bar is None:
        return {"status": "missed"} if len(after) >= ENTRY_WINDOW_DAYS else None
    entry = min(max(s["entry"], (after[entry_bar].get("low") or after[entry_bar]["close"])),
                after[entry_bar].get("high") or after[entry_bar]["close"])
    risk = entry - s["stop"]
    if risk <= 0:
        return {"status": "missed"}
    for j, b in enumerate(after[entry_bar:entry_bar + s["maxDays"]]):
        lo, hi = b.get("low") or b["close"], b.get("high") or b["close"]
        if lo <= s["stop"]:  # if both are touched the same day, assume the stop came first
            return {"status": "stopped", "r": -1.0, "days": j + 1}
        if hi >= s["target"]:
            return {"status": "target", "r": round((s["target"] - entry) / risk, 2), "days": j + 1}
    window = after[entry_bar:entry_bar + s["maxDays"]]
    if len(window) < s["maxDays"]:
        return None
    return {"status": "time", "r": round((window[-1]["close"] - entry) / risk, 2), "days": s["maxDays"]}


def setup_stats(rows: list[dict]) -> dict:
    out = {}
    for kind in SETUPS:
        rs = [r["r"] for r in rows if r.get("setup") == kind and r.get("r") is not None]
        out[kind] = {"n": len(rs), "avgR": round(sum(rs) / len(rs), 2) if rs else None,
                     "winRate": round(100 * sum(r > 0 for r in rs) / len(rs)) if rs else None,
                     "missed": sum(1 for r in rows if r.get("setup") == kind and r.get("status") == "missed")}
    return out


def log_setups(ranked: list[dict], today: str, t_ms: float) -> int:
    """Remember today's setups (one per symbol and setup type per week) so they can be graded."""
    n = 0
    for s in ranked:
        sid = f"{pipeline.week_of(date.fromisoformat(today))}:{s['symbol']}:{s['setup']}"
        if storage.get("setups", sid):
            continue
        storage.put("setups", {k: s[k] for k in ("symbol", "setup", "style", "entryLow", "entryHigh", "entry", "stop",
                                                  "target", "maxDays", "targetR", "score")}
                    | {"date": today, "t": t_ms, "resolved": False}, sid)
        n += 1
    for old in storage.list_docs("setups", limit=5000)[2000:]:
        storage.delete("setups", old["id"])
    return n


async def grade_setups(market_data) -> int:
    open_ = [s for s in storage.list_docs("setups", limit=5000) if not s.get("resolved")]
    if not open_:
        return 0
    hist = await market_data.histories(list({s["symbol"] for s in open_}))
    hist.pop("_errors", None)
    done = 0
    for s in open_:
        res = outcome(hist.get(s["symbol"]) or [], s)
        if res:
            storage.put("setups", {**s, **res, "resolved": True}, s["id"])
            done += 1
    return done


def live_stats() -> dict:
    return setup_stats([s for s in storage.list_docs("setups", limit=5000) if s.get("resolved")])


# --------------------------------------------------------------------------- alerts

def alerts(plan: list[dict], ranked: list[dict], quotes: dict, max_open: int = 5) -> list[dict]:
    """Short messages worth a push notification. Symbols and % only (no dollar amounts or account values)."""
    out = []
    for h in plan:
        if h["action"] == "sell" and h["why"]:
            out.append({"key": f"sell:{h['symbol']}:{h['why'][0][:20]}", "level": "high",
                        "text": f"{h['symbol']}: sell. {h['why'][0]}"})
        elif h["action"] == "trim" and "target" in " ".join(h["why"]):
            out.append({"key": f"target:{h['symbol']}", "level": "medium", "text": f"{h['symbol']}: target reached, take half."})
    open_slots = max(0, max_open - sum(1 for h in plan if h.get("setup")))
    for s in [x for x in ranked if not x["held"]][:open_slots]:
        price = (quotes.get(s["symbol"]) or {}).get("price")
        if price and s["entryLow"] <= price <= s["entryHigh"]:
            out.append({"key": f"entry:{s['symbol']}:{s['setup']}", "level": "medium",
                        "text": f"{s['symbol']} is in its buy range ({s['label'].lower()}, {s['styleLabel']})."})
    return out


def new_alerts(items: list[dict], today: str) -> list[dict]:
    """Only alerts not already sent today."""
    sent = storage.get("alerts_sent", today) or {"keys": []}
    fresh = [a for a in items if a["key"] not in sent["keys"]]
    if fresh:
        storage.put("alerts_sent", {"keys": sent["keys"] + [a["key"] for a in fresh]}, today)
    for old in storage.list_docs("alerts_sent", limit=50)[5:]:
        storage.delete("alerts_sent", old["id"])
    return fresh


def now_et() -> datetime:
    return datetime.now(ET)


def market_t_ms(d: date) -> float:
    """Epoch ms for a trading day's close, matching the bars' timestamps closely enough to compare dates."""
    return datetime.combine(d, datetime.min.time()).replace(hour=16, tzinfo=ET).timestamp() * 1000 - 1

