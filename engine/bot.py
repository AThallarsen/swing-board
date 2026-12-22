"""The auto-trader: trades a set amount of money ("the bot's money") on its own, using the same swing setups.

The money is a running amount. It starts at the amount you choose. Wins add to it, losses come out of it,
and it only goes back to a fixed amount when you press Reset. The bot never spends more than that, never
uses margin and never touches your own shares.

How a trade works:
- Entry is a limit buy (all-or-none, good for the day) inside the setup's entry range. Schwab holds the
  exits from the moment it fills: the buy order "triggers" a one-cancels-other pair, a stop-loss and a
  target sell, both good-till-cancelled. So a trade stays protected even if GitHub runs late or skips a run.
- Each run, the stop trails up (highest price minus 2.5 ATR, never down). Moving it means cancelling the
  pair and placing a new one.
- A trade that runs out of time is sold at market.

Turning the bot off stops new buys (and cancels unfilled buys). Open trades keep their exits.
Reset sets the money back to the amount you give; open trades keep running and count inside it.

Practice mode (the default) runs the same logic against live prices with pretend orders, so you can watch
it before it trades real money.

Controls come from your phone as a command encrypted with your passphrase. Each command holds the full
settings you want (latest one wins), so a command can't get lost if a run is skipped.
"""
import math
import time
import uuid
from datetime import date, datetime, timedelta

from . import config, crypto, schwab_client, storage, swing

ET = swing.ET

RISK_PCT = 2.0            # of the bot's money, per trade (scaled down by the market regime)
MAX_TRADES = None         # no limit on how many trades at once: cash, sizing and one-per-sector limit it
MAX_POSITION_FRACTION = 1 / 3
MIN_PRICE = 5.0
TRADE_START = 9 * 60 + 45     # no orders in the first 15 minutes of the day ...
TRADE_END = 15 * 60 + 50      # ... or the last 10
PDT_LIMIT_VALUE = 25_000
SANITY_MULTIPLE = 4       # if the bot's money ever reads 4x the start, something is wrong: pause
KILL_DRAWDOWN = 0.10      # down 10% from its best since the last reset: stop new buys until you turn it back on
ONE_PER_SECTOR = True     # one trade per sector ...
TOP_SECTOR_TRADES = 2     # ... except 2 in each of the day's strongest sectors on the sector board
TOP_SECTORS = 3
SECTOR_RISK_PCT = 4.0     # and never more than 4% of its money at risk in one sector
WORKING = {"AWAITING_PARENT_ORDER", "AWAITING_CONDITION", "AWAITING_STOP_CONDITION", "AWAITING_MANUAL_REVIEW",
           "ACCEPTED", "AWAITING_UR_OUT", "PENDING_ACTIVATION", "QUEUED", "WORKING", "AWAITING_RELEASE_TIME",
           "PENDING_ACKNOWLEDGEMENT", "PENDING_CANCEL", "PENDING_REPLACE", "NEW"}
DONE_UNFILLED = {"CANCELED", "REJECTED", "EXPIRED", "REPLACED"}


# --------------------------------------------------------------------------- state

def state() -> dict:
    s = storage.get("meta", "bot") or {}
    s.setdefault("enabled", False)
    s.setdefault("live", False)
    s.setdefault("accountId", None)
    s.setdefault("start", None)
    s.setdefault("cash", 0.0)
    s.setdefault("unsettled", [])
    s.setdefault("positions", {})
    s.setdefault("pending", {})
    s.setdefault("closed", [])
    s.setdefault("log", [])
    s.setdefault("equityHistory", [])
    s.setdefault("control", {"ts": 0, "resetId": None})
    s.setdefault("paused", None)
    return s


def save(s: dict) -> None:
    storage.put("meta", {k: v for k, v in s.items() if k not in ("id", "created_at", "updated_at", "_seq")}, "bot")


def log(s: dict, text: str, level: str = "info") -> None:
    s["log"] = ([{"t": time.time(), "text": text, "level": level}] + s["log"])[:120]


def unsettled_total(s: dict) -> float:
    return sum(u["amount"] for u in s["unsettled"])


def reserved(s: dict) -> float:
    return sum(p["reserved"] for p in s["pending"].values())


def equity(s: dict, quotes: dict) -> float:
    held = sum(p["qty"] * (price_of(quotes, sym) or p["entry"]) for sym, p in s["positions"].items())
    return round(s["cash"] + unsettled_total(s) + reserved(s) + held, 2)


def price_of(quotes: dict, sym: str) -> float | None:
    q = quotes.get(sym) or {}
    return q.get("price") or q.get("last")


def next_business_day(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def business_days(a: str, b: str) -> int:
    d, end, n = date.fromisoformat(a), date.fromisoformat(b), 0
    while d < end:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


# --------------------------------------------------------------------------- controls

def read_command(envelope: dict | None, passphrase: str) -> dict | None:
    """A command from the phone, sealed with the passphrase (so only you can make one)."""
    if not envelope:
        return None
    try:
        return crypto.decrypt_site(envelope, passphrase)
    except Exception:
        return None


def is_cash(a: dict | None) -> bool:
    return bool(a) and (a.get("type") or (a.get("trading") or {}).get("type")) == "CASH"


def default_account(accounts: list[dict]) -> str | None:
    """Your one cash account, else your only account. Either way the bot spends only real cash, never borrows."""
    cash = [a for a in accounts if is_cash(a)]
    pick = cash if len(cash) == 1 else accounts if len(accounts) == 1 else []
    return pick[0]["id"] if pick else None


def apply_control(s: dict, cmd: dict, accounts: list[dict], quotes: dict) -> None:
    """cmd = the full settings wanted: {ts, enabled, live, accountId, resetId, amount}. Older than the last one: ignored."""
    if not cmd or (cmd.get("ts") or 0) <= (s["control"].get("ts") or 0):
        return
    if cmd["ts"] > time.time() + 300:
        return log(s, "Ignored a control message dated in the future.", "warn")
    s["control"]["ts"] = cmd["ts"]
    ids = {a["id"] for a in accounts}

    want_acct = cmd.get("accountId") or s["accountId"] or default_account(accounts)
    if want_acct != s["accountId"] and want_acct in ids:
        if s["live"] and (s["positions"] or s["pending"]):
            log(s, "Can't switch accounts while the bot has real trades open.", "warn")
        else:  # practice trades are pretend: they carry over
            s["accountId"] = want_acct
            log(s, "Account set.")

    if "live" in cmd and bool(cmd["live"]) != s["live"]:
        if cmd["live"]:  # practice -> real: practice trades were pretend, start clean with the same amount
            s["positions"], s["pending"], s["unsettled"] = {}, {}, []
            s["live"] = True
            _reset(s, s["start"] or 0, quotes, "Switched to real money. Practice trades cleared.")
        elif s["positions"] or s["pending"]:
            log(s, "Real trades are open: they must close before switching back to practice.", "warn")
        else:
            s["live"] = False
            log(s, "Switched to practice mode.")

    if cmd.get("resetId") and cmd["resetId"] != s["control"].get("resetId"):
        s["control"]["resetId"] = cmd["resetId"]
        amount = float(cmd.get("amount") or 0)
        if amount >= 50:
            _reset(s, amount, quotes, f"Reset to ${amount:,.2f}.")
        else:
            log(s, "Reset needs an amount of at least $50.", "warn")

    if cmd.get("addId") and cmd["addId"] != s["control"].get("addId"):
        s["control"]["addId"] = cmd["addId"]
        add_money(s, float(cmd.get("addAmount") or 0))

    if "enabled" in cmd and bool(cmd["enabled"]) != s["enabled"]:
        if cmd["enabled"] and not s["start"]:
            log(s, "Set an amount (Reset) before turning the bot on.", "warn")
        elif cmd["enabled"] and not s["accountId"]:
            log(s, "Pick the account the bot trades in before turning it on.", "warn")
        else:
            s["enabled"] = bool(cmd["enabled"])
            s["paused"] = None if s["enabled"] else s["paused"]
            log(s, "Turned on." if s["enabled"] else "Turned off: no new buys. Open trades keep their stops and targets.")


def _reset(s: dict, amount: float, quotes: dict, note: str) -> None:
    """The bot's money becomes `amount`. Open trades (at their cost) and money in transit count inside it."""
    in_trades = sum(p["qty"] * p["entry"] for p in s["positions"].values())
    s["start"] = amount
    s["cash"] = round(amount - in_trades - reserved(s) - unsettled_total(s), 2)
    s["closed"], s["equityHistory"], s["paused"] = [], [], None
    s["peak"] = amount
    s["added"] = 0
    s["resetAt"] = time.time()
    log(s, note + (f" ${in_trades:,.2f} of it is in open trades." if in_trades else ""))


def add_money(s: dict, amount: float) -> None:
    """More money for the bot, on top of what it has now: open trades and its record stay as they are.
    What you've put in goes up by the same amount, so its profit/loss still shows only what trading made."""
    if not s["start"]:
        return log(s, "Set an amount first, then add to it.", "warn")
    if not 1 <= amount <= 1_000_000:
        return log(s, "Add at least $1.", "warn")
    s["cash"] = round(s["cash"] + amount, 2)
    s["start"] = round(s["start"] + amount, 2)
    s["peak"] = round((s.get("peak") or s["start"]) + amount, 2)  # the 10% drop guard measures from the new total
    s["added"] = round((s.get("added") or 0) + amount, 2)
    log(s, f"Added ${amount:,.2f}. It now has ${s['cash']:,.2f} ready to spend; open trades are unchanged.")


# --------------------------------------------------------------------------- brokers

def _leaves(o: dict) -> list[dict]:
    out = []
    for c in o.get("childOrderStrategies") or []:
        if c.get("childOrderStrategies"):
            out.extend(_leaves(c))
        else:
            out.append(c)
    return out


def _fill_price(o: dict) -> float | None:
    legs = [l for a in o.get("orderActivityCollection") or [] for l in a.get("executionLegs") or []]
    qty = sum(l.get("quantity") or 0 for l in legs)
    if qty:
        return round(sum((l.get("quantity") or 0) * (l.get("price") or 0) for l in legs) / qty, 4)
    return o.get("price") if o.get("status") == "FILLED" else None


def normalize_order(o: dict) -> dict:
    """{id, status, filledQty, price, exits: [{id, kind: stop|target, status, filledQty, price}]}"""
    exits = [{"id": str(c.get("orderId") or ""), "kind": "stop" if c.get("orderType") in ("STOP", "STOP_LIMIT") else "target",
              "status": c.get("status"), "filledQty": c.get("filledQuantity") or 0, "price": _fill_price(c)}
             for c in _leaves(o)]
    return {"id": str(o.get("orderId") or ""), "status": o.get("status"), "filledQty": o.get("filledQuantity") or 0,
            "price": _fill_price(o), "exits": exits}


def _leg(instruction: str, sym: str, qty: int) -> list[dict]:
    return [{"instruction": instruction, "quantity": qty, "instrument": {"symbol": sym, "assetType": "EQUITY"}}]


def exit_pair(sym: str, qty: int, stop: float, target: float) -> dict:
    return {"orderStrategyType": "OCO", "childOrderStrategies": [
        {"orderType": "LIMIT", "session": "NORMAL", "price": f"{target:.2f}", "duration": "GOOD_TILL_CANCEL",
         "orderStrategyType": "SINGLE", "orderLegCollection": _leg("SELL", sym, qty)},
        {"orderType": "STOP", "session": "NORMAL", "stopPrice": f"{stop:.2f}", "duration": "GOOD_TILL_CANCEL",
         "orderStrategyType": "SINGLE", "orderLegCollection": _leg("SELL", sym, qty)},
    ]}


def bracket(sym: str, qty: int, limit: float, stop: float, target: float) -> dict:
    """Buy at a limit; once filled, Schwab places the stop + target pair itself."""
    body = {"orderType": "LIMIT", "session": "NORMAL", "price": f"{limit:.2f}", "duration": "DAY",
            "orderStrategyType": "TRIGGER",
            "orderLegCollection": _leg("BUY", sym, qty), "childOrderStrategies": [exit_pair(sym, qty, stop, target)]}
    if qty > 1:  # all-or-none, so the stop + target always match the shares bought (Schwab refuses it on 1 share,
        body["specialInstruction"] = "ALL_OR_NONE"  # which can't fill partly anyway)
    return body


def market_sell(sym: str, qty: int) -> dict:
    return {"orderType": "MARKET", "session": "NORMAL", "duration": "DAY", "orderStrategyType": "SINGLE",
            "orderLegCollection": _leg("SELL", sym, qty)}


class SchwabBroker:
    """Real orders through Schwab's Trader API."""

    def __init__(self, account_id: str):
        self.acct = account_id

    async def place(self, body: dict, entry: bool = False) -> str:
        """Every order is checked with Schwab's preview first. A buy that fails the check is never sent; a protective
        sell is still sent if only the preview itself is unavailable."""
        try:
            rejects = await schwab_client.preview_order(self.acct, body)
        except Exception as e:
            if entry:
                raise RuntimeError(f"order check unavailable, buy not sent ({str(e)[:120]})")
            rejects = []
        if rejects:
            raise RuntimeError("Schwab's order check rejected it: " + "; ".join(rejects)[:200])
        return await schwab_client.place_order(self.acct, body)

    async def order(self, oid: str) -> dict:
        return normalize_order(await schwab_client.get_order(self.acct, oid))

    async def cancel(self, oid: str) -> None:
        try:
            await schwab_client.cancel_order(self.acct, oid)
        except schwab_client.SchwabAPIError as e:
            if e.status not in (400, 404):  # already filled or cancelled: fine
                raise

    async def market_open(self, day: str) -> bool:
        try:
            v = await schwab_client.market_open_today(day)
        except Exception:
            v = None
        return date.fromisoformat(day).weekday() < 5 if v is None else v


class PaperBroker:
    """Pretend orders filled against live prices: same logic as real trading, no money involved."""

    def __init__(self, quotes: dict, today: str):
        self.quotes, self.today = quotes, today

    def _px(self, sym):
        return price_of(self.quotes, sym)

    async def place(self, body: dict, entry: bool = False) -> str:
        oid = "p" + uuid.uuid4().hex[:10]
        storage.put("paper_orders", {"body": body, "status": "WORKING", "placed": self.today, "fills": {}}, oid)
        return oid

    def _sim(self, doc: dict) -> dict:
        b = doc["body"]
        if doc["status"] in ({"FILLED"} | DONE_UNFILLED) and b["orderStrategyType"] != "TRIGGER":
            return doc
        if b["orderStrategyType"] == "TRIGGER":
            sym = b["orderLegCollection"][0]["instrument"]["symbol"]
            px = self._px(sym)
            if doc["status"] == "WORKING":
                if doc["placed"] < self.today:
                    doc["status"] = "EXPIRED"
                elif px and px <= float(b["price"]):
                    doc["status"], doc["price"] = "FILLED", min(px, float(b["price"]))
                    doc["exitStatus"] = "WORKING"
            if doc["status"] == "FILLED" and doc.get("exitStatus") == "WORKING":
                self._exit(doc, b["childOrderStrategies"][0], px)
        elif b["orderStrategyType"] == "OCO" and doc["status"] == "WORKING":
            sym = b["childOrderStrategies"][0]["orderLegCollection"][0]["instrument"]["symbol"]
            doc["exitStatus"] = "WORKING"
            self._exit(doc, b, self._px(sym))
            doc["status"] = doc["exitStatus"] if doc["exitStatus"] != "WORKING" else "WORKING"
        elif b["orderType"] == "MARKET" and doc["status"] == "WORKING":
            doc["status"], doc["price"] = "FILLED", self._px(b["orderLegCollection"][0]["instrument"]["symbol"])
        return doc

    @staticmethod
    def _exit(doc, oco, px):
        target, stop = float(oco["childOrderStrategies"][0]["price"]), float(oco["childOrderStrategies"][1]["stopPrice"])
        if px and px <= stop:
            doc["exitStatus"], doc["fills"] = "FILLED", {"stop": px}
        elif px and px >= target:
            doc["exitStatus"], doc["fills"] = "FILLED", {"target": target}

    async def order(self, oid: str) -> dict:
        doc = storage.get("paper_orders", oid)
        if not doc:
            return {"id": oid, "status": "CANCELED", "filledQty": 0, "price": None, "exits": []}
        doc = self._sim(doc)
        storage.put("paper_orders", {k: v for k, v in doc.items() if k not in ("id", "created_at", "updated_at", "_seq")}, oid)
        b = doc["body"]
        qty = (b.get("orderLegCollection") or b["childOrderStrategies"][0]["orderLegCollection"])[0]["quantity"]
        exits = []
        if doc.get("exitStatus"):
            fills = doc.get("fills") or {}
            cancelled = doc.get("exitStatus") == "CANCELED"
            for kind in ("target", "stop"):
                st = "FILLED" if kind in fills else ("CANCELED" if cancelled or fills else "WORKING")
                exits.append({"id": f"{oid}:{kind}", "kind": kind, "status": st,
                              "filledQty": qty if kind in fills else 0, "price": fills.get(kind)})
        is_exit_only = b["orderStrategyType"] == "OCO"
        return {"id": oid, "status": doc["status"], "filledQty": qty if doc["status"] == "FILLED" and not is_exit_only else 0,
                "price": doc.get("price"), "exits": exits}

    async def cancel(self, oid: str) -> None:
        doc = storage.get("paper_orders", oid.split(":")[0])
        if not doc:
            return
        if doc.get("exitStatus") == "WORKING":
            doc["exitStatus"] = "CANCELED"
            if doc["body"]["orderStrategyType"] == "OCO":
                doc["status"] = "CANCELED"
        elif doc["status"] == "WORKING":
            doc["status"] = "CANCELED"
        storage.put("paper_orders", {k: v for k, v in doc.items() if k not in ("id", "created_at", "updated_at", "_seq")},
                    oid.split(":")[0])

    async def market_open(self, day: str) -> bool:
        return date.fromisoformat(day).weekday() < 5


# --------------------------------------------------------------------------- one run

async def step(s: dict, broker, now: datetime, account: dict | None, quotes: dict, setups: list[dict], charts: dict,
               regime: str, my_symbols: set[str], rules: dict, earnings: dict | None = None,
               top_sectors: list[str] | None = None) -> list[str]:
    """Settle money, follow orders, manage open trades, and (if on) open new ones. Returns errors to show."""
    errors: list[str] = []
    today = now.date().isoformat()
    if not s["start"]:
        return errors
    minute = now.hour * 60 + now.minute
    window = TRADE_START <= minute <= TRADE_END and await broker.market_open(today)

    # money from sales becomes spendable the next business day (T+1), so no good-faith violations
    keep = []
    for u in s["unsettled"]:
        if u["on"] <= today:
            s["cash"] = round(s["cash"] + u["amount"], 2)
        else:
            keep.append(u)
    s["unsettled"] = keep

    await _follow_entries(s, broker, today, errors)
    await _follow_trades(s, broker, today, account, quotes, errors)
    if window:
        await _manage_trades(s, broker, today, quotes, charts, rules, errors, earnings or {})

    eq = equity(s, quotes)
    s["peak"] = max(s.get("peak") or s["start"], eq)
    if s["enabled"] and eq < s["peak"] * (1 - KILL_DRAWDOWN):
        s["paused"] = (f"Stopped new buys: its money fell {KILL_DRAWDOWN:.0%} from its best (${s['peak']:,.2f} to ${eq:,.2f}). "
                       "Open trades keep their exits. Turn it back on when you're ready.")
        s["enabled"] = False
        log(s, s["paused"], "warn")
    if s["start"] and eq > s["start"] * SANITY_MULTIPLE and not s["paused"]:
        s["paused"] = "The bot's money reads far above what it started with; paused to be safe. Check the log, then Reset."
        s["enabled"] = False
        log(s, s["paused"], "warn")
    s["scan"] = {"at": now.strftime("%-I:%M %p"), "date": today, "notes": []}
    if not s["enabled"]:
        s["scan"]["status"] = "It's off, so it isn't looking for buys."
    elif not window:
        s["scan"]["status"] = "Outside its buying hours (9:45 am–3:50 pm Eastern on trading days)."
    else:
        await _open_trades(s, broker, today, account, quotes, setups, regime, my_symbols, errors, earnings or {},
                           top_sectors or [])

    hist = [h for h in s["equityHistory"] if h["date"] != today]
    s["equityHistory"] = (hist + [{"date": today, "equity": equity(s, quotes)}])[-400:]
    return errors


async def _follow_entries(s, broker, today, errors):
    for oid, p in list(s["pending"].items()):
        try:
            o = await broker.order(oid)
        except Exception as e:
            errors.append(f"auto-trader: couldn't check a buy order ({str(e)[:120]})")
            continue
        if o["status"] == "FILLED":
            fill = o["price"] or p["limit"]
            cost = round(p["qty"] * fill, 2)
            s["cash"] = round(s["cash"] + p["reserved"] - cost, 2)
            s["positions"][p["symbol"]] = {
                "symbol": p["symbol"], "qty": p["qty"], "entry": round(fill, 2), "stop": p["stop"], "initialStop": p["stop"],
                "target": p["target"], "setup": p["setup"], "style": p["style"], "maxDays": p["maxDays"],
                "since": today, "exitOrder": oid, "highest": fill, "sector": p.get("sector")}
            del s["pending"][oid]
            log(s, f"Bought {p['qty']} {p['symbol']} at ${fill:,.2f}. Stop ${p['stop']:,.2f}, target ${p['target']:,.2f}.")
        elif o["status"] in DONE_UNFILLED:
            s["cash"] = round(s["cash"] + p["reserved"], 2)
            del s["pending"][oid]
            log(s, f"Buy order for {p['symbol']} ended without filling ({o['status'].lower()}).")
        elif p["placed"] < today:  # a day order still open on a later day: make sure it's gone
            try:
                await broker.cancel(oid)
            except Exception as e:
                errors.append(f"auto-trader: couldn't cancel an old buy ({str(e)[:120]})")


async def _follow_trades(s, broker, today, account, quotes, errors):
    held_in_acct = {p["symbol"]: p["quantity"] for p in (account or {}).get("positions", [])} if s["live"] else None
    for sym, p in list(s["positions"].items()):
        exit_px, reason = None, None
        try:
            if p.get("closing"):
                o = await broker.order(p["closing"])
                if o["status"] == "FILLED":
                    exit_px, reason = o["price"], p.get("closeReason", "sold")
                elif o["status"] in DONE_UNFILLED:
                    p.pop("closing")
                    log(s, f"Sell order for {sym} didn't go through ({o['status'].lower()}); will retry.", "warn")
            if exit_px is None and p.get("exitOrder"):
                o = await broker.order(p["exitOrder"])
                hit = next((x for x in o["exits"] if x["status"] == "FILLED"), None)
                if hit:
                    exit_px, reason = hit["price"], hit["kind"]
                elif o["exits"]:  # Schwab listed the exits: are any still working?
                    p["protected"] = any(x["status"] in WORKING for x in o["exits"])
        except Exception as e:
            errors.append(f"auto-trader: couldn't check {sym} ({str(e)[:120]})")
            continue
        if exit_px is None and held_in_acct is not None and held_in_acct.get(sym, 0) < p["qty"]:
            # shares are gone from the account (or fewer): sold outside the bot
            have = int(held_in_acct.get(sym, 0))
            if have <= 0:
                exit_px, reason = price_of(quotes, sym) or p["entry"], "sold outside the bot"
            else:
                log(s, f"{sym}: the account holds {have} shares, fewer than the bot's {p['qty']}. Following the account.", "warn")
                p["qty"] = have
        if exit_px is not None:
            await _close(s, broker, sym, p, exit_px, reason, today)


async def _close(s, broker, sym, p, exit_px, reason, today):
    for oid in (p.get("exitOrder"), p.get("closing")):
        if oid:
            try:
                await broker.cancel(oid)
            except Exception:
                pass
    proceeds = round(p["qty"] * exit_px, 2)
    s["unsettled"].append({"amount": proceeds, "on": next_business_day(date.fromisoformat(today)).isoformat()})
    risk = p["entry"] - p["initialStop"]
    pnl = round(p["qty"] * (exit_px - p["entry"]), 2)
    s["closed"] = ([{"symbol": sym, "qty": p["qty"], "entry": p["entry"], "exit": round(exit_px, 2), "pnl": pnl,
                     "returnPct": round((exit_px / p["entry"] - 1) * 100, 2), "r": round((exit_px - p["entry"]) / risk, 2) if risk > 0 else None,
                     "reason": reason, "setup": p["setup"], "opened": p["since"], "closed": today}] + s["closed"])[:200]
    del s["positions"][sym]
    word = {"stop": "Stopped out of", "target": "Hit the target on"}.get(reason, "Sold")
    log(s, f"{word} {sym}: {p['qty']} at ${exit_px:,.2f} ({'+' if pnl >= 0 else '−'}${abs(pnl):,.2f}).")


async def _manage_trades(s, broker, today, quotes, charts, rules, errors, earnings):
    for sym, p in list(s["positions"].items()):
        px = price_of(quotes, sym)
        if not px or p.get("closing"):
            continue
        p["highest"] = max(p.get("highest") or 0, px)
        try:
            if earnings_before_next_session(earnings.get(sym), today):
                if not await _cancel_exits(broker, p):
                    continue
                p["closing"], p["closeReason"] = await broker.place(market_sell(sym, p["qty"])), "earnings"
                log(s, f"{sym} reports earnings before the next session: selling now (a stop can't protect against an earnings gap).")
                continue
            if p.get("maxDays") and business_days(p["since"], today) >= p["maxDays"]:
                if not await _cancel_exits(broker, p):
                    continue
                p["closing"], p["closeReason"] = await broker.place(market_sell(sym, p["qty"])), "time limit"
                log(s, f"{sym} ran out of time ({p['maxDays']} trading days): selling at market.")
                continue
            atr = (charts.get(sym) or {}).get("atr14")
            new_stop = round(p["highest"] - rules["trailAtr"] * atr, 2) if atr else None
            step_min = max(0.25 * (atr or 0), px * 0.005)
            moved = new_stop and new_stop > p["stop"] + step_min and new_stop < px * 0.995
            if moved or not p.get("protected", True):
                stop = new_stop if moved else p["stop"]
                if not await _cancel_exits(broker, p):
                    continue  # the old pair isn't gone yet: never stack two sell orders; try next run
                p["exitOrder"] = await broker.place(exit_pair(sym, p["qty"], stop, p["target"]))
                p["protected"] = True
                if moved:
                    log(s, f"Raised {sym}'s stop from ${p['stop']:,.2f} to ${stop:,.2f}.")
                else:
                    log(s, f"Put {sym}'s stop and target back in place.", "warn")
                p["stop"] = stop
        except Exception as e:
            errors.append(f"auto-trader: managing {sym} failed ({str(e)[:120]})")


async def _cancel_exits(broker, p) -> bool:
    """Cancel the trade's stop/target pair. True once nothing of it is still working."""
    if not p.get("exitOrder"):
        return True
    o = await broker.order(p["exitOrder"])
    for x in o["exits"]:
        if x["status"] in WORKING and x["id"]:
            await broker.cancel(x["id"])
    if not o["exits"]:
        await broker.cancel(p["exitOrder"])
    o = await broker.order(p["exitOrder"])
    still = [x for x in o["exits"] if x["status"] in WORKING and x["status"] != "PENDING_CANCEL"]
    pending = [x for x in o["exits"] if x["status"] == "PENDING_CANCEL"]
    if any(x["status"] == "FILLED" for x in o["exits"]):
        return False  # it just sold: the next run books the exit
    p["protected"] = False
    return not still and not pending


def sector_room(sector: str | None, top: list[str]) -> int:
    """How many trades a sector may hold at once: 2 in the day's strongest sectors, 1 elsewhere."""
    if not ONE_PER_SECTOR or not sector:
        return 10_000
    return TOP_SECTOR_TRADES if sector in top[:TOP_SECTORS] else 1


async def _open_trades(s, broker, today, account, quotes, setups, regime, my_symbols, errors, earnings, top_sectors=()):
    mult, _ = swing.REGIME_RISK.get(regime, swing.REGIME_RISK["neutral"])  # a weak market still shrinks each trade's size
    most = MAX_TRADES or 10_000
    slots = most - len(s["positions"]) - len(s["pending"])
    scan = s.setdefault("scan", {"notes": []})
    notes = scan["notes"]
    if slots <= 0:
        scan["status"] = f"Full: it holds {most} trades (the most allowed). It buys again when one closes."
        return
    if not s["accountId"]:
        scan["status"] = "Pick the account it trades in on the Auto tab: no buys until then."
        return log_once(s, today, "Pick the account it trades in on the Auto tab: no buys until then.")
    trading = (account or {}).get("trading") or {}
    if trading.get("closingOnly"):
        scan["status"] = "Schwab has this account on closing-only: no new buys."
        return log_once(s, today, "Schwab has this account on closing-only: no new buys.")
    if trading.get("inCall"):
        scan["status"] = "The account has a margin call: no new buys."
        return log_once(s, today, "The account has a margin call: no new buys.")
    if config.PDT_GUARD and trading.get("type") == "MARGIN" and (trading.get("value") or 0) < PDT_LIMIT_VALUE and (trading.get("roundTrips") or 0) >= 2:
        scan["status"] = "Paused new buys: 2 day trades in the last 5 days (pattern-day-trader limit is 3)."
        return log_once(s, today, "Paused new buys: 2 day trades in the last 5 days (pattern-day-trader limit is 3).")
    eq = equity(s, quotes)
    sector_n: dict[str, int] = {}
    sector_risk: dict[str, float] = {}
    for p in list(s["positions"].values()) + list(s["pending"].values()):
        if p.get("sector"):
            sector_n[p["sector"]] = sector_n.get(p["sector"], 0) + 1
            price = p.get("entry") or p.get("limit") or 0
            sector_risk[p["sector"]] = sector_risk.get(p["sector"], 0) + max(0.0, price - (p.get("stop") or price)) * p["qty"]
    top = list(top_sectors or [])[:TOP_SECTORS]
    traded_today = {c["symbol"] for c in s["closed"] if c["closed"] == today} | \
                   {p["symbol"] for p in s["positions"].values() if p["since"] == today}
    in_range = 0
    bought = 0

    def skip(sym, why):
        notes.append({"symbol": sym, "why": why})

    for st in setups:
        if slots <= 0:
            break
        sym = st["symbol"]
        px = price_of(quotes, sym)
        if not px or not (st["entryLow"] <= px <= st["entryHigh"]):
            continue  # not in its buy range: nothing to explain
        in_range += 1
        if sym in s["positions"] or any(p["symbol"] == sym for p in s["pending"].values()):
            skip(sym, "It already holds this one.")
            continue
        if sym in my_symbols:
            skip(sym, "You own it yourself, so the bot leaves it alone.")
            continue
        if sym in traded_today:
            skip(sym, "It already traded this today.")
            continue
        sec = st.get("sector")
        if sec and sector_n.get(sec, 0) >= sector_room(sec, top):
            skip(sym, f"It already holds {sector_n[sec]} {sec} trade{'s' if sector_n[sec] > 1 else ''}: "
                      + ("the most in one sector (2, a top-3 sector today)." if sec in top else
                         "one per sector (2 only in the day's 3 strongest sectors)."))
            continue
        if earnings_within(earnings.get(sym), today, st["maxDays"]):
            skip(sym, f"Reports earnings {earnings[sym].get('date')}, inside this trade's {st['maxDays']}-day time limit.")
            continue
        if px < MIN_PRICE:
            skip(sym, f"Under ${MIN_PRICE}.")
            continue
        limit = round(min(st["entryHigh"], px * 1.003), 2)
        if st["stop"] >= limit * 0.99 or st["target"] <= limit:
            skip(sym, "Its stop is too close to the price (under 1% away) to size a trade.")
            continue
        spend = min(s["cash"], (trading.get("cashForTrading") if s["live"] else s["cash"]) or 0)
        risk_dollars = eq * RISK_PCT / 100 * mult
        cap = eq * MAX_POSITION_FRACTION
        qty = math.floor(min(risk_dollars / (limit - st["stop"]), cap / limit, spend / limit))
        sector_cap = eq * SECTOR_RISK_PCT / 100 - (sector_risk.get(sec, 0) if sec else 0)
        if sec and qty >= 1 and qty * (limit - st["stop"]) > sector_cap:
            qty = math.floor(max(0.0, sector_cap) / (limit - st["stop"]))
            if qty < 1:
                skip(sym, f"{sec} already has about {SECTOR_RISK_PCT:g}% of its money at risk (the most in one sector).")
                continue
        if qty < 1:
            if limit > cap:
                skip(sym, f"Too expensive for its money: 1 share is ${limit:,.2f}, and one trade may use at most a third (${cap:,.0f}).")
            elif limit > spend:
                skip(sym, f"Not enough cash ready: 1 share is ${limit:,.2f}, it has ${spend:,.2f} (the rest is in trades or settling).")
            else:
                skip(sym, f"1 share would risk ${limit - st['stop']:,.2f}, more than its ${risk_dollars:,.2f} limit per trade "
                          f"({RISK_PCT * mult:g}% of its money).")
            continue
        try:
            oid = await broker.place(bracket(sym, qty, limit, st["stop"], st["target"]), entry=True)
        except Exception as e:
            errors.append(f"auto-trader: buy order for {sym} failed ({str(e)[:150]})")
            skip(sym, f"The buy order failed: {str(e)[:120]}")
            continue
        cost = round(qty * limit, 2)
        s["cash"] = round(s["cash"] - cost, 2)
        s["pending"][oid] = {"symbol": sym, "qty": qty, "limit": limit, "reserved": cost, "stop": st["stop"],
                             "target": st["target"], "setup": st["setup"], "style": st["style"],
                             "maxDays": st["maxDays"], "placed": today, "sector": st.get("sector")}
        if s["live"]:
            trading["cashForTrading"] = round((trading.get("cashForTrading") or 0) - cost, 2)
        slots -= 1
        bought += 1
        if sec:
            sector_n[sec] = sector_n.get(sec, 0) + 1
            sector_risk[sec] = sector_risk.get(sec, 0) + qty * (limit - st["stop"])
        log(s, f"Placed a buy: {qty} {sym} up to ${limit:,.2f} ({st['label'].lower()}), stop ${st['stop']:,.2f}, target ${st['target']:,.2f}.")
    free = "Room for more trades" if MAX_TRADES is None else f"{slots} open slot{'s' if slots != 1 else ''}"
    scan["status"] = (f"Placed {bought} buy{'s' if bought > 1 else ''}." if bought else
                      f"{free}, but none of the {in_range} setups in their buy range passed its rules (below)." if in_range else
                      f"{free}: no setup is in its buy range right now.")


def earnings_within(e: dict | None, today: str, trading_days: int) -> bool:
    """Is there an earnings report from today through the trade's time limit (plus one day of margin)?"""
    if not e or not e.get("date"):
        return False
    if e["date"] < today:
        return False
    return business_days(today, e["date"]) <= trading_days + 1


def earnings_before_next_session(e: dict | None, today: str) -> bool:
    """Earnings after today's close, or before tomorrow's open (or a time we don't know): sell today."""
    if not e or not e.get("date") or e.get("estimated"):
        return False  # only a confirmed date forces a sale; estimates only block new buys
    if e["date"] == today:
        return e.get("time") not in ("pre-market",)  # already reported this morning: nothing to avoid now
    return e["date"] == next_business_day(date.fromisoformat(today)).isoformat()


def log_once(s, today, text):
    if not any(l["text"] == text and datetime.fromtimestamp(l["t"], ET).date().isoformat() == today for l in s["log"][:30]):
        log(s, text, "warn")


async def turn_off_cleanup(s, broker, errors):
    """When turned off: cancel buys that haven't filled (open trades keep their exits)."""
    for oid, p in list(s["pending"].items()):
        try:
            await broker.cancel(oid)
        except Exception as e:
            errors.append(f"auto-trader: couldn't cancel the {p['symbol']} buy ({str(e)[:120]})")


def my_positions(positions: list[dict], s: dict) -> list[dict]:
    """Your holdings without the bot's shares, so your own plan doesn't count the bot's trades."""
    if not s.get("positions"):
        return positions
    out = []
    for p in positions:
        b = s["positions"].get(p["symbol"])
        if not b:
            out.append(p)
            continue
        left = (p.get("quantity") or 0) - b["qty"]
        if left > 0:
            f = left / p["quantity"]
            out.append({**p, "quantity": left, "marketValue": (p.get("marketValue") or 0) * f,
                        "weight": (p.get("weight") or 0) * f, "dayPL": (p.get("dayPL") or 0) * f,
                        "unrealizedPL": (p.get("unrealizedPL") or 0) * f})
    return out


def summary(s: dict, quotes: dict, accounts: list[dict]) -> dict:
    """What the phone shows."""
    eq = equity(s, quotes)
    closed = s["closed"]
    wins = [c for c in closed if c["pnl"] > 0]
    positions = []
    for sym, p in s["positions"].items():
        px = price_of(quotes, sym)
        positions.append({**p, "price": px, "value": round(p["qty"] * (px or p["entry"]), 2),
                          "pnl": round(p["qty"] * ((px or p["entry"]) - p["entry"]), 2),
                          "pnlPct": round(((px or p["entry"]) / p["entry"] - 1) * 100, 2)})
    return {
        "enabled": s["enabled"], "live": s["live"], "accountId": s["accountId"], "paused": s["paused"],
        "start": s["start"], "equity": eq, "pnl": round(eq - s["start"], 2) if s["start"] else None,
        "pnlPct": round((eq / s["start"] - 1) * 100, 2) if s["start"] else None,
        "cash": round(s["cash"], 2), "unsettled": round(unsettled_total(s), 2), "reserved": round(reserved(s), 2),
        "positions": positions, "pending": [{"id": k, **v} for k, v in s["pending"].items()],
        "closed": closed[:50], "log": s["log"][:60], "equityHistory": s["equityHistory"][-120:],
        "stats": {"trades": len(closed), "wins": len(wins), "winRate": round(len(wins) / len(closed) * 100) if closed else None,
                  "avgR": round(sum(c["r"] or 0 for c in closed) / len(closed), 2) if closed else None},
        "control": {"ts": s["control"].get("ts"), "resetId": s["control"].get("resetId"), "addId": s["control"].get("addId")},
        "added": s.get("added") or 0,
        "accounts": [{"id": a["id"], "name": a["name"], "type": (a.get("trading") or {}).get("type"),
                      "cashForTrading": (a.get("trading") or {}).get("cashForTrading")} for a in accounts],
        "rules": {"riskPct": RISK_PCT, "maxTrades": MAX_TRADES, "maxPositionPct": round(MAX_POSITION_FRACTION * 100),
                  "killDrawdownPct": round(KILL_DRAWDOWN * 100), "onePerSector": ONE_PER_SECTOR, "topSectorTrades": TOP_SECTOR_TRADES, "topSectors": TOP_SECTORS,
                  "sectorRiskPct": SECTOR_RISK_PCT, "pdtGuard": config.PDT_GUARD},
        "peak": s.get("peak"),
        "scan": s.get("scan"),
        "resetAt": s.get("resetAt"),
    }
