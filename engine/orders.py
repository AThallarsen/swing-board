"""Orders you place from the app's buttons ("Buy", "Sell", "Trim").

The phone seals the order with your passphrase and hands it to the trade workflow, which runs `execute` here.
Hard rules, whatever the phone sends:
  - never borrow: buys only with real cash (minus buy orders already open), never margin buying power;
  - only during regular market hours on a trading day;
  - buys only with cash the auto-trader isn't using, as a limit order with the stop + target attached;
  - sells only shares you hold in that account (never the auto-trader's, never short), as a limit just under the price;
  - every order goes through Schwab's preview check first; each order is used once and expires after 10 minutes.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import time
from datetime import datetime
from pathlib import Path

from engine import bot, config, crypto, schwab_client

MAX_AGE = 600              # seconds an order from the phone stays valid
SELL_DISCOUNT = 0.003      # sell limit = price - 0.3%: fills at once in normal trading, never far below what you saw
BUY_CAP = 1.03             # refuse a buy limit more than 3% above the live price (stale data or a typo)
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-/]{0,9}$")
KINDS = ("buy", "sell", "trim")
PATH = Path(".state/orders.enc")


# --------------------------------------------------------------------------- the saved record

def load(path: Path = PATH) -> dict:
    """{"done": [ids], "recent": [results]} - encrypted with STATE_KEY like the rest of the state."""
    if not path.exists():
        return {"done": [], "recent": []}
    try:
        raw = path.read_bytes()
        data = crypto.decrypt_bytes(raw, config.STATE_KEY) if config.STATE_KEY else raw
        return json.loads(gzip.decompress(data))
    except Exception:
        return {"done": [], "recent": []}


def save(rec: dict, path: Path = PATH) -> None:
    path.parent.mkdir(exist_ok=True)
    rec = {"done": rec["done"][-500:], "recent": rec["recent"][:50]}
    data = gzip.compress(json.dumps(rec).encode())
    path.write_bytes(crypto.encrypt_bytes(data, config.STATE_KEY) if config.STATE_KEY else data)


# --------------------------------------------------------------------------- what the phone needs

def cash_accounts(accts: list[dict]) -> list[dict]:
    return [a for a in accts if (a.get("type") or (a.get("trading") or {}).get("type")) == "CASH"]


def open_buy_value(raw: list[dict]) -> float:
    """Cash tied up in buy orders that are open but not filled yet (so two orders can't add up to more than you have)."""
    total = 0.0

    def walk(o):
        nonlocal total
        legs = o.get("orderLegCollection") or []
        if o.get("orderStrategyType", "SINGLE") in ("SINGLE", "TRIGGER") and o.get("status") in bot.WORKING and legs \
                and legs[0].get("instruction") == "BUY":
            left = (o.get("remainingQuantity") if o.get("remainingQuantity") is not None
                    else (o.get("quantity") or 0) - (o.get("filledQuantity") or 0))
            total += max(0, left or 0) * float(o.get("price") or o.get("stopPrice") or 0)
        for c in o.get("childOrderStrategies") or []:
            walk(c)

    for x in raw or []:
        walk(x)
    return round(total, 2)


async def subtract_open_buys(accts: list[dict]) -> None:
    """Take cash promised to open buy orders out of each account's cash-to-spend. If Schwab can't say, spend nothing."""
    for a in accts:
        t = a.setdefault("trading", {})
        try:
            t["openBuys"] = open_buy_value(await schwab_client.get_account_orders(a["id"], days=30))
            t["cashForTrading"] = max(0.0, round((t.get("cashForTrading") or 0) - t["openBuys"], 2))
        except Exception:
            t["cashForTrading"] = 0.0
            t["openBuysUnknown"] = True


def bot_share(s: dict, account_id: str) -> tuple[dict, float]:
    """Shares and cash the auto-trader owns inside this account (only when it trades real money there)."""
    if not s.get("live") or s.get("accountId") != account_id:
        return {}, 0.0
    held = {sym: p.get("qty") or 0 for sym, p in (s.get("positions") or {}).items()}
    for p in (s.get("pending") or {}).values():
        held.setdefault(p.get("symbol"), 0)
    return held, (s.get("cash") or 0)  # its open buy orders are already out of the account's cash-to-spend


def phone_view(accts: list[dict], s: dict, rec: dict) -> dict:
    """The accounts the buttons may use, what you can sell in each, and your recent orders. Cash accounts first."""
    out = []
    for a in sorted(accts, key=lambda a: a not in cash_accounts(accts)):
        bot_held, bot_cash = bot_share(s, a["id"])
        held = {}
        for p in a.get("positions") or []:
            sym, qty = p.get("symbol"), p.get("quantity") or 0
            if p.get("assetType") not in (None, "EQUITY", "ETF", "COLLECTIVE_INVESTMENT"):
                continue
            left = qty - bot_held.get(sym, 0)
            if sym and left > 0:
                held[sym] = {"qty": int(left), "avgPrice": p.get("avgPrice")}
        spendable = max(0.0, ((a.get("trading") or {}).get("cashForTrading") or 0) - bot_cash)
        out.append({"id": a["id"], "name": a["name"], "cash": round(spendable, 2), "held": held,
                    "botSymbols": sorted(bot_held), "margin": a not in cash_accounts(accts)})
    return {"accounts": out, "recent": rec.get("recent", [])[:20]}


# --------------------------------------------------------------------------- checks

def market_hours(now: datetime) -> bool:
    m = now.hour * 60 + now.minute
    return now.weekday() < 5 and 9 * 60 + 30 <= m <= 15 * 60 + 58


def check(cmd: dict, account: dict | None, quote_price: float | None, view: dict, now_ts: float, done: list) -> str | None:
    """Why this order can't go out (None = fine). `view` = this account's entry from phone_view."""
    if not isinstance(cmd, dict) or cmd.get("kind") not in KINDS:
        return "Unknown order."
    if not cmd.get("id") or cmd["id"] in done:
        return "This order was already handled."
    ts = cmd.get("ts") or 0
    if ts > now_ts + 120 or now_ts - ts > MAX_AGE:
        return "The order expired before it reached Schwab (older than 10 minutes). Try again."
    if not account:
        return "That account wasn't found in your Schwab login."
    if cmd["kind"] == "buy" and (account.get("trading") or {}).get("inCall"):
        return "The account has a margin call: no buys."
    if (account.get("trading") or {}).get("closingOnly"):
        return "Schwab has this account restricted to closing trades."
    sym = cmd.get("symbol") or ""
    if not SYMBOL.match(sym):
        return "Bad symbol."
    qty = cmd.get("qty")
    if not isinstance(qty, int) or not 1 <= qty <= 100_000:
        return "Bad share count."
    if not quote_price:
        return f"No live price for {sym} right now."
    if sym in view.get("botSymbols", []):
        return f"The auto-trader holds {sym} in this account and manages it. Leave it to the bot or turn it off first."
    if cmd["kind"] == "buy":
        limit, stop, target = cmd.get("limit"), cmd.get("stop"), cmd.get("target")
        if not all(isinstance(x, (int, float)) and x > 0 for x in (limit, stop, target)):
            return "A buy needs a limit, a stop and a target."
        if not stop < limit < target:
            return "The stop must be below the buy price and the target above it."
        if limit > quote_price * BUY_CAP:
            return f"The buy price is more than 3% above {sym}'s live price: the setup data is stale. Refresh first."
        if stop >= quote_price:
            return f"{sym} is already at or below the stop: the setup is off."
        if qty * limit > view.get("cash", 0) + 0.005:
            return (f"Not enough cash: {qty} shares at ${limit:.2f} need ${qty * limit:,.2f}, you have ${view.get('cash', 0):,.2f} "
                    "(open buy orders and the auto-trader's money don't count). The app never borrows.")
    else:
        held = (view.get("held") or {}).get(sym, {}).get("qty", 0)
        if held <= 0:
            return f"You don't hold {sym} in this account."
        if qty > held:
            return f"You hold {held} shares of {sym} in this account."
    return None


def sell_limit(price: float) -> float:
    return math.floor(price * (1 - SELL_DISCOUNT) * 100) / 100


def limit_sell(sym: str, qty: int, limit: float) -> dict:
    return {"orderType": "LIMIT", "session": "NORMAL", "price": f"{limit:.2f}", "duration": "DAY",
            "orderStrategyType": "SINGLE", "orderLegCollection": bot._leg("SELL", sym, qty)}


def stop_sell(sym: str, qty: int, stop: float) -> dict:
    return {"orderType": "STOP", "session": "NORMAL", "stopPrice": f"{stop:.2f}", "duration": "GOOD_TILL_CANCEL",
            "orderStrategyType": "SINGLE", "orderLegCollection": bot._leg("SELL", sym, qty)}


def working_sells(orders: list[dict], sym: str) -> list[str]:
    """Ids of open sell orders for this stock (stops and targets included, however deeply nested)."""
    out = []

    def walk(o):
        legs = o.get("orderLegCollection") or []
        if o.get("orderStrategyType", "SINGLE") == "SINGLE" and o.get("status") in bot.WORKING and legs \
                and legs[0].get("instruction") == "SELL" and (legs[0].get("instrument") or {}).get("symbol") == sym:
            out.append(str(o.get("orderId")))
        for c in o.get("childOrderStrategies") or []:
            walk(c)

    for o in orders:
        walk(o)
    return [x for x in out if x and x != "None"]


# --------------------------------------------------------------------------- placing

async def execute(cmd: dict, accts: list[dict], s: dict, rec: dict, now: datetime, broker=None) -> dict:
    """Check and place one order. Returns what happened, in words, and records it."""
    acct = next((a for a in accts if a["id"] == cmd.get("accountId")), None) if isinstance(cmd, dict) else None
    view = next((v for v in phone_view(accts, s, rec)["accounts"] if acct and v["id"] == acct["id"]), {})
    sym = (cmd or {}).get("symbol") if isinstance(cmd, dict) else None
    result = {"id": (cmd or {}).get("id") if isinstance(cmd, dict) else None, "at": time.time(),
              "kind": (cmd or {}).get("kind") if isinstance(cmd, dict) else None, "symbol": sym,
              "qty": (cmd or {}).get("qty") if isinstance(cmd, dict) else None,
              "account": acct["name"] if acct else None, "accountId": acct["id"] if acct else None,
              "status": "rejected", "orderIds": [], "notes": []}
    price = None
    problem = None
    if not market_hours(now):
        problem = "The market is closed. Orders from the app go out only 9:30 am–4:00 pm Eastern on trading days."
    else:
        try:
            quote = (await schwab_client.get_quotes([sym]) if sym and SYMBOL.match(sym) else {}).get(sym) or {}
            price = quote.get("price") or quote.get("last")
        except Exception:
            price = None
        problem = check(cmd, acct, price, view, time.time(), rec["done"])
    if not problem and broker is None:
        broker = bot.SchwabBroker(acct["id"])
    if not problem and not await broker.market_open(now.date().isoformat()):
        problem = "The market is closed today."
    if problem:
        result["message"] = problem
        return _record(rec, cmd, result)

    result["price"] = price
    try:
        if cmd["kind"] == "buy":
            body = bot.bracket(sym, cmd["qty"], cmd["limit"], cmd["stop"], cmd["target"])
            result.update(limit=cmd["limit"], stop=cmd["stop"], target=cmd["target"])
            result["orderIds"].append(await broker.place(body, entry=True))
            result["status"] = "placed"
            result["message"] = (f"Limit buy for {cmd['qty']} {sym} at ${cmd['limit']:.2f} (today only). "
                                 f"When it fills, Schwab holds the stop ${cmd['stop']:.2f} and target ${cmd['target']:.2f}.")
        else:
            await _sell(cmd, acct, view, price, broker, result)
    except Exception as e:
        result["status"] = "error" if result["orderIds"] else "rejected"
        result["message"] = str(e)[:300]
    return _record(rec, cmd, result)


async def _sell(cmd, acct, view, price, broker, result):
    sym, qty = cmd["symbol"], cmd["qty"]
    held = view["held"][sym]["qty"]
    # Shares tied up in open stop/target orders can't be sold twice: cancel those first.
    try:
        raw = await schwab_client.get_account_orders(acct["id"], days=60)
    except Exception:
        raw = []
    cancelled = working_sells(raw, sym)
    for oid in cancelled:
        await broker.cancel(oid)
    if cancelled:
        result["notes"].append(f"Cancelled {len(cancelled)} open sell order{'s' if len(cancelled) > 1 else ''} for {sym} first.")
    limit = sell_limit(price)
    result["limit"] = limit
    try:
        result["orderIds"].append(await broker.place(limit_sell(sym, qty, limit)))
    except Exception:
        if cancelled and cmd.get("planStop") and cmd["planStop"] < price:  # put protection back
            try:
                result["orderIds"].append(await broker.place(stop_sell(sym, held, cmd["planStop"])))
                result["notes"].append(f"The sell didn't go through, so a stop at ${cmd['planStop']:.2f} was put back.")
            except Exception:
                result["notes"].append("The sell didn't go through and the old stop couldn't be put back: check Schwab.")
        raise
    result["status"] = "placed"
    result["message"] = f"Limit sell for {qty} {sym} at ${limit:.2f} (today only)."
    rest = held - qty
    if cmd["kind"] == "trim" and rest > 0:
        stop = next((x for x in (cmd.get("stop"), cmd.get("planStop"))
                     if isinstance(x, (int, float)) and 0 < x < price * 0.995), None)
        if stop:
            try:
                result["orderIds"].append(await broker.place(stop_sell(sym, rest, stop)))
                result["stop"] = stop
                result["notes"].append(f"The other {rest} shares now have a stop at ${stop:.2f} (good till cancelled).")
            except Exception as e:
                result["notes"].append(f"Couldn't place the stop for the other {rest} shares: {str(e)[:120]}")
        else:
            result["notes"].append(f"No stop placed for the other {rest} shares: the price is below both your cost and its stop.")


def _record(rec: dict, cmd, result: dict) -> dict:
    if result.get("id"):
        rec["done"].append(result["id"])
    rec["recent"].insert(0, result)
    return result


async def refresh_status(recent: list[dict]) -> None:
    """Fill in each recent order's current status at Schwab (filled, working, cancelled...)."""
    for r in recent[:10]:
        if r.get("status") not in ("placed", "error") or not r.get("orderIds") or time.time() - (r.get("at") or 0) > 7 * 86400:
            continue
        try:
            o = await schwab_client.get_order(r["accountId"], r["orderIds"][0])
            r["schwabStatus"] = o.get("status")
            r["filled"] = o.get("filledQuantity")
        except Exception:
            pass
