# Swing Board

A free swing-trading helper for a Schwab account. There is no server and no AI bill:
GitHub Actions runs Python on a schedule, reads your Schwab data and free market data,
applies fixed rules, and publishes an **encrypted** page to GitHub Pages. You open it
on your phone and type your passphrase to see it.

## What it does

- **Every holding gets a plan**: keep, add, trim or sell, with the reasons in plain words. Every holding also gets a trailing stop that only moves up (highest price − 2.5 ATR).
- **Swing setups** (pullback, breakout, bounce, trend turn) come with an entry range, a stop, a target, a time limit and a share count. Each trade risks 1% of the account, less when the market is weak:

  | Market | Risk per trade | Max open trades |
  |---|---|---|
  | Risk-on | 1% | 6 |
  | Neutral | 1% | 5 |
  | Cautious | 0.75% | 3 |
  | Risk-off | 0.5% | 2 |

  Each setup is tagged *short* (2–5 days) or *medium* (1–3 weeks).
- **Weekly list**: every Monday it ranks the top 25 stocks. On Friday it grades them against SPY.
- **Record**: every setup is graded in R (profit ÷ risk). Closed trades go to a journal.
- **Self-tuning (paused)**: every Saturday it backtests stop and target settings and the scoring weights, but for now it only *reports* what it would change. About 30 trades per half-year is too few to tell a better setting from luck. Set the secret `TUNE_ADOPT=1` to let it change rules again once the backtest shows the tuner helps.
- **Earnings awareness**: upcoming earnings dates come from Nasdaq's calendar, plus an estimate from Schwab's last report date. They show on holdings and setups.
- **Daily data collection**: after each weekday close, it saves option-price features for every stock, earnings dates and VIX levels, encrypted. Schwab keeps no option history, so the app builds its own to test option-based signals later.
- **Alerts** (optional): a push to your phone through the free ntfy app. Alerts carry only symbols and percentages, never dollar amounts.

## Auto-trader

The **Auto** tab lets the app trade a set amount of money in Schwab by itself.

**Controls**
- **Set amount / Reset**: the money it may trade with, e.g. $500.
- **On / Off**: turns new buys on or off.
- **Practice / Real money**: it starts in practice, which places pretend orders against live prices. Watch it for a week or two before switching to real money.
- **Account**: which account it trades in, if you have more than one.

**The running amount**
- If $500 becomes $600, it has $600 to trade with. If it becomes $400, it has $400.
- Only **Reset** sets the amount back.
- On Reset, open trades keep running and count inside the new amount.
- **Add money**: puts more in on top of what it has now. Open trades and its record stay, and the amount added counts as money put in, not profit (the 10% drop guard measures from the new total).

**Off**
- Turning it off stops new buys and cancels buy orders that haven't filled.
- Open trades keep their stop-loss and target at Schwab.

**How it trades**
- It only buys the app's swing setups, and only when the price is in the buy range, between 9:45 am and 3:50 pm ET.
- Each trade risks up to 2% of its money, less when the market is weak.
- A trade uses at most a third of its money. There is no limit on how many trades it holds at once: its cash, the size of each trade and the sector limits hold it back. One trade per sector, except 2 in each of the day's 3 strongest sectors on the sector board, and never more than 4% of its money at risk in one sector. It never buys fractional shares.
- Each buy is a limit order that, once filled, places its own stop-loss and target at Schwab, good-till-cancelled. Trades stay protected even if GitHub runs late.
- The stop trails up as the price rises. A trade that hits its time limit is sold at market.

**Safety rules**
- It never uses margin and never buys a stock you own yourself.
- It waits for sale money to settle (next business day) before reusing it, so a cash account avoids good-faith violations.
- It never spends more than the account's cash.
- In a margin account under $25k, it stops buying after 2 day trades in 5 days.
- It pauses itself if its numbers ever look wrong, and stops buying if its money falls 10% from its best since the last reset.
- It skips stocks that report earnings during the trade's time limit, and sells before a confirmed report.
- It holds at most one trade per sector.
- Real orders go through Schwab's order preview first. A buy that fails the check is never sent.
- The pattern-day-trader guard stays on until Schwab's handling of the 2026 rule change is confirmed. Setting `PDT_GUARD=0` turns it off.

**Settings from your phone**
- Your settings travel as a message sealed with your passphrase, through the `Auto-trader control` workflow.
- The public logs show only random bytes. Only someone with the passphrase can change them.
- Each message carries the complete settings, so the newest one always wins.
- They take effect in 1–3 minutes.
- **Emergency stop:** cancel the bot's orders in the Schwab app.

**Before using real money**
- Your Schwab developer app must include the **Accounts and Trading Production** API product. Placing orders needs it.

## Order buttons

Setups, the weekly list, "Do this" and your holdings' plan have **Buy**, **Sell** and **Trim** buttons. Each opens a confirm screen with the shares (editable), prices, cost and risk. **Place order** sends it to the **Place order** workflow, which checks it and places it at Schwab. The result shows under **Orders from the app** within about 2 minutes.

**Update sell orders.** For each holding the plan keeps, the app compares your open sell orders at Schwab with the plan's stop and target. If the stop is missing, lower than the plan's, or covers fewer shares than you hold, or the target is missing or off by more than 2%, it says so and shows an **Update sell orders** button. That cancels every open sell order for the stock, confirms Schwab shows them gone (it never leaves two sets live), then places the new stop and target as a pair, good till cancelled. If Schwab refuses the new orders, the old stop is put back. It never suggests lowering a stop you set higher, and it works with the market closed.

- **Never borrows.** Buys use only the account's real cash (minus open buy orders and the auto-trader's money), never margin buying power, even in a margin account. Sells are limited to shares you own (no short selling). If you have several accounts, you pick which one the buttons use.
- **Buy:** a limit order at the top of the buy range, today only. When it fills, Schwab holds the stop and target (good till cancelled). It spends only cash the auto-trader isn't using, and is refused if the price is more than 3% above the live price.
- **Sell / Trim:** a limit order about 0.3% under the live price, today only. Open stop or target orders for that stock are cancelled first. After a trim, the shares you keep get a stop at your cost or the current stop, whichever is higher.
- Orders go out only 9:30 am–4 pm Eastern on trading days. Schwab checks each one first, each order works once, and it expires after 10 minutes.
- The order travels sealed with your passphrase. The public log says only "placed" or "rejected".

## Schedule (weekdays, US Eastern)

| When | What runs |
|---|---|
| 9:31 (just after the open) | **Full**: account, market, universe scan, setups, holding plans. About 5 minutes. |
| Every 30 minutes, about 9:00–5:00 | **Quick**: fresh prices, stops and alerts. A heartbeat job starts these, since GitHub often skips its own schedule. Tap ↻ in the app for one any time (about 2 minutes; if the 9:31 analysis hasn't run yet that day, ↻ runs it first, about 6). |
| Friday after 4:15 | **Grade**: weekly list, setups and predictions. |
| After the close | **Collect**: option snapshots, earnings dates, index levels. |
| Saturday | **Tune**: backtest report (changes paused). |
| When you start it | **Backtest**: the full historical test below. |

GitHub's scheduled runs can start late, sometimes by 10–20 minutes. You can also start a run from the app's **Settings** page.

## One-time setup

### 1. Secrets
In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Name | Value |
|---|---|
| `SCHWAB_APP_KEY` | Your Schwab app key (same as the old app) |
| `SCHWAB_APP_SECRET` | Your Schwab app secret |
| `SCHWAB_CALLBACK_URL` | `https://athallarsen.github.io/swing-board/login.html` |
| `STATE_KEY` | A long random password (30+ characters), e.g. one your phone's password manager suggests. **Never change it**: changing it loses the history. |
| `SITE_PASSPHRASE` | The passphrase you'll type on your phone. Make it long. |
| `NTFY_TOPIC` | Optional. A long random name, e.g. `swing-7f3k9q2x`. Subscribe to it in the ntfy app. |

### 2. Pages
Go to **Settings → Pages → Build and deployment → Source** and choose **GitHub Actions**.

### 3. Schwab callback
In the Schwab developer portal, add the `SCHWAB_CALLBACK_URL` above to your app's callback URLs. Schwab may re-review the app after this change.

### 4. GitHub token for the phone
The app's buttons (Schwab login, Run now) start workflows. They need a token:

1. Go to GitHub → **Settings → Developer settings → Fine-grained tokens → Generate new token**.
2. Under **Repository access**, choose *Only select repositories* → `swing-board`.
3. Under **Permissions**, set *Actions* to **Read and write**. Nothing else is needed.
4. Paste the token into the app's **Settings** page. It is stored only on that phone.

### 5. First run
1. Go to **Actions → Build → Run workflow** and pick `full`.
2. Open `https://athallarsen.github.io/swing-board/`, enter the passphrase, and use **Add to Home Screen**.
3. In **Settings**, tap **Log in to Schwab**. After you approve, Schwab sends you back to `login.html`. That page hands the code to the `login` workflow, which saves the login and starts a build.
4. Schwab logins last 7 days. The app shows a banner when it's time to log in again.

## How the data stays private

- The repo is public, but it contains **no** account data.
- The page's data (`data.enc.json`) is encrypted with AES-256-GCM. The key comes from your passphrase through PBKDF2 with 310,000 rounds. Your phone decrypts it.
- History and Schwab tokens are encrypted with `STATE_KEY` and kept in Actions caches. An encrypted backup copy is also published with the site.
- The build refuses to publish if `SITE_PASSPHRASE` is missing.
- The Schwab login code is masked in workflow logs and is useless after one exchange.

## If the Schwab login fails

Schwab login codes expire quickly. If the `login` workflow fails with "invalid_grant", the code probably expired before GitHub started the job. In that case:

1. Try once more.
2. If it keeps failing, the fix is a tiny free Cloudflare Worker that does the code exchange instantly. Ask for it to be added.

## Compared with the old Claude app

What carries over:
- the screener engines;
- market health;
- the sector board;
- portfolio risk;
- the factor pipeline;
- the weekly list and its grading.

What's gone:
- written research;
- news reading;
- the Ask Claude chat.

Everything here comes from rules and numbers, so it costs nothing to run.

## Backtest

**Actions → Backtest → Run workflow** replays the rules on about 20 years of daily Schwab prices. It uses the stocks that were actually in the S&P 500 and Nasdaq-100 on each date, so delisted names count too. The membership history comes from unliftedq/index-constitution (MIT license).

- It reuses the app's own indicator and setup code. Signals come at the close and fill the next day. A stop counts before a target on the same day, and gaps fill at the open. Costs are 4 bps per side, plus 7 more on stops.
- It compares today's rules with each proposed change: mean-reversion exits, dropping the MACD turn or breakouts, skipping heavy-volume dips, RSI(2) dips, the weak-market filter, momentum ranking, and all of them together.
- Results are split by era, and 2025 onward is held out. It also shows a $1,000 account with the bot's sizing, SPY buy-and-hold, and a luck-adjusted (deflated) Sharpe.
- A change is adopted only if it wins in most eras **and** in the holdout. Nothing changes automatically.
- The first run downloads the history (about 30–60 minutes). Later runs reuse the cache. Results appear under **More → Record → Backtest lab**.

Locally: `.venv/bin/python run_backtest.py --demo` runs it on made-up prices.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DEMO_MODE=1 SITE_PASSPHRASE=demo .venv/bin/python build.py --mode full   # writes site/
cd site && python3 -m http.server 8000                                    # passphrase: demo
.venv/bin/python -m pytest -q tests
```

Not financial advice. The rules are mechanical and can be wrong. You place every trade yourself.
