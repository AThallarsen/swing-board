"""Places one order sent from the app's Buy / Sell / Trim buttons (see engine/orders.py for the rules).

The order arrives sealed with your passphrase in TRADE_COMMAND. Nothing about it is printed: the
workflow log is public, so it says only whether an order went out.
"""
import asyncio
import json
import os
import sys
from datetime import datetime

import build
from engine import bot, config, orders, portfolio


async def main() -> int:
    passphrase = config.SITE_PASSPHRASE or ("demo" if config.DEMO_MODE else "")
    try:
        cmd = bot.read_command(json.loads(os.getenv("TRADE_COMMAND") or "{}"), passphrase)
    except ValueError:
        cmd = None
    if not cmd:
        print("order: couldn't be opened (wrong passphrase or damaged)")
        return 1
    build.load_state()
    rec = orders.load()
    accts = await portfolio.accounts()
    await orders.subtract_open_buys(accts)  # never spend cash already promised to open buy orders
    result = await orders.execute(cmd, accts, bot.state(), rec, datetime.now(build.ET))
    orders.save(rec)
    print(f"order: {result['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
