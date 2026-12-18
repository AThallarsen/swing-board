"""Weekly self-tuning (Saturday, .github/workflows/tune.yml). Changes a rule only when it does better on past
data in BOTH the older and the recent half, so it can't just fit one stretch of luck.

1. Swing setups: replays every setup on the past year of daily bars for the whole universe, then tries other
   stop / target sizes per setup. Turns a setup off if it has lost money in both halves, and back on
   if better settings make money in both.
2. Playbook (which stock traits count in each kind of market): tries moving 5% of weight between two
   price-based traits, using about 5 years of weekly prices (pipeline.test_change).

At most one playbook change and one rules change per week. Every change is a new version with its evidence.
"""
import asyncio
import os
import itertools
import time

import build
from engine import market_data, pipeline, storage, swing

STOP_GRID = [1.0, 1.5, 2.0, 2.5, 3.0]
TARGET_GRID = [1.5, 2.0, 2.5, 3.0]
MIN_PER_HALF = 30
MIN_GAIN_R = 0.05
LOOKBACK = 200  # trading days replayed


def signals_from_history(hist: dict[str, list[dict]], rules: dict) -> list[dict]:
    """Every setup the rules would have flagged on each past day (entry range from that day's chart read)."""
    loose = {**rules, "setups": {k: {**v, "enabled": True} for k, v in rules["setups"].items()}}
    out = []
    for sym, bars in hist.items():
        if len(bars) < 120:
            continue
        start = max(60, len(bars) - LOOKBACK)
        last = None
        for i in range(start, len(bars) - 1):
            ch = pipeline.technicals(bars[:i + 1])
            for s in swing.detect(ch, loose):
                key = (s["setup"])
                if last and last.get(key) and i - last[key] < 5:  # one signal per setup per week per stock
                    continue
                last = last or {}
                last[key] = i
                out.append({**s, "symbol": sym, "t": bars[i]["t"], "i": i, "atr": ch["atr14"]})
    return out


def evaluate(sigs: list[dict], hist: dict, stop_atr: float, target_r: float, max_days: int) -> list[float]:
    rs = []
    for s in sigs:
        stop = s["entry"] - stop_atr * s["atr"]
        risk = s["entry"] - stop
        res = swing.outcome(hist[s["symbol"]], {**s, "stop": stop, "target": s["entry"] + target_r * risk, "maxDays": max_days})
        if res and res.get("r") is not None:
            rs.append(res["r"])
    return rs


def halves(sigs: list[dict]) -> tuple[list[dict], list[dict]]:
    ts = sorted(s["t"] for s in sigs)
    if not ts:
        return [], []
    mid = ts[len(ts) // 2]
    return [s for s in sigs if s["t"] < mid], [s for s in sigs if s["t"] >= mid]


def stat(rs: list[float]) -> dict:
    return {"n": len(rs), "avgR": round(sum(rs) / len(rs), 3) if rs else None,
            "winRate": round(100 * sum(r > 0 for r in rs) / len(rs)) if rs else None}


# Frozen by default: ~30 trades per half-window is too few to tell a better setting from luck (see the research
# report). It still runs and reports what it *would* change; set TUNE_ADOPT=1 to let it change the rules again.
ADOPT = os.getenv("TUNE_ADOPT") == "1"


async def tune_setups(hist: dict) -> dict:
    doc = swing.active_rules()
    rules = doc["rules"]
    sigs = signals_from_history(hist, rules)
    report, new_setups, changes = {}, {k: dict(v) for k, v in rules["setups"].items()}, []
    for kind, cfg in rules["setups"].items():
        ks = [s for s in sigs if s["setup"] == kind]
        older, recent = halves(ks)
        cur = (stat(evaluate(older, hist, cfg["stopAtr"], cfg["targetR"], cfg["maxDays"])),
               stat(evaluate(recent, hist, cfg["stopAtr"], cfg["targetR"], cfg["maxDays"])))
        best = None
        for sa, tr in itertools.product(STOP_GRID, TARGET_GRID):
            a = stat(evaluate(older, hist, sa, tr, cfg["maxDays"]))
            b = stat(evaluate(recent, hist, sa, tr, cfg["maxDays"]))
            if a["n"] < MIN_PER_HALF or b["n"] < MIN_PER_HALF:
                continue
            if best is None or min(a["avgR"], b["avgR"]) > min(best[2]["avgR"], best[3]["avgR"]):
                best = (sa, tr, a, b)
        report[kind] = {"current": {"stopAtr": cfg["stopAtr"], "targetR": cfg["targetR"], "older": cur[0], "recent": cur[1]},
                        "best": best and {"stopAtr": best[0], "targetR": best[1], "older": best[2], "recent": best[3]},
                        "signals": len(ks)}
        enough = cur[0]["n"] >= MIN_PER_HALF and cur[1]["n"] >= MIN_PER_HALF
        if not enough:
            continue
        if cfg.get("enabled", True) and cur[0]["avgR"] < 0 and cur[1]["avgR"] < 0 and not (best and min(best[2]["avgR"], best[3]["avgR"]) > 0):
            new_setups[kind]["enabled"] = False
            changes.append(f"{kind}: off (lost money in both halves: {cur[0]['avgR']}R, {cur[1]['avgR']}R)")
        elif best and best[2]["avgR"] > (cur[0]["avgR"] + MIN_GAIN_R) and best[3]["avgR"] > (cur[1]["avgR"] + MIN_GAIN_R):
            new_setups[kind].update(stopAtr=best[0], targetR=best[1])
            if not cfg.get("enabled", True) and min(best[2]["avgR"], best[3]["avgR"]) > 0.1:
                new_setups[kind]["enabled"] = True
            changes.append(f"{kind}: stop {cfg['stopAtr']}→{best[0]} ATR, target {cfg['targetR']}→{best[1]}R "
                           f"({cur[0]['avgR']}→{best[2]['avgR']}R older, {cur[1]['avgR']}→{best[3]['avgR']}R recent)")
    storage.put("meta", {"at": time.time(), "report": report, "signals": len(sigs), "frozen": not ADOPT,
                         "wouldChange": changes if not ADOPT else []}, "swing_backtest")
    if changes:
        if ADOPT:
            swing.save_rules({**rules, "setups": new_setups}, "; ".join(changes), "weekly tune", {"report": report})
    return {"changes": changes, "report": report}


def playbook_candidates(cur: dict) -> list[dict]:
    out = []
    for reg in pipeline.REGIMES:
        for a, b in itertools.permutations(pipeline.PRICE_FACTORS, 2):
            if cur[reg].get(a, 0) >= 0.05:
                w = {r: dict(v) for r, v in cur.items()}
                w[reg][a] = round(w[reg][a] - 0.05, 3)
                w[reg][b] = round(w[reg].get(b, 0) + 0.05, 3)
                out.append({"weights": w, "note": f"{reg}: 5% from {a} to {b}"})
    return out


async def tune_playbook() -> dict:
    cur = pipeline.active_playbook()["weights"]
    base = await pipeline.backtest(cur)
    scored = []
    for c in playbook_candidates(cur):
        r = await pipeline.backtest(c["weights"])
        if all(r[h]["avgExcessPct"] is not None and base[h]["avgExcessPct"] is not None and r[h]["avgExcessPct"] > base[h]["avgExcessPct"]
               for h in ("older", "recent")):
            scored.append((min(r["older"]["avgExcessPct"] - base["older"]["avgExcessPct"],
                               r["recent"]["avgExcessPct"] - base["recent"]["avgExcessPct"]), c, r))
    if not scored:
        return {"changed": False, "tried": len(playbook_candidates(cur))}
    scored.sort(key=lambda x: -x[0])
    _, c, r = scored[0]
    test = await pipeline.test_change(c["weights"])
    if not test["passed"]:
        return {"changed": False, "best": c["note"], "why": "failed the full test (logged weeks)"}
    if ADOPT:
        pipeline.save_playbook(c["weights"], c["note"], "weekly tune", {"before": base["all"], "after": r["all"]})
    return {"changed": True, "change": c["note"], "before": base["all"], "after": r["all"]}


async def main():
    build.load_state()
    hist = await market_data.histories(market_data.SCREEN_UNIVERSE)
    hist.pop("_errors", None)
    t0 = time.time()
    s = await tune_setups(hist)
    print(f"setups: {s['changes'] or 'no change'} ({time.time() - t0:.0f}s)")
    try:
        p = await tune_playbook()
        print(f"playbook: {p}")
    except Exception as e:
        print(f"playbook: skipped ({type(e).__name__}: {e})")
    build.save_state()


if __name__ == "__main__":
    asyncio.run(main())
