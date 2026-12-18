"""Your accounts (Schwab or demo) and the calls the rules make, graded against the S&P 500."""
import time

from . import config, demo_data, market_data, schwab_client as schwab, storage


async def accounts() -> list[dict]:
    return demo_data.accounts() if config.DEMO_MODE else await schwab.get_accounts()


def combine(accts: list[dict]) -> dict:
    """All accounts merged into one view (same symbol across accounts is summed)."""
    totals = {"value": 0.0, "cash": 0.0, "buyingPower": 0.0, "dayPL": 0.0, "unrealizedPL": 0.0}
    by_sym: dict[str, dict] = {}
    for a in accts:
        for k in totals:
            totals[k] += a["totals"].get(k) or 0
        for p in a["positions"]:
            m = by_sym.setdefault(p["symbol"], {**p, "quantity": 0, "marketValue": 0, "dayPL": 0, "unrealizedPL": 0})
            m["quantity"] += p["quantity"] or 0
            m["marketValue"] += p["marketValue"] or 0
            m["dayPL"] += p["dayPL"] or 0
            m["unrealizedPL"] += p["unrealizedPL"] or 0
    positions = sorted(by_sym.values(), key=lambda p: -p["marketValue"])
    for p in positions:
        p["weight"] = p["marketValue"] / totals["value"] * 100 if totals["value"] else 0
        cost = p["marketValue"] - p["unrealizedPL"]
        p["unrealizedPLPct"] = p["unrealizedPL"] / cost * 100 if cost else None
    prev = totals["value"] - totals["dayPL"]
    totals["dayPLPct"] = totals["dayPL"] / prev * 100 if prev else 0
    return {"totals": totals, "positions": positions}


# --------------------------------------------------------------------------- prediction scorecard

DEFAULT_HORIZON_DAYS = 20  # trading days


async def record_prediction(symbol: str, direction: str, source: str, summary: str, *, feature_id: str = "",
                            feature_version: int | None = None, horizon_days: int = DEFAULT_HORIZON_DAYS,
                            confidence: str = "", reasoning: str = "", run_id: str = "", kind: str = "stock",
                            trials: dict | None = None, method_version: int | None = None,
                            resolve_at: float | None = None, extra: dict | None = None) -> dict | None:
    """Remember a call (bullish/bearish on a stock) so it can be graded against the S&P 500 later.
    resolve_at (epoch seconds) grades it at that moment's close instead (the weekly list: Friday's close)."""
    q = await market_data.fundamentals([symbol, "SPY"])
    price, spy = q.get(symbol, {}).get("price"), q.get("SPY", {}).get("price")
    if not price or not spy:
        return None
    return storage.put("predictions", {
        "symbol": symbol, "direction": direction, "source": source, "summary": summary[:300],
        "priceAtCall": price, "spyAtCall": spy, "featureId": feature_id, "featureVersion": feature_version,
        "horizonDays": max(1, min(120, int(horizon_days or DEFAULT_HORIZON_DAYS))), "confidence": confidence,
        "reasoning": reasoning[:600], "runId": run_id, "resolved": False,
        "kind": kind, "trials": trials or {}, "methodVersion": method_version,
        **({"resolveAt": resolve_at} if resolve_at else {}), **(extra or {}),
    })


def _calendar_days(trading_days: int) -> float:
    return trading_days * 7 / 5


def _close_on_or_after(hist: list[dict], t_ms: float) -> float | None:
    return next((p["close"] for p in hist if p["t"] >= t_ms), None)


def _edge(p: dict, price: float, spy: float) -> dict:
    ret = (price / p["priceAtCall"] - 1) * 100
    spy_ret = (spy / p["spyAtCall"] - 1) * 100
    edge = (ret - spy_ret) * (1 if p["direction"] == "bullish" else -1)
    return {"returnPct": round(ret, 2), "spyReturnPct": round(spy_ret, 2), "edgePct": round(edge, 2)}


async def resolve_predictions() -> int:
    """Grade every call whose horizon has passed, using the closing price on the horizon date.
    Results are saved permanently on the prediction, so they're never recomputed or lost."""
    from . import pipeline  # noqa: PLC0415  (pipeline doesn't import services; kept local to stay light)

    def is_due(p):
        if p.get("resolveAt"):
            return time.time() >= p["resolveAt"]
        return time.time() - p["created_at"] >= _calendar_days(p.get("horizonDays") or DEFAULT_HORIZON_DAYS) * 86400

    due = [p for p in storage.list_docs("predictions", limit=5000) if not p.get("resolved") and is_due(p)]
    if not due:
        return 0
    hist = await market_data.histories(list({p["symbol"] for p in due} | {"SPY"}))
    done = 0
    for p in due:
        if p.get("resolveAt"):  # the close on that day, once it's published
            price = pipeline.close_at(hist.get(p["symbol"]) or [], p["resolveAt"])
            spy = pipeline.close_at(hist.get("SPY") or [], p["resolveAt"])
        else:
            end_ms = (p["created_at"] + _calendar_days(p.get("horizonDays") or DEFAULT_HORIZON_DAYS) * 86400) * 1000
            price = _close_on_or_after(hist.get(p["symbol"]) or [], end_ms)
            spy = _close_on_or_after(hist.get("SPY") or [], end_ms)
        if not price or not spy:
            continue
        storage.put("predictions", {**p, **_edge(p, price, spy), "resolved": True, "priceAtResolve": price,
                                    "resolvedAt": time.time()}, p["id"])
        done += 1
    return done


def stats(rows: list[dict]) -> dict:
    graded = [r for r in rows if r.get("resolved")]
    edges = [r["edgePct"] for r in graded]
    return {"calls": len(rows), "graded": len(graded),
            "hitRate": round(sum(e > 0 for e in edges) / len(edges) * 100, 1) if edges else None,
            "avgEdgePct": round(sum(edges) / len(edges), 2) if edges else None}


def scorecard(limit: int = 1000) -> dict:
    preds = storage.list_docs("predictions", limit=limit)
    kinds = sorted({p.get("kind") or "stock" for p in preds})
    return {"summary": stats(preds), "byKind": {k: stats([p for p in preds if (p.get("kind") or "stock") == k]) for k in kinds},
            "recent": [{k: p.get(k) for k in ("symbol", "kind", "direction", "source", "summary", "priceAtCall", "edgePct",
                                              "returnPct", "spyReturnPct", "resolved", "created_at", "rating", "setup")}
                       for p in preds[:60]]}
