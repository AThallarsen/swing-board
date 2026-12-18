"""Sample data for DEMO mode (no Schwab credentials configured).

Everything here is made up so the interface can be explored before the
Schwab app is approved. The UI shows a DEMO banner whenever this is used.
"""
import math
import random
import time

_HOLDINGS = [
    # symbol, description, type, qty, avg cost, price, day change %
    ("VTI", "VANGUARD TOTAL STOCK MARKET ETF", "COLLECTIVE_INVESTMENT", 120, 228.40, 301.15, 0.42),
    ("AAPL", "APPLE INC", "EQUITY", 85, 171.20, 236.80, -0.65),
    ("MSFT", "MICROSOFT CORP", "EQUITY", 40, 342.10, 468.25, 1.12),
    ("NVDA", "NVIDIA CORP", "EQUITY", 150, 61.30, 141.90, 2.35),
    ("AMZN", "AMAZON.COM INC", "EQUITY", 60, 151.75, 214.40, -0.21),
    ("SCHD", "SCHWAB US DIVIDEND EQUITY ETF", "COLLECTIVE_INVESTMENT", 300, 25.90, 28.65, 0.18),
    ("JPM", "JPMORGAN CHASE & CO", "EQUITY", 35, 168.00, 247.30, -1.04),
]


KNOWN = {h[0] for h in _HOLDINGS}


def _position(sym, desc, typ, qty, avg, price, day_pct, account_value):
    mv = qty * price
    cost = qty * avg
    day_pl = mv - mv / (1 + day_pct / 100)
    return {
        "symbol": sym, "description": desc, "assetType": typ, "quantity": qty,
        "avgPrice": avg, "price": price, "marketValue": round(mv, 2),
        "dayPL": round(day_pl, 2), "dayPLPct": day_pct,
        "unrealizedPL": round(mv - cost, 2), "unrealizedPLPct": (mv - cost) / cost * 100,
        "weight": mv / account_value * 100,
    }


def _account(acct_id, name, typ, holdings, cash):
    value = sum(h[3] * h[5] for h in holdings) + cash
    positions = [_position(*h, value) for h in holdings]
    day_pl = sum(p["dayPL"] for p in positions)
    return {
        "id": acct_id, "name": name, "type": typ,
        "totals": {
            "value": round(value, 2), "cash": cash, "buyingPower": cash * 2 if typ == "MARGIN" else cash,
            "dayPL": round(day_pl, 2), "dayPLPct": day_pl / (value - day_pl) * 100,
            "unrealizedPL": round(sum(p["unrealizedPL"] for p in positions), 2),
        },
        "positions": sorted(positions, key=lambda p: -p["marketValue"]),
        "trading": {"type": typ, "cashForTrading": cash, "roundTrips": 0, "closingOnly": False, "value": round(value, 2)},
    }


def accounts() -> list[dict]:
    return [
        _account("demo-1", "Margin ••••1234 (demo)", "MARGIN", _HOLDINGS[:5], 8420.55),
        _account("demo-2", "Roth IRA ••••5678 (demo)", "CASH", _HOLDINGS[5:], 1310.00),
    ]


def quotes(symbols: list[str]) -> dict:
    by_sym = {h[0]: h for h in _HOLDINGS}
    out = {}
    for s in symbols:
        h = by_sym.get(s)
        price = h[5] if h else 100.0
        pct = h[6] if h else 0.0
        out[s] = {
            "symbol": s, "description": h[1] if h else s, "last": price,
            "change": round(price - price / (1 + pct / 100), 2), "changePct": pct,
            "bid": round(price - 0.02, 2), "ask": round(price + 0.02, 2),
            "high52": round(price * 1.12, 2), "low52": round(price * 0.71, 2), "volume": 12_345_678,
        }
    return out


def price_history(symbol: str, rng: str) -> list[dict]:
    points = {"1D": 78, "5D": 65, "1M": 22, "6M": 126, "1Y": 252, "5Y": 260}[rng]
    step_ms = {"1D": 300_000, "5D": 1_800_000, "1M": 86_400_000, "6M": 86_400_000,
               "1Y": 86_400_000, "5Y": 604_800_000}[rng]
    end = quotes([symbol])[symbol]["last"]
    rnd = random.Random(f"{symbol}-{rng}")
    vals, v = [], end
    for _ in range(points):
        vals.append(v)
        v = v / (1 + rnd.gauss(0.0004, 0.012) + 0.002 * math.sin(len(vals) / 9))
    vals.reverse()
    now = int(time.time() * 1000)
    return [{"t": now - (points - 1 - i) * step_ms, "close": round(c, 2)} for i, c in enumerate(vals)]


def orders(days: int) -> list[dict]:
    now = time.time()
    rows = [
        ("NVDA", "BUY", 25, 25, "LIMIT", 132.50, "FILLED", 2),
        ("AAPL", "SELL", 15, 0, "LIMIT", 250.00, "WORKING", 0),
        ("SCHD", "BUY", 100, 100, "MARKET", None, "FILLED", 9),
        ("JPM", "BUY", 10, 0, "STOP_LIMIT", 235.00, "CANCELED", 15),
    ]
    out = []
    for i, (sym, ins, q, f, t, p, st, ago) in enumerate(rows):
        if ago <= days:
            out.append({
                "id": 1000 + i, "account": "••••1234", "symbol": sym, "instruction": ins,
                "quantity": q, "filled": f, "type": t, "price": p, "status": st,
                "entered": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(now - ago * 86400)),
            })
    return out
