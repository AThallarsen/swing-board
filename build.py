"""Builds the site: pulls Schwab data, runs the engines and the swing rules, encrypts the result into site/.

Runs in GitHub Actions on a schedule (see .github/workflows/build.yml):
- full  (once each weekday morning, ~9:15 am ET): the 515-stock universe, market grade, sectors, chart reads,
         swing setups, a plan for every holding; on Monday (or the first run of a week) the week's top 25.
- quick (every 30 minutes in market hours): your positions and prices, stops and targets, buy ranges, alerts.
- grade (after Friday's close): grades the week's picks, every setup (in R) and every logged week.

    python build.py                # picks the mode from the time of day (Eastern)
    python build.py --mode full    # force a mode
    DEMO_MODE=1 python build.py    # sample data, no Schwab account needed

The state (history and your Schwab login) is kept encrypted in .state/state.enc between runs (Actions cache),
and published as site/state.enc as a backup. The site data is encrypted with your passphrase.
"""
import argparse
import asyncio
import json
import os
import shutil
import sys
import time
import traceback
import urllib.request
from datetime import date, datetime
from pathlib import Path

from engine import (analytics, bot, collected, config, crypto, market_data, market_health, orders, pipeline, portfolio, schwab_client,
                    screener, sectors, storage, swing, token_store)

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
STATE_DIR = ROOT / ".state"
STATE_FILE = STATE_DIR / "state.enc"
TOKENS_FILE = STATE_DIR / "tokens.enc"
ET = pipeline.ET
QUICK_KEEP = ("plan", "inputs", "charts", "setups", "budget", "risk", "market", "sectorBoard", "health")


# --------------------------------------------------------------------------- state

def load_state() -> None:
    blob = None
    if STATE_FILE.exists():
        blob = STATE_FILE.read_bytes()
    elif os.getenv("SITE_URL"):
        try:  # the cache was evicted: fall back to the copy published with the site
            with urllib.request.urlopen(os.getenv("SITE_URL").rstrip("/") + "/state.enc", timeout=30) as r:
                blob = r.read()
            print("state: restored from the live site")
        except Exception as e:  # first run, or the site isn't up yet
            print(f"state: starting fresh ({type(e).__name__})")
    data = {}
    if blob and config.STATE_KEY and not blob.startswith(crypto.STATE_MAGIC):
        print("state: ignoring unencrypted demo data saved before the secrets were added; starting fresh")
        blob = None
    if blob:
        try:
            data = crypto.decrypt_state(blob, config.STATE_KEY) if config.STATE_KEY else json.loads(blob)
        except Exception:
            sys.exit("Saved state can't be opened with this STATE_KEY. If you changed the key on purpose, "
                     "delete the 'state-' caches under Actions > Caches and run again (history starts over).")
    storage.load(data)
    if TOKENS_FILE.exists():  # a newer Schwab login from the login workflow
        fresh = crypto.decrypt_state(TOKENS_FILE.read_bytes(), config.STATE_KEY)
        cur = token_store.load() or {}
        if fresh.get("refresh_issued_at", 0) > cur.get("refresh_issued_at", 0):
            token_store.save(fresh, refresh_issued_at=fresh["refresh_issued_at"])
            print("state: using the new Schwab login")


def save_state() -> bytes:
    STATE_DIR.mkdir(exist_ok=True)
    data = storage.dump()
    blob = crypto.encrypt_state(data, config.STATE_KEY) if config.STATE_KEY else json.dumps(data).encode()
    STATE_FILE.write_bytes(blob)
    return blob


FULL_AT = 9 * 60 + 31   # the day's full analysis: 9:31 am Eastern, just after the open


def pick_mode(now: datetime) -> str:
    st = storage.get("meta", "runs") or {}
    today = now.date().isoformat()
    if now.weekday() < 5 and now.hour * 60 + now.minute >= FULL_AT and st.get("lastFull") != today:
        return "full"
    if now.weekday() == 4 and now.hour * 60 + now.minute >= 16 * 60 + 15 and st.get("lastGrade") != today:
        return "grade"
    if not storage.get("meta", "last_full"):
        return "full"
    return "quick"


# --------------------------------------------------------------------------- steps

async def full(now: datetime, errors: list) -> dict:
    today = now.date().isoformat()
    rules = swing.active_rules()["rules"]
    accts = await portfolio.accounts()
    view = portfolio.combine(accts)
    positions, totals = bot.my_positions(view["positions"], bot.state()), view["totals"]
    held = {p["symbol"] for p in positions}

    reg = await pipeline.market_regime()
    week = pipeline.week_of(now.date())
    wl = storage.get("weekly_lists", week)
    if not wl:  # Monday, or the first full run of the week
        cands = await pipeline.prepare_week(today)
        picks = swing.build_week_list(cands, rules)
        wl = storage.put("weekly_lists", {"week": week, "date": today, "regime": cands["regime"], "sectors": cands["sectors"],
                                          "playbook": cands["playbook"], "poolSize": cands["poolSize"], "spy": cands["spy"],
                                          "pythonTop": cands["pythonTop"], "picks": [{k: v for k, v in p.items() if k != "chart"} for p in picks]},
                         week)
        for p in picks:  # graded at Friday's close against the S&P 500
            if p["rating"] in ("strong_buy", "buy"):
                await portfolio.record_prediction(p["symbol"], "bullish", "Weekly list", "; ".join(p["why"])[:300], kind="weekly",
                                                  resolve_at=pipeline.week_end(week).timestamp(),
                                                  extra={"week": week, "rank": p["rank"], "rating": p["rating"],
                                                         "signals": p["signals"], "setup": p["setup"]})
        print(f"week list: {len(picks)} picks for {week}")

    # setups: the week's candidates plus the best 100 trait scores anywhere in the universe
    snap = await screener.universe_snapshot()
    rows = snap["rows"]
    fz = pipeline.factor_scores(rows)
    weights = pipeline.active_playbook()["weights"][reg["regime"]]
    best = sorted((s for s, r in rows.items() if pipeline.eligible(r)), key=lambda s: -pipeline.composite(fz.get(s, {}), weights))
    rank_of = {s: i + 1 for i, s in enumerate(best)}
    cand_syms = list(dict.fromkeys([p["symbol"] for p in wl["picks"]] + best[:100]))
    cands = [{"symbol": s, "description": rows[s].get("description"), "sector": rows[s].get("sector"),
              "score": round(pipeline.composite(fz.get(s, {}), weights), 3), "pythonRank": rank_of.get(s)} for s in cand_syms]
    hist = await market_data.histories(cand_syms + list(held))
    hist.pop("_errors", None)
    charts = {s: pipeline.technicals(h) for s, h in hist.items()}
    budget = swing.risk_budget(reg["regime"], totals["value"])
    stats = swing.live_stats()
    ranked = swing.rank_setups(cands, charts, rules, budget, totals["value"], held, stats)
    swing.log_setups(ranked, today, swing.market_t_ms(now.date()))

    inputs = await pipeline.holdings_inputs(positions)
    risk = await analytics.analyze(positions, totals["cash"])
    clusters = annotate_clusters(risk.get("clusters") or [], inputs)
    tracks = swing.update_tracks(positions, charts, rules, today)
    plan = swing.plan_holdings(inputs, positions, charts, tracks, clusters, rules, reg["regime"], today)

    health = await market_health.compute()
    try:
        board = await sectors.board()
    except Exception as e:
        board, _ = {"sectors": []}, errors.append(f"sector board: {e}")
    keep_charts = {s: charts[s] for s in set(cand_syms[:60]) | held if s in charts}
    storage.put("meta", {"date": today, "plan": plan, "inputs": inputs, "charts": keep_charts, "setups": ranked[:40],
                         "budget": budget, "risk": slim_risk(risk), "market": reg, "health": slim_health(health),
                         "sectorBoard": board.get("sectors", [])}, "last_full")
    return {"view": view, "plan": plan, "tracks": tracks, "setups": ranked[:40], "budget": budget, "accounts": accts,
            "charts": charts, "regime": reg["regime"], "mine": held}


async def quick(now: datetime, errors: list) -> dict:
    """Prices and positions only: re-run the holding rules against the last full run's chart reads."""
    today = now.date().isoformat()
    rules = swing.active_rules()["rules"]
    last = storage.get("meta", "last_full") or {}
    accts = await portfolio.accounts()
    view = portfolio.combine(accts)
    positions = bot.my_positions(view["positions"], bot.state())
    charts = dict(last.get("charts") or {})
    missing = [p["symbol"] for p in positions if p["symbol"] not in charts]
    if missing:  # something new was bought since this morning
        hist = await market_data.histories(missing)
        hist.pop("_errors", None)
        charts.update({s: pipeline.technicals(h) for s, h in hist.items()})
    inputs = {i["symbol"]: i for i in last.get("inputs") or []}
    for p in positions:
        inputs[p["symbol"]] = {**inputs.get(p["symbol"], {"symbol": p["symbol"], "description": p.get("description")}),
                               "weightPct": round(p.get("weight") or 0, 1),
                               "unrealizedPLPct": round(p["unrealizedPLPct"], 1) if p.get("unrealizedPLPct") is not None else None}
    held = {p["symbol"] for p in positions}
    inputs = [v for k, v in inputs.items() if k in held]
    tracks = swing.update_tracks(positions, charts, rules, today)
    clusters = annotate_clusters((last.get("risk") or {}).get("clusters") or [], inputs)
    regime = (last.get("market") or {}).get("regime", "neutral")
    plan = swing.plan_holdings(inputs, positions, charts, tracks, clusters, rules, regime, today)
    setups = last.get("setups") or []
    for s in setups:
        s["held"] = s["symbol"] in held
    return {"view": view, "plan": plan, "tracks": tracks, "setups": setups, "budget": last.get("budget"), "accounts": accts,
            "charts": charts, "regime": regime, "mine": held}


async def grade(errors: list) -> dict:
    out = {}
    for name, fn in (("calls", portfolio.resolve_predictions), ("setups", lambda: swing.grade_setups(market_data)),
                     ("logged weeks", pipeline.resolve_logs)):
        try:
            out[name] = await fn()
        except Exception as e:
            errors.append(f"grading {name}: {str(e)[:200]}")
    return out


def annotate_clusters(clusters: list[dict], inputs: list[dict]) -> list[dict]:
    pct = {i["symbol"]: i.get("percentileInUniverse") for i in inputs}
    out = []
    for c in clusters:
        ranked = sorted(c["symbols"], key=lambda s: pct.get(s) if pct.get(s) is not None else 50)
        out.append({**c, "weightPct": c.get("weight"), "weakest": ranked[0] if ranked else None})
    return out


def slim_risk(r: dict) -> dict:
    return {k: r.get(k) for k in ("metrics", "risk", "clusters", "allocation", "performance", "drawdown", "correlation", "missing")}


def slim_health(h: dict) -> dict:
    return {k: h.get(k) for k in ("available", "score", "band", "components", "asOf", "notYetMeasured")} | \
        {"history": (h.get("history") or [])[-60:]}


def week_monitor(quotes: dict) -> dict | None:
    wl = pipeline.current_list()
    if not wl:
        return None
    spy = (quotes.get("SPY") or {}).get("price")
    spy_move = round((spy / wl["spy"] - 1) * 100, 2) if spy and wl.get("spy") else None
    picks = []
    for p in wl["picks"]:
        price = (quotes.get(p["symbol"]) or {}).get("price")
        move = round((price / p["priceAtList"] - 1) * 100, 2) if price and p.get("priceAtList") else None
        picks.append({**p, "price": price, "sinceListPct": move,
                      "vsSpyPct": round(move - spy_move, 2) if move is not None and spy_move is not None else None,
                      "inEntryZone": bool(price and p.get("entryLow") and p.get("entryHigh") and p["entryLow"] <= price <= p["entryHigh"]),
                      "belowStop": bool(price and p.get("stop") and price <= p["stop"])})
    return {**{k: wl.get(k) for k in ("week", "date", "regime", "sectors", "playbook", "poolSize")},
            "spySinceListPct": spy_move, "picks": picks}


def push(alerts: list[dict]) -> None:
    if not config.NTFY_TOPIC or not alerts:
        return
    for a in alerts[:8]:
        try:
            req = urllib.request.Request(f"https://ntfy.sh/{config.NTFY_TOPIC}", data=a["text"].encode(),
                                         headers={"Title": "Swing Board", "Priority": "high" if a["level"] == "high" else "default",
                                                  "Tags": "chart_with_upwards_trend"})
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"push failed: {type(e).__name__}")


CONTROL_FILE = STATE_DIR / "control.json"
COLLECTED: dict = {}   # daily-collected data (earnings dates, option snapshots); read-only here


def earnings_for(symbols, today: str) -> dict:
    """Upcoming earnings per symbol for the page: {sym: {date, estimated, days}} within ~5 weeks."""
    out = {}
    for sym in symbols:
        e = (COLLECTED.get("earnings") or {}).get(sym)
        if not e or not e.get("date"):
            continue
        d = e.get("estimate") or e["date"]
        if d < today:
            continue
        days = bot.business_days(today, d)
        if days <= 25:
            out[sym] = {"date": d, "time": e.get("time"), "estimated": bool(e.get("estimated")), "days": days}
    return out


def backtest_lab() -> dict | None:
    """The latest backtest (from the Backtest workflow), slimmed for the page."""
    p = STATE_DIR / "backtest.json"
    if not p.exists():
        return None
    try:
        r = json.loads(p.read_text())
    except ValueError:
        return None
    keep = ("n", "avgR", "ci95R", "winRate", "avgRetPct", "profitFactor", "avgDays")
    return {"window": r.get("window"), "data": r.get("data"), "spy": r.get("spy"), "notes": r.get("notes"), "at": r.get("at"),
            "variants": [{"name": v["name"], "signals": {k: v["signals"].get(k) for k in keep},
                          "holdout": {k: v["holdout"].get(k) for k in keep}, "account": v.get("account"), "dsr": v.get("dsr"),
                          "eras": v.get("eras"), "bySetup": {s: {k: x.get(k) for k in keep} for s, x in (v.get("bySetup") or {}).items()}}
                         for v in r.get("variants") or []]}


def login_reminder(login: dict, today: str) -> None:
    """Push a reminder (once a day) when the 7-day Schwab login is about to run out."""
    hrs = login.get("login_expires_in_hours")
    if hrs is None or hrs > 36 or config.DEMO_MODE:
        return
    runs = storage.get("meta", "reminders") or {}
    if runs.get("login") == today:
        return
    push([{"text": f"Schwab login expires in about {max(0, round(hrs))} h. Open Swing Board > Settings > Log in to Schwab.",
           "level": "high"}])
    runs["login"] = today
    storage.put("meta", runs, "reminders")


def demo_holdings():
    from engine import demo_data
    return demo_data._HOLDINGS


def read_control() -> dict | None:
    """The latest settings sent from the phone (the control workflow caches them; tests use BOT_COMMAND)."""
    raw = os.getenv("BOT_COMMAND") or (CONTROL_FILE.read_text() if CONTROL_FILE.exists() else "")
    if not raw.strip():
        return None
    try:
        env = json.loads(raw)
    except ValueError:
        return None
    return bot.read_command(env, config.SITE_PASSPHRASE or ("demo" if config.DEMO_MODE else ""))


def top_sectors() -> list[str]:
    """The strongest sectors on this morning's sector board, best first."""
    rows = (storage.get("meta", "last_full") or {}).get("sectorBoard") or []
    return [r["sector"] for r in sorted((r for r in rows if r.get("rank")), key=lambda r: r["rank"])]


async def run_bot(now: datetime, result: dict, quotes: dict, errors: list) -> dict:
    s = bot.state()
    accts = result.get("accounts") or []
    if not config.DEMO_MODE:
        await orders.subtract_open_buys(accts)  # cash promised to open buy orders can't be spent twice
    was_on = s["enabled"]
    bot.apply_control(s, read_control(), accts, quotes)
    account = next((a for a in accts if a["id"] == s["accountId"]), None)
    if not s["accountId"] and (pick := bot.default_account(accts)):
        s["accountId"] = pick
        account = next(a for a in accts if a["id"] == pick)
        bot.log(s, f"Trading in {account['name']}.")
    live = s["live"] and not config.DEMO_MODE
    broker = bot.SchwabBroker(s["accountId"]) if live and account else bot.PaperBroker(quotes, now.date().isoformat())
    if s["live"] and not account and (s["positions"] or s["pending"] or s["enabled"]):
        errors.append("auto-trader: its account wasn't found in this Schwab login; skipped this run.")
    else:
        errors.extend(await bot.step(s, broker, now, account, quotes, result.get("setups") or [], result.get("charts") or {},
                                     result.get("regime") or "neutral", set(result.get("mine") or []),
                                     swing.active_rules()["rules"], COLLECTED.get("earnings") or {},
                                     top_sectors=top_sectors()))
    if was_on and not s["enabled"] or (not s["enabled"] and s["pending"]):
        await bot.turn_off_cleanup(s, broker, errors)
    bot.save(s)
    print(f"auto-trader: {'on' if s['enabled'] else 'off'}, {'real' if s['live'] else 'practice'}")
    return bot.summary(s, quotes, accts)


# --------------------------------------------------------------------------- main

async def run(mode: str) -> dict:
    now = datetime.now(ET)
    today = now.date().isoformat()
    errors: list[str] = []
    login = schwab_client.auth_status() if not config.DEMO_MODE else {"connected": True, "demo": True}
    if mode == "auto" or (mode == "quick" and pick_mode(now) == "full"):
        mode = pick_mode(now)  # the full analysis at 9:31; a price refresh does it too if it hasn't run yet today
    runs = storage.get("meta", "runs") or {}
    result: dict = {}
    if not login.get("connected"):
        errors.append("Schwab login needed: open Settings and tap Log in to Schwab. Showing the last data until then.")
        mode = "offline"
    else:
        try:
            if mode == "grade":
                result["graded"] = await grade(errors)
                runs["lastGrade"] = today
                mode_run = quick
            else:
                mode_run = full if mode == "full" else quick
                if mode == "full":
                    result["graded"] = await grade(errors)  # anything due since yesterday
            result.update(await mode_run(now, errors))
            if mode == "full":
                runs["lastFull"] = today
        except schwab_client.SchwabAuthError as e:
            errors.append(f"Schwab login needed: {e}")
            mode = "offline"
        except Exception as e:
            traceback.print_exc()
            errors.append(f"{mode} run failed: {type(e).__name__}: {str(e)[:200]}")
    runs.update({"lastRun": time.time(), "lastMode": mode})
    storage.put("meta", runs, "runs")

    prev = storage.get("meta", "site") or {}
    payload = dict(prev.get("payload") or {})
    if result.get("view"):
        quotes = {}
        try:
            wl = pipeline.current_list() or {}
            syms = list({p["symbol"] for p in wl.get("picks", [])} | {s["symbol"] for s in result.get("setups") or []} | {"SPY"}
                        | set(bot.state()["positions"]))
            quotes = await market_data.fundamentals(syms)
        except Exception as e:
            errors.append(f"quotes: {str(e)[:150]}")
        last = storage.get("meta", "last_full") or {}
        try:
            payload["bot"] = await run_bot(now, result, quotes, errors)
        except Exception as e:
            traceback.print_exc()
            errors.append(f"auto-trader: {type(e).__name__}: {str(e)[:200]}")
        try:
            rec = orders.load()
            if not config.DEMO_MODE:
                await orders.refresh_status(rec["recent"])
            payload["trade"] = orders.phone_view(result.get("accounts") or [], bot.state(), rec)
        except Exception as e:
            errors.append(f"orders: {type(e).__name__}: {str(e)[:150]}")
        result["setups"] = swing.live_setups(result.get("setups") or [], quotes)
        swing.with_cash(result.get("setups") or [], result["view"]["totals"].get("cash") or 0)
        al = swing.alerts(result["plan"], result.get("setups") or [], quotes, (result.get("budget") or {}).get("maxOpenTrades", 5))
        fresh = swing.new_alerts(al, today)
        push(fresh)
        rules_doc = swing.active_rules()
        payload.update({
            "portfolio": result["view"], "plan": result["plan"], "tracks": list(result["tracks"].values()),
            "setups": result.get("setups") or [], "budget": result.get("budget"), "alerts": al,
            "risk": last.get("risk"), "market": {"regime": last.get("market"), "health": last.get("health"),
                                                 "sectors": last.get("sectorBoard")},
            "week": week_monitor(quotes),
            "record": {"weekly": pipeline.weekly_record(), "setups": swing.live_stats(), "calls": portfolio.scorecard(),
                       "journal": [{k: v for k, v in j.items() if k not in ("_seq",)} for j in storage.list_docs("journal", limit=50)],
                       "factorIC": pipeline.factor_ic(),
                       "backtest": (storage.get("meta", "swing_backtest") or {}).get("report")},
            "rules": {"active": rules_doc, "history": [{k: v.get(k) for k in ("version", "note", "author", "created_at", "active", "evidence")}
                                                       for v in storage.list_docs("swing_rules", limit=20)],
                      "playbook": pipeline.active_playbook(),
                      "playbookHistory": [{k: v.get(k) for k in ("version", "note", "author", "created_at", "active")}
                                          for v in storage.list_docs("playbook", limit=20)]},
            "fullRunDate": last.get("date"),
        })
    if login.get("connected"):
        login_reminder(login, today)
    syms = {p["symbol"] for p in ((payload.get("portfolio") or {}).get("positions") or [])} | \
           {x["symbol"] for x in payload.get("setups") or []} | {p["symbol"] for p in ((payload.get("week") or {}).get("picks") or [])} | \
           {p["symbol"] for p in ((payload.get("bot") or {}).get("positions") or [])}
    payload["earnings"] = earnings_for(syms, today)
    payload["collected"] = collected.summary(COLLECTED) if COLLECTED else None
    payload["lab"] = backtest_lab()
    payload["tuner"] = {k: (storage.get("meta", "swing_backtest") or {}).get(k) for k in ("frozen", "wouldChange", "at")}
    payload.update({"builtAt": time.time(), "mode": mode, "errors": errors, "demo": config.DEMO_MODE, "login": login,
                    "schwab": {"appKey": config.APP_KEY, "callbackUrl": config.CALLBACK_URL},
                    "repo": os.getenv("GITHUB_REPOSITORY", ""), "riskPctBase": swing.BASE_RISK_PCT})
    storage.put("meta", {"payload": {k: v for k, v in payload.items() if k not in ("errors",)}}, "site")
    return payload


def stamp_versions(site: Path) -> str:
    """Add ?v=<hash of the code> to script, style and import links, so phones load new code at once
    instead of a cached copy (GitHub Pages lets browsers keep files for 10 minutes)."""
    import hashlib
    h = hashlib.sha256()
    for f in sorted(site.rglob("*")):
        if f.is_file():
            h.update(f.name.encode()); h.update(f.read_bytes())
    v = h.hexdigest()[:10]
    swaps = {'src="app.js"': f'src="app.js?v={v}"', 'href="styles.css"': f'href="styles.css?v={v}"',
             'href="swing.css"': f'href="swing.css?v={v}"', 'from "./github.js"': f'from "./github.js?v={v}"',
             '"__APP_VERSION__"': f'"{v}"'}
    for name in ("index.html", "login.html", "app.js"):
        f = site / name
        if f.exists():
            text = f.read_text()
            for a, b in swaps.items():
                text = text.replace(a, b)
            f.write_text(text)
    return v


def write_site(payload: dict) -> None:
    if SITE.exists():
        shutil.rmtree(SITE)
    shutil.copytree(ROOT / "web", SITE)
    version = stamp_versions(SITE)
    passphrase = config.SITE_PASSPHRASE or ("demo" if config.DEMO_MODE else "")
    if not passphrase:
        sys.exit("SITE_PASSPHRASE is not set: refusing to publish unencrypted data.")
    (SITE / "data.enc.json").write_text(json.dumps(crypto.encrypt_site(payload, passphrase)))
    (SITE / "state.enc").write_bytes(save_state())
    (SITE / "meta.json").write_text(json.dumps({"builtAt": payload["builtAt"], "mode": payload["mode"], "v": version}))
    (SITE / ".nojekyll").write_text("")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="auto", choices=["auto", "full", "quick", "grade"])
    args = ap.parse_args()
    if not config.DEMO_MODE and not config.STATE_KEY:
        sys.exit("STATE_KEY is not set.")
    if not config.DEMO_MODE and not config.SITE_PASSPHRASE:
        sys.exit("SITE_PASSPHRASE is not set: refusing to publish portfolio data without encryption.")
    load_state()
    COLLECTED.update(collected.load())
    if config.DEMO_MODE and not COLLECTED.get("days"):
        COLLECTED.update(collected.demo(market_data.SCREEN_UNIVERSE + [h[0] for h in demo_holdings()], datetime.now(ET).date()))
    payload = asyncio.run(run(args.mode))
    write_site(payload)
    print(f"built: mode={payload['mode']} errors={len(payload['errors'])}")
    for e in payload["errors"]:
        print(f"  - {e}")


if __name__ == "__main__":
    main()
