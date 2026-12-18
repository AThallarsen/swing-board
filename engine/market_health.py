"""Market health: a transparent composite score computed in Python from price data.

Each component is a documented formula on ETF / index prices mapped onto 0-100.
Claude may *interpret* the result but never produces the numbers. Component
weights are a versioned "methodology": changes are recorded, never silent, and
can be reverted from the Strategy Lab.
"""
from statistics import mean

from . import market_data, storage

DEFAULT_WEIGHTS = {"trend": 20, "momentum": 15, "breadth": 20, "volatility": 20, "credit": 15, "rotation": 10}

COMPONENTS = {
    "trend": ("Trend", "S&P 500 (SPY) vs its 50- and 200-day averages. +10% above the 200-day scores 100, 10% below scores 0."),
    "momentum": ("Momentum", "3-month return of SPY (±10% range) and Nasdaq-100 (QQQ, ±12% range), averaged."),
    "breadth": ("Breadth", "Share of the 11 sector ETFs above their 50-day average, averaged with equal-weight (RSP) vs cap-weight (SPY) 3-month performance (±5%)."),
    "volatility": ("Volatility", "VIX level: 12 or lower scores 100, 35 or higher scores 0 (falls back to SPY's 20-day realized volatility)."),
    "credit": ("Credit & risk appetite", "High-yield bonds (HYG) vs Treasuries (IEF), 3-month relative return (±4%)."),
    "rotation": ("Sector rotation", "Growth sectors (XLK, XLY) vs defensive (XLU, XLP), 3-month relative return (±8%)."),
}
NOT_YET = [
    {"key": "economy", "label": "Economic conditions", "needs": "an economic data source (CPI, jobs, PMI)"},
    {"key": "earnings", "label": "Earnings outlook", "needs": "an earnings-estimates data source"},
    {"key": "valuation", "label": "Valuation", "needs": "index P/E and earnings data"},
]
BANDS = [(80, "Strong"), (65, "Constructive"), (50, "Neutral"), (35, "Cautious"), (0, "Weak")]


def scale(x: float, lo: float, hi: float) -> float:
    """Linear map of x from [lo, hi] onto [0, 100], clipped."""
    return max(0.0, min(100.0, (x - lo) / (hi - lo) * 100))


def band(score: float) -> str:
    return next(label for floor, label in BANDS if score >= floor)


# --------------------------------------------------------------------------- methodology

def active_methodology() -> dict:
    current = storage.get("settings", "methodology_active")
    if current:
        doc = storage.get("methodology", current["version_id"])
        if doc:
            return doc
    return {"id": "default", "version": 1, "weights": DEFAULT_WEIGHTS, "note": "Initial weights", "author": "system"}


def save_methodology(weights: dict, note: str, author: str) -> dict:
    clean = {k: max(0, min(100, int(weights.get(k, 0)))) for k in DEFAULT_WEIGHTS}
    if sum(clean.values()) == 0:
        raise ValueError("At least one weight must be above zero.")
    versions = storage.list_docs("methodology")
    doc = storage.put("methodology", {
        "version": max([v["version"] for v in versions] + [1]) + 1,
        "weights": clean, "note": note[:300], "author": author,
        "previous": active_methodology()["weights"],
    })
    storage.put("settings", {"version_id": doc["id"]}, "methodology_active")
    return doc


def activate_methodology(version_id: str) -> dict:
    if version_id == "default":
        storage.delete("settings", "methodology_active")
        return active_methodology()
    if not storage.get("methodology", version_id):
        raise KeyError(version_id)
    storage.put("settings", {"version_id": version_id}, "methodology_active")
    return active_methodology()


# --------------------------------------------------------------------------- engine

def _closes(series: list[dict]) -> list[float]:
    return [p["close"] for p in series]


def _ret(c: list[float], n: int) -> float:
    return c[-1] / c[-1 - n] - 1


def _components_at(h: dict[str, list[float]]) -> dict[str, dict]:
    """Compute every component from close arrays that end on the evaluation day."""
    out = {}
    spy = h["SPY"]
    ma50, ma200 = mean(spy[-50:]), mean(spy[-200:])
    above200, above50 = spy[-1] / ma200 - 1, spy[-1] / ma50 - 1
    out["trend"] = {"score": (scale(above200, -0.10, 0.10) + scale(above50, -0.05, 0.05)) / 2,
                    "inputs": {"SPY vs 200-day": f"{above200:+.1%}", "SPY vs 50-day": f"{above50:+.1%}"}}

    r_spy, r_qqq = _ret(spy, 63), _ret(h["QQQ"], 63)
    out["momentum"] = {"score": (scale(r_spy, -0.10, 0.10) + scale(r_qqq, -0.12, 0.12)) / 2,
                       "inputs": {"SPY 3-month": f"{r_spy:+.1%}", "QQQ 3-month": f"{r_qqq:+.1%}"}}

    sectors = [s for s in market_data.SECTOR_ETFS if s in h]
    if sectors:
        pct_above = sum(1 for s in sectors if h[s][-1] > mean(h[s][-50:])) / len(sectors)
        rel = _ret(h["RSP"], 63) - r_spy if "RSP" in h else 0.0
        out["breadth"] = {"score": (pct_above * 100 + scale(rel, -0.05, 0.05)) / 2,
                          "inputs": {"Sectors above 50-day": f"{round(pct_above * len(sectors))} of {len(sectors)}",
                                     "Equal- vs cap-weight 3-month": f"{rel:+.1%}"}}

    if "$VIX" in h:
        vix = h["$VIX"][-1]
        out["volatility"] = {"score": scale(-vix, -35, -12), "inputs": {"VIX": f"{vix:.1f}"}}
    else:
        daily = [b / a - 1 for a, b in zip(spy[-21:], spy[-20:])]
        rv = (sum((d - mean(daily)) ** 2 for d in daily) / (len(daily) - 1)) ** 0.5 * 252 ** 0.5
        out["volatility"] = {"score": scale(-rv, -0.35, -0.08), "inputs": {"SPY 20-day realized vol": f"{rv:.1%}"}}

    if "HYG" in h and "IEF" in h:
        rel = _ret(h["HYG"], 63) - _ret(h["IEF"], 63)
        out["credit"] = {"score": scale(rel, -0.04, 0.04), "inputs": {"HYG vs IEF 3-month": f"{rel:+.1%}"}}

    if all(s in h for s in ("XLK", "XLY", "XLU", "XLP")):
        rel = (_ret(h["XLK"], 63) + _ret(h["XLY"], 63)) / 2 - (_ret(h["XLU"], 63) + _ret(h["XLP"], 63)) / 2
        out["rotation"] = {"score": scale(rel, -0.08, 0.08), "inputs": {"Growth vs defensive 3-month": f"{rel:+.1%}"}}
    return out


def _composite(comps: dict, weights: dict) -> float:
    used = {k: w for k, w in weights.items() if k in comps and w > 0}
    total = sum(used.values())
    return sum(comps[k]["score"] * w for k, w in used.items()) / total if total else 0.0


async def compute(history_days: int = 60) -> dict:
    hist = await market_data.histories(market_data.MARKET_SYMBOLS)
    errors = hist.pop("_errors", {})
    if "SPY" not in hist or "QQQ" not in hist:
        return {"available": False, "errors": errors}
    closes = {s: _closes(v) for s, v in hist.items()}
    n = min(len(c) for c in closes.values())
    closes = {s: c[-n:] for s, c in closes.items()}  # same length, aligned at the most recent day
    times = [p["t"] for p in hist["SPY"]][-n:]

    method = active_methodology()
    comps = _components_at(closes)
    score = _composite(comps, method["weights"])

    series = []
    for end in range(max(201, n - history_days), n + 1):
        cs = _components_at({s: c[:end] for s, c in closes.items()})
        series.append({"t": times[end - 1], "score": round(_composite(cs, method["weights"]), 1)})

    return {
        "available": True,
        "asOf": times[-1],
        "score": round(score, 1),
        "band": band(score),
        "components": [
            {"key": k, "label": COMPONENTS[k][0], "definition": COMPONENTS[k][1],
             "score": round(comps[k]["score"], 1), "weight": method["weights"].get(k, 0), "inputs": comps[k]["inputs"]}
            for k in COMPONENTS if k in comps
        ],
        "notYetMeasured": NOT_YET,
        "history": series,
        "methodology": {"version": method["version"], "id": method["id"]},
        "errors": errors,
    }
