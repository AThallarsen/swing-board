"""Thin async client for the Schwab Trader + Market Data APIs.

Handles the OAuth 2.0 authorization-code flow, automatic access-token refresh,
and normalizes Schwab's account payloads into the shape the hub UI uses.
"""
import asyncio
import base64
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from . import config, token_store


class SchwabAuthError(Exception):
    """Raised when there is no usable login and the user must (re)connect."""


class SchwabAPIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


async def _request(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            return await http.request(method, url, **kwargs)
    except httpx.HTTPError as e:
        raise SchwabAPIError(503, f"Couldn't reach Schwab ({type(e).__name__}). Try again shortly.") from e


# --------------------------------------------------------------------------- auth

def authorize_url(state: str | None = None) -> str:
    params = {"client_id": config.APP_KEY, "redirect_uri": config.CALLBACK_URL}
    if state:
        params["state"] = state
    query = urlencode(params)
    return f"{config.AUTH_BASE}/authorize?{query}"


def _basic_auth_header() -> dict:
    raw = f"{config.APP_KEY}:{config.APP_SECRET}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


def extract_code(redirected_url: str) -> str:
    """Pull the authorization code out of the URL Schwab redirected the browser to."""
    query = parse_qs(urlparse(redirected_url.strip()).query)
    if "code" not in query:
        raise ValueError("That URL has no ?code= in it. Copy the full address after logging in.")
    return query["code"][0]  # parse_qs already URL-decodes (the code ends in '@')


async def exchange_code(redirected_url: str) -> dict:
    return await exchange_raw_code(extract_code(redirected_url))


async def exchange_raw_code(code: str) -> dict:
    r = await _request(
        "POST",
        f"{config.AUTH_BASE}/token",
        headers=_basic_auth_header(),
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": config.CALLBACK_URL},
    )
    if r.status_code != 200:
        raise SchwabAPIError(r.status_code, f"Token exchange failed: {r.text[:300]}")
    return token_store.save(r.json(), refresh_issued_at=time.time())


_refresh_lock = asyncio.Lock()


async def _access_token() -> str:
    tokens = token_store.load()
    if not tokens:
        raise SchwabAuthError("Not connected to Schwab yet.")
    if time.time() > tokens["refresh_issued_at"] + config.REFRESH_TOKEN_TTL:
        raise SchwabAuthError("Schwab login expired (7-day limit). Reconnect your account.")
    if time.time() < tokens["access_expires_at"] - 60:
        return tokens["access_token"]

    async with _refresh_lock:
        tokens = token_store.load() or tokens
        if time.time() < tokens["access_expires_at"] - 60:  # refreshed by another request
            return tokens["access_token"]
        r = await _request(
            "POST",
            f"{config.AUTH_BASE}/token",
            headers=_basic_auth_header(),
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        )
        if r.status_code != 200:
            raise SchwabAuthError("Schwab refused the token refresh. Reconnect your account.")
        return token_store.save(r.json())["access_token"]


def auth_status() -> dict:
    tokens = token_store.load()
    if not tokens:
        return {"connected": False}
    expires_at = tokens["refresh_issued_at"] + config.REFRESH_TOKEN_TTL
    return {
        "connected": time.time() < expires_at,
        "login_expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
        "login_expires_in_hours": round(max(0, expires_at - time.time()) / 3600, 1),
    }


# --------------------------------------------------------------------------- http

async def _get(url: str, params: dict | None = None):
    token = await _access_token()
    r = await _request("GET", url, params=params, headers={"Authorization": f"Bearer {token}"})
    if r.status_code == 401:
        raise SchwabAuthError("Schwab rejected the access token. Reconnect your account.")
    if r.status_code >= 400:
        raise SchwabAPIError(r.status_code, f"Schwab API error {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else None


async def _send(method: str, url: str, body: dict | None = None) -> httpx.Response:
    token = await _access_token()
    r = await _request(method, url, json=body, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    if r.status_code == 401:
        raise SchwabAuthError("Schwab rejected the access token. Reconnect your account.")
    if r.status_code >= 400:
        raise SchwabAPIError(r.status_code, f"Schwab order error {r.status_code}: {r.text[:300]}")
    return r


def _schwab_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# --------------------------------------------------------------------------- data

async def get_accounts() -> list[dict]:
    numbers = await _get(f"{config.TRADER_BASE}/accounts/accountNumbers")
    raw = await _get(f"{config.TRADER_BASE}/accounts", {"fields": "positions"})
    hash_by_number = {n["accountNumber"]: n["hashValue"] for n in numbers or []}
    nicknames = await get_nicknames()
    syms = sorted({(p.get("instrument") or {}).get("symbol") for a in raw or []
                   for p in a.get("securitiesAccount", a).get("positions", [])
                   if (p.get("instrument") or {}).get("assetType") in DAY_CHANGE_TYPES} - {None})
    try:
        quotes = await get_quotes(syms) if syms else {}
    except Exception:  # fall back to Schwab's own per-position figure
        quotes = {}
    return [normalize_account(a, hash_by_number, quotes, nicknames) for a in raw or []]


async def get_nicknames() -> dict:
    """Account number -> the nickname set in Schwab (e.g. "Individual Brokerage"). Empty if unavailable."""
    try:
        pref = await _get(f"{config.TRADER_BASE}/userPreference")
    except Exception:
        return {}
    prefs = pref if isinstance(pref, list) else [pref or {}]
    return {a.get("accountNumber"): (a.get("nickName") or "").strip()
            for p in prefs for a in (p or {}).get("accounts", []) if a.get("accountNumber")}


# Day change = shares held since yesterday x (price now - yesterday's close), the way Schwab's app shows it.
# The positions endpoint's currentDayProfitLoss doesn't match that (it showed a loss on an up day).
DAY_CHANGE_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT", "ETF"}


def day_change(p: dict, quote: dict | None) -> float | None:
    """Day P/L for one raw Schwab position. Shares bought today count from their cost, using Schwab's figure."""
    qty = (p.get("longQuantity") or 0) - (p.get("shortQuantity") or 0)
    change = (quote or {}).get("change")
    if change is None or not qty:
        return p.get("currentDayProfitLoss")
    prev = p.get("previousSessionLongQuantity")
    prev = qty if prev is None else prev - (p.get("previousSessionShortQuantity") or 0)
    held = prev if abs(prev) <= abs(qty) and prev * qty >= 0 else qty  # shares sold today: count what's left
    pl = held * change
    if qty != held:  # shares added today: Schwab's figure for the whole position minus the held part's share of it
        pl += (p.get("currentDayProfitLoss") or 0) * (qty - held) / qty
    return pl


async def get_quotes(symbols: list[str]) -> dict:
    data = await _get(
        f"{config.MARKET_BASE}/quotes",
        {"symbols": ",".join(symbols), "fields": "quote,reference"},
    )
    out = {}
    for sym, q in (data or {}).items():
        quote = q.get("quote", {})
        out[sym] = {
            "symbol": sym,
            "description": q.get("reference", {}).get("description"),
            "last": quote.get("lastPrice"),
            "change": quote.get("netChange"),
            "changePct": quote.get("netPercentChange"),
            "bid": quote.get("bidPrice"),
            "ask": quote.get("askPrice"),
            "high52": quote.get("52WeekHigh"),
            "low52": quote.get("52WeekLow"),
            "volume": quote.get("totalVolume"),
        }
    return out


async def get_fundamentals(symbols: list[str]) -> dict:
    """Quote plus Schwab's basic fundamentals, flattened for the screener."""
    data = await _get(
        f"{config.MARKET_BASE}/quotes",
        {"symbols": ",".join(symbols), "fields": "quote,fundamental,reference"},
    )
    out = {}
    for sym, q in (data or {}).items():
        quote, fund = q.get("quote", {}), q.get("fundamental", {})
        price, high = quote.get("lastPrice"), quote.get("52WeekHigh")
        out[sym] = {
            "symbol": sym,
            "description": q.get("reference", {}).get("description"),
            "price": price,
            "changePct": quote.get("netPercentChange"),
            "peRatio": fund.get("peRatio") or None,
            "eps": fund.get("eps"),
            "lastEarningsDate": (fund.get("lastEarningsDate") or "")[:10] or None,
            "divYield": fund.get("divYield"),
            "high52": high,
            "low52": quote.get("52WeekLow"),
            "pctFromHigh52": round((price / high - 1) * 100, 1) if price and high else None,
            "marketCapB": None,  # not provided by Schwab's quote fundamentals
            "beta": None,        # computed from price history where needed
            "volume": quote.get("totalVolume"),
        }
    return out


PRICE_RANGES = {
    "1D": dict(periodType="day", period=1, frequencyType="minute", frequency=5),
    "5D": dict(periodType="day", period=5, frequencyType="minute", frequency=30),
    "1M": dict(periodType="month", period=1, frequencyType="daily", frequency=1),
    "6M": dict(periodType="month", period=6, frequencyType="daily", frequency=1),
    "1Y": dict(periodType="year", period=1, frequencyType="daily", frequency=1),
    "5Y": dict(periodType="year", period=5, frequencyType="weekly", frequency=1),
    "20Y": dict(periodType="year", period=20, frequencyType="daily", frequency=1),  # backtests
}


# Schwab's instrument fundamentals (free with a Schwab account). Percent fields are percents.
_FUNDAMENTAL_FIELDS = {
    "marketCap": "marketCapM", "pegRatio": "pegRatio", "pbRatio": "pbRatio", "pcfRatio": "pcfRatio",
    "grossMarginTTM": "grossMarginPct", "operatingMarginTTM": "operatingMarginPct", "netProfitMarginTTM": "netMarginPct",
    "returnOnEquity": "roePct", "returnOnAssets": "roaPct", "currentRatio": "currentRatio",
    "totalDebtToEquity": "debtToEquity", "revChangeTTM": "revenueGrowthPct", "epsChangePercentTTM": "epsGrowthPct",
    "beta": "beta", "shortIntToFloat": "shortInterestPct", "divGrowthRate3Year": "divGrowth3YPct",
}


async def get_instrument_fundamentals(symbols: list[str]) -> dict:
    """Valuation, profitability, growth and balance-sheet figures per symbol (missing ones are left out)."""
    data = await _get(f"{config.MARKET_BASE}/instruments", {"symbol": ",".join(symbols), "projection": "fundamental"})
    out = {}
    for inst in (data or {}).get("instruments", []):
        fund, sym = inst.get("fundamental") or {}, inst.get("symbol")
        if not sym:
            continue
        row = {}
        for src, dst in _FUNDAMENTAL_FIELDS.items():
            v = fund.get(src)
            if isinstance(v, (int, float)) and not (v == 0 and src not in {"revChangeTTM", "epsChangePercentTTM"}):
                row[dst] = round(float(v), 2)
        if "marketCapM" in row:
            row["marketCapB"] = round(row.pop("marketCapM") / 1000, 1)
        out[sym] = row
    return out


async def get_price_history(symbol: str, rng: str) -> list[dict]:
    params = {"symbol": symbol, **PRICE_RANGES[rng]}
    data = await _get(f"{config.MARKET_BASE}/pricehistory", params)
    return [{"t": c["datetime"], "close": c["close"], "high": c.get("high"), "low": c.get("low"), "volume": c.get("volume")}
            for c in (data or {}).get("candles", [])]


async def get_orders(days: int) -> list[dict]:
    now = datetime.now(timezone.utc)
    data = await _get(
        f"{config.TRADER_BASE}/orders",
        {"fromEnteredTime": _schwab_time(now - timedelta(days=days)), "toEnteredTime": _schwab_time(now)},
    )
    return [normalize_order(o) for o in data or []]


# --------------------------------------------------------------------------- trading (the auto-trader and the app's order buttons)

async def place_order(account_hash: str, body: dict) -> str:
    """Returns the new order's id (Schwab puts it at the end of the Location header)."""
    r = await _send("POST", f"{config.TRADER_BASE}/accounts/{account_hash}/orders", body)
    loc = r.headers.get("location") or r.headers.get("Location") or ""
    oid = loc.rstrip("/").rsplit("/", 1)[-1]
    if not oid.isdigit():
        raise SchwabAPIError(500, "Schwab accepted the order but didn't return its id.")
    return oid


async def preview_order(account_hash: str, body: dict) -> list[str]:
    """Ask Schwab to check an order without placing it. Returns the reasons it would be rejected (empty = fine)."""
    try:
        r = await _send("POST", f"{config.TRADER_BASE}/accounts/{account_hash}/previewOrder", body)
    except SchwabAPIError as e:
        if e.status == 400:
            return [str(e)[:200]]
        raise
    data = r.json() if r.content else {}
    rejects = ((data.get("orderValidationResult") or {}).get("rejects") or [])
    return [str(x.get("message") or x.get("activityMessage") or x)[:200] for x in rejects]


async def get_option_chain(symbol: str, from_date: str, to_date: str, strike_count: int = 24) -> dict:
    return await _get(f"{config.MARKET_BASE}/chains", {
        "symbol": symbol, "contractType": "ALL", "strikeCount": strike_count, "includeUnderlyingQuote": "true",
        "strategy": "SINGLE", "fromDate": from_date, "toDate": to_date}) or {}


async def get_order(account_hash: str, order_id: str) -> dict:
    return await _get(f"{config.TRADER_BASE}/accounts/{account_hash}/orders/{order_id}") or {}


async def get_account_orders(account_hash: str, days: int = 60) -> list[dict]:
    """Raw orders of one account (child orders included), newest first."""
    now = datetime.now(timezone.utc)
    return await _get(f"{config.TRADER_BASE}/accounts/{account_hash}/orders", {
        "fromEnteredTime": _schwab_time(now - timedelta(days=days)), "toEnteredTime": _schwab_time(now)}) or []


async def cancel_order(account_hash: str, order_id: str) -> None:
    await _send("DELETE", f"{config.TRADER_BASE}/accounts/{account_hash}/orders/{order_id}")


async def market_open_today(day: str) -> bool | None:
    """Is the stock market open today (holidays included)? None if Schwab didn't say."""
    data = await _get(f"{config.MARKET_BASE}/markets", {"markets": "equity", "date": day}) or {}
    for group in data.values():
        for v in (group or {}).values():
            if isinstance(v, dict) and "isOpen" in v:
                return bool(v["isOpen"])
    return None


# --------------------------------------------------------------------------- normalize

def mask(number: str | None) -> str:
    return f"••••{number[-4:]}" if number else "••••"


def account_name(typ: str | None, number: str | None, nickname: str = "") -> str:
    """"Individual Brokerage ...1234 (cash)", or "Margin ...1234" when Schwab has no nickname."""
    kind = {"CASH": "cash", "MARGIN": "margin"}.get(typ or "", (typ or "account").lower())
    if nickname:
        return f"{nickname} {mask(number)} ({kind})"
    return f"{(typ or 'Account').title()} {mask(number)}"


def normalize_account(raw: dict, hash_by_number: dict, quotes: dict | None = None, nicknames: dict | None = None) -> dict:
    acct = raw.get("securitiesAccount", raw)
    number = acct.get("accountNumber")
    bal = acct.get("currentBalances", {})
    total = bal.get("liquidationValue") or raw.get("aggregatedBalance", {}).get("liquidationValue") or 0
    positions = [normalize_position(p, total, (quotes or {}).get((p.get("instrument") or {}).get("symbol")))
                 for p in acct.get("positions", [])]
    day_pl = sum(p["dayPL"] or 0 for p in positions)
    unrealized = sum(p["unrealizedPL"] or 0 for p in positions)
    return {
        "id": hash_by_number.get(number, number),
        "name": account_name(acct.get("type"), number, (nicknames or {}).get(number, "")),
        "type": acct.get("type"),
        "totals": {
            "value": total,
            "cash": bal.get("cashBalance", 0) + bal.get("moneyMarketFund", 0),
            "buyingPower": bal.get("buyingPower", bal.get("cashAvailableForTrading", 0)),
            "dayPL": day_pl,
            "dayPLPct": (day_pl / (total - day_pl) * 100) if total - day_pl else 0,
            "unrealizedPL": unrealized,
        },
        "positions": sorted(positions, key=lambda p: -(p["marketValue"] or 0)),
        "trading": trading_info(acct, total),
    }


def trading_info(acct: dict, total: float) -> dict:
    """What the auto-trader needs: settled cash it may spend (never margin) and the day-trade count."""
    bal = acct.get("currentBalances", {})
    typ = acct.get("type")
    if typ == "CASH":
        cash = (bal.get("cashAvailableForTrading") or 0) - (bal.get("unsettledCash") or 0)
    else:  # margin: only real cash, never borrowed buying power
        cash = min(bal.get("cashBalance") or 0, bal.get("availableFunds", bal.get("cashBalance")) or 0)
    return {"type": typ, "cashForTrading": max(0.0, round(cash, 2)), "roundTrips": acct.get("roundTrips") or 0,
            "closingOnly": bool(acct.get("isClosingOnlyRestricted")), "inCall": bool(acct.get("isInCall")), "value": total}


def normalize_position(p: dict, account_value: float, quote: dict | None = None) -> dict:
    inst = p.get("instrument", {})
    qty = (p.get("longQuantity") or 0) - (p.get("shortQuantity") or 0)
    mv = p.get("marketValue") or 0
    unrealized = (p.get("longOpenProfitLoss") or 0) + (p.get("shortOpenProfitLoss") or 0)
    cost = mv - unrealized
    return {
        "symbol": inst.get("symbol"),
        "description": inst.get("description"),
        "assetType": inst.get("assetType"),
        "quantity": qty,
        "avgPrice": p.get("averagePrice"),
        "price": (mv / qty) if qty else None,
        "marketValue": mv,
        "dayPL": (day := day_change(p, quote)),
        "dayPLPct": (quote or {}).get("changePct") if quote and quote.get("changePct") is not None
        else ((day / (mv - day) * 100) if day is not None and mv - day else p.get("currentDayProfitLossPercentage")),
        "unrealizedPL": unrealized,
        "unrealizedPLPct": (unrealized / abs(cost) * 100) if cost else None,
        "weight": (mv / account_value * 100) if account_value else 0,
    }


def normalize_order(o: dict) -> dict:
    leg = (o.get("orderLegCollection") or [{}])[0]
    return {
        "id": o.get("orderId"),
        "account": mask(str(o.get("accountNumber", ""))),
        "symbol": leg.get("instrument", {}).get("symbol"),
        "instruction": leg.get("instruction"),
        "quantity": o.get("quantity"),
        "filled": o.get("filledQuantity"),
        "type": o.get("orderType"),
        "price": o.get("price") or o.get("stopPrice"),
        "status": o.get("status"),
        "entered": o.get("enteredTime"),
    }
