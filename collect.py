"""Daily after-close collection (see engine/collected.py): option features for the universe, earnings dates,
index levels. Reads the Schwab login from the saved state but never changes the state."""
import asyncio
import sys
import time
from datetime import date, timedelta

import build
from engine import collected, config, market_data, schwab_client
from engine import storage  # noqa: F401  (load_state fills it)


async def main():
    if config.DEMO_MODE:
        sys.exit("collect: needs a Schwab login (not in demo mode)")
    build.load_state()
    if not schwab_client.auth_status().get("connected"):
        sys.exit("collect: Schwab login needed")
    data = collected.load()
    today = build.datetime.now(build.ET).date()
    day = today.isoformat()
    t0 = time.time()

    # which index symbols Schwab serves, and their levels
    idx = {}
    for sym in collected.INDEX_SYMBOLS:
        try:
            await market_data._pace()
            q = (await schwab_client.get_quotes([sym])).get(sym) or {}
            idx[sym] = q.get("last")
        except Exception:
            idx[sym] = None
    data["probe"] = {s: v is not None for s, v in idx.items()}
    data.setdefault("index", {})[day] = {s: v for s, v in idx.items() if v is not None}

    # option features
    universe = market_data.SCREEN_UNIVERSE
    frm, to = (today + timedelta(days=1)).isoformat(), (today + timedelta(days=60)).isoformat()
    opts, failed = {}, 0
    for sym in universe:
        try:
            await market_data._pace()
            f = collected.option_features(await schwab_client.get_option_chain(sym, frm, to))
            if f:
                opts[sym] = collected.pack(f)
        except Exception:
            failed += 1
    data["days"][day] = {"opts": opts, "at": collected.now_iso()}

    # earnings: Schwab's last report date (estimate) + Nasdaq's calendar (confirmed dates)
    last = {}
    for i in range(0, len(universe), 50):
        try:
            await market_data._pace()
            rows = await schwab_client.get_fundamentals(universe[i:i + 50])
            last.update({s: r.get("lastEarningsDate") for s, r in rows.items() if r.get("lastEarningsDate")})
        except Exception:
            pass
    confirmed = {s: v for s, v in collected.nasdaq_earnings(today).items() if s in set(universe)}
    data["earnings"] = collected.merged_earnings(confirmed, collected.estimated_earnings(last, today))
    data["earningsAt"] = collected.now_iso()
    collected.save(data)
    s = collected.summary(data)
    print(f"collect: {len(opts)} option snapshots ({failed} failed), {s['snapshotDays']} days stored, "
          f"earnings {s['earningsKnown']} confirmed / {s['earningsEstimated']} estimated, {time.time() - t0:.0f}s")
    print("collect: symbols " + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in data["probe"].items()))


if __name__ == "__main__":
    asyncio.run(main())
